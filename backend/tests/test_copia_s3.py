"""A cópia das planilhas carregadas para o S3 do pipeline (contrato `airflow/docs/contrato-planilhas-s3.md` do projeto
dos pipelines, lista "Testes para aceitar a mudança na plataforma"). Postgres real; o S3 é trocado por um bucket de
teste, que guarda os objetos na ordem em que chegaram e recusa a chave que já existe (o IfNoneMatch): nenhum teste
chama a AWS.
"""

import base64
import hashlib
import io
import zipfile
from uuid import UUID, uuid4

import boto3
import pytest
from botocore.stub import Stubber
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.config import Settings
from app.etl.adapters.base import sha256_bytes
from app.etl.copia_s3 import EnviadorS3, chave_do_objeto, enviador_da_configuracao, situacao_da_copia
from app.etl.importacao import JA_CARREGADA, RECUPERADA, processar_fila
from app.services import importacoes
from app.tasks.cargas import importacoes_na_fila
from tests.test_api import entrar, usuario_com_senha
from tests.test_importacao import ARQUIVO, enviar, fazenda_do_codigo, importadas, planilha

PASTA_DA_FAZENDA = "planilhas/85/TESTE/"


class BucketDeTeste:
    """No lugar do S3: os objetos, na ordem em que chegaram; `fora_do_ar` derruba todo envio e `recusados` derruba o
    envio de um conteúdo (pelo sha256)."""

    def __init__(self):
        self.objetos: dict[str, bytes] = {}
        self.metadados: dict[str, str] = {}
        self.fora_do_ar = False
        self.recusados: set[str] = set()

    def enviar(self, arquivo: str, conteudo: bytes, sha256: str, importacao_id: UUID) -> str | None:
        if self.fora_do_ar or sha256 in self.recusados:
            raise ConnectionError("o S3 não respondeu")
        assert sha256_bytes(conteudo) == sha256                 # o S3 de verdade confere pelo ChecksumSHA256
        chave = chave_do_objeto("planilhas", arquivo, conteudo)
        if chave in self.objetos:
            return None                                         # o IfNoneMatch: a versão já estava lá
        self.objetos[chave] = conteudo
        self.metadados[chave] = str(importacao_id)
        return f"versao-{len(self.objetos)}"

    def versoes_de(self, arquivo: str) -> list[bytes]:
        """As versões do arquivo, cada uma na sua pasta, na ordem em que chegaram."""
        return [conteudo for chave, conteudo in self.objetos.items() if chave.endswith(f"/{arquivo}")]


@pytest.fixture
def bucket() -> BucketDeTeste:
    return BucketDeTeste()


@pytest.fixture
def sem_fila(monkeypatch) -> None:
    """Sem Redis nos testes: a API só deixa a importação na fila."""
    monkeypatch.setattr(importacoes, "enviar_para_a_fila", lambda: None)


@pytest.fixture
def admin(api: TestClient, engine_super, sem_fila) -> dict:
    usuario_com_senha(engine_super, "admin@terra.test", admin=True)
    return entrar(api, "admin@terra.test")


def copia_no_banco(engine_super, importacao_id: str):
    with engine_super.connect() as c:
        return c.execute(text("SELECT copia_s3, copia_s3_tentativas, copia_s3_erro, copia_s3_versao, "
                              "conteudo IS NOT NULL AS tem_arquivo FROM ingest.importacao WHERE id = :id"),
                         {"id": importacao_id}).one()


def pacote_salvo_em(modificado: str | None) -> bytes:
    """Um zip com o docProps/core.xml que o Excel grava (sem `modificado`, sem o arquivo)."""
    saida = io.BytesIO()
    with zipfile.ZipFile(saida, "w") as pacote:
        pacote.writestr("xl/workbook.xml", "<workbook/>")
        if modificado is not None:
            pacote.writestr("docProps/core.xml", '<cp:coreProperties><dcterms:modified xsi:type="dcterms:W3CDTF">'
                                                 f"{modificado}</dcterms:modified></cp:coreProperties>")
    return saida.getvalue()


def test_planilha_aceita_vai_para_a_pasta_da_fazenda_com_os_mesmos_bytes(api, admin, bucket, engine_etl,
                                                                         engine_super, tmp_path):
    dados = planilha(tmp_path)
    recebida = enviar(api, admin, ARQUIVO, dados).json()

    resultado = importacoes_na_fila(engine_etl, bucket)

    assert resultado["copias_s3"] == {"feitas": 1}
    [chave] = bucket.objetos
    assert chave == chave_do_objeto("planilhas", ARQUIVO, dados)
    assert chave.startswith(PASTA_DA_FAZENDA) and chave.endswith(f"_{hashlib.md5(dados).hexdigest()[:8]}/{ARQUIVO}")
    assert sha256_bytes(bucket.objetos[chave]) == sha256_bytes(dados)
    assert bucket.metadados[chave] == recebida["id"]                         # só o id da importação
    copia = copia_no_banco(engine_super, recebida["id"])
    assert (copia.copia_s3, copia.copia_s3_versao, copia.tem_arquivo) == ("feita", "versao-1", False)
    [importada] = importadas(api, admin)
    assert (importada["copia_s3"], importada["copia_s3_tentativas"]) == ("feita", 0)


def test_cada_versao_fica_na_sua_pasta_e_nada_e_sobrescrito(api, admin, bucket, engine_etl, tmp_path):
    primeira, segunda = planilha(tmp_path), planilha(tmp_path, saldo_bezerro=1200)
    enviar(api, admin, ARQUIVO, primeira)
    importacoes_na_fila(engine_etl, bucket)
    enviar(api, admin, ARQUIVO, segunda)
    importacoes_na_fila(engine_etl, bucket)

    assert bucket.versoes_de(ARQUIVO) == [primeira, segunda]
    assert all(chave.startswith(PASTA_DA_FAZENDA) for chave in bucket.objetos)
    assert len(bucket.objetos) == 2                                          # duas pastas de versão, a mesma fazenda


def test_quem_nao_tem_acesso_nao_poe_versao_no_bucket(api, admin, bucket, engine_etl, engine_super, tmp_path):
    original = planilha(tmp_path)
    enviar(api, admin, ARQUIVO, original)
    importacoes_na_fila(engine_etl, bucket)
    usuario_com_senha(engine_super, "outro@terra.test")
    outro = entrar(api, "outro@terra.test")

    recusada = enviar(api, outro, ARQUIVO, planilha(tmp_path, saldo_bezerro=1500)).json()
    resultado = importacoes_na_fila(engine_etl, bucket)

    assert resultado["importacoes"] == {"erro": 1}
    assert resultado["copias_s3"] == {}
    assert bucket.versoes_de(ARQUIVO) == [original]
    copia = copia_no_banco(engine_super, recusada["id"])
    assert (copia.copia_s3, copia.tem_arquivo) == (None, False)


def test_erro_e_ignorada_nao_vao_para_o_s3(api, admin, bucket, engine_etl):
    enviar(api, admin, ARQUIVO, b"PK\x03\x04" + b"\x00" * 64)                # parece zip, mas não abre
    assert importacoes_na_fila(engine_etl, bucket)["importacoes"] == {"erro": 1}
    assert bucket.objetos == {}
    assert situacao_da_copia("ignorada", copiar=True) is None
    assert situacao_da_copia("erro", copiar=True) is None
    assert situacao_da_copia("carregada", copiar=False) is None


def test_inalterada_com_o_objeto_ausente_cria_o_objeto(api, admin, bucket, engine_etl, engine_super, tmp_path):
    dados = planilha(tmp_path)
    antes_da_copia = enviar(api, admin, ARQUIVO, dados).json()
    importacoes_na_fila(engine_etl)                                          # a cópia ainda desligada
    assert copia_no_banco(engine_super, antes_da_copia["id"]).copia_s3 is None

    enviar(api, admin, ARQUIVO, dados)
    resultado = importacoes_na_fila(engine_etl, bucket)

    assert resultado["importacoes"] == {"inalterada": 1}
    assert resultado["copias_s3"] == {"feitas": 1}
    assert bucket.versoes_de(ARQUIVO) == [dados]


def test_s3_fora_do_ar_a_carga_termina_e_a_copia_sai_quando_ele_volta(api, admin, bucket, engine_etl, engine_super,
                                                                      tmp_path):
    dados = planilha(tmp_path)
    recebida = enviar(api, admin, ARQUIVO, dados).json()
    bucket.fora_do_ar = True

    resultado = importacoes_na_fila(engine_etl, bucket)

    assert sum(resultado["importacoes"].values()) == 1
    assert resultado["copias_s3"] == {"falharam": 1}
    [importada] = importadas(api, admin)
    assert importada["status"] in ("carregada", "carregada_com_avisos")    # a carga não se desfaz
    assert (importada["copia_s3"], importada["copia_s3_tentativas"]) == ("pendente", 1)
    assert importada["copia_s3_erro"] == "o S3 não respondeu"
    assert copia_no_banco(engine_super, recebida["id"]).tem_arquivo          # o arquivo espera a cópia

    usuario_com_senha(engine_super, "tecnico@terra.test", fazendas=[fazenda_do_codigo(engine_super, 85)])
    [vista_pelo_tecnico] = importadas(api, entrar(api, "tecnico@terra.test"))
    assert vista_pelo_tecnico["copia_s3"] == "pendente"
    assert vista_pelo_tecnico["copia_s3_erro"] is None                       # o motivo da AWS é só do admin

    bucket.fora_do_ar = False
    assert importacoes_na_fila(engine_etl, bucket)["copias_s3"] == {"feitas": 1}
    assert bucket.versoes_de(ARQUIVO) == [dados]
    copia = copia_no_banco(engine_super, recebida["id"])
    assert (copia.copia_s3, copia.copia_s3_erro, copia.tem_arquivo) == ("feita", None, False)


def test_worker_reiniciado_depois_da_carga_e_antes_da_copia(api, admin, bucket, engine_etl, engine_super, tmp_path):
    dados = planilha(tmp_path)
    recebida = enviar(api, admin, ARQUIVO, dados).json()
    processar_fila(engine_etl, copiar=True)                                  # carregou e caiu antes de copiar

    assert copia_no_banco(engine_super, recebida["id"]).copia_s3 == "pendente"
    assert importacoes_na_fila(engine_etl, bucket)["copias_s3"] == {"feitas": 1}
    assert bucket.versoes_de(ARQUIVO) == [dados]


def cair_antes_do_resultado(engine_super, importacao_id: str) -> None:
    """Volta a importação ao ponto em que o motor já gravou a carga e o worker caiu antes de gravar o resultado."""
    with engine_super.begin() as c:
        c.execute(text("UPDATE ingest.importacao SET status = 'processando', copia_s3 = NULL, mensagem = NULL, "
                       "fazendas = '{}', versao_origem_id = NULL, job_id = NULL, finalizado_em = NULL "
                       "WHERE id = :id"), {"id": importacao_id})


def test_worker_que_caiu_antes_do_resultado_nao_perde_a_carga_nem_a_copia(api, admin, bucket, engine_etl,
                                                                          engine_super, tmp_path):
    dados = planilha(tmp_path)
    recebida = enviar(api, admin, ARQUIVO, dados).json()
    processar_fila(engine_etl, copiar=True)
    cair_antes_do_resultado(engine_super, recebida["id"])

    resultado = importacoes_na_fila(engine_etl, bucket)

    [recuperada] = importadas(api, admin)
    assert recuperada["status"] in ("carregada", "carregada_com_avisos")    # antes, virava erro e perdia o arquivo
    assert (recuperada["mensagem"], recuperada["fazendas"]) == (RECUPERADA, ["TESTE"])
    assert resultado["copias_s3"] == {"feitas": 1}
    assert bucket.versoes_de(ARQUIVO) == [dados]


def test_o_mesmo_arquivo_de_novo_nao_vira_outra_versao(api, admin, bucket, engine_etl, engine_super, tmp_path):
    dados = planilha(tmp_path)
    enviar(api, admin, ARQUIVO, dados)
    importacoes_na_fila(engine_etl, bucket)
    de_novo = enviar(api, admin, ARQUIVO, dados).json()
    with engine_super.begin() as c:                  # pegou o arquivo e caiu antes de comparar: os bytes já valiam
        c.execute(text("UPDATE ingest.importacao SET status = 'processando', iniciado_em = now() WHERE id = :id"),
                  {"id": de_novo["id"]})

    resultado = importacoes_na_fila(engine_etl, bucket)

    assert importadas(api, admin)[0]["status"] == "inalterada"
    assert importadas(api, admin)[0]["mensagem"] == JA_CARREGADA
    assert resultado["copias_s3"] == {"feitas": 1}                           # a versão já estava lá: está feita
    assert bucket.versoes_de(ARQUIVO) == [dados]
    copia = copia_no_banco(engine_super, de_novo["id"])
    assert (copia.copia_s3, copia.copia_s3_versao, copia.tem_arquivo) == ("feita", None, False)


def test_sem_a_copia_ligada_o_worker_que_caiu_tambem_recupera_o_resultado(api, admin, engine_etl, engine_super,
                                                                          tmp_path):
    recebida = enviar(api, admin, ARQUIVO, planilha(tmp_path)).json()
    processar_fila(engine_etl, copiar=True)                                  # o arquivo fica, para a queda
    cair_antes_do_resultado(engine_super, recebida["id"])

    importacoes_na_fila(engine_etl)

    [recuperada] = importadas(api, admin)
    assert recuperada["status"] in ("carregada", "carregada_com_avisos")
    assert (recuperada["copia_s3"], copia_no_banco(engine_super, recebida["id"]).tem_arquivo) == (None, False)


def test_as_versoes_chegam_ao_bucket_na_ordem_da_carga(api, admin, bucket, engine_etl, tmp_path):
    antiga, nova = planilha(tmp_path), planilha(tmp_path, saldo_bezerro=1200)
    bucket.recusados.add(sha256_bytes(antiga))       # só a cópia da versão antiga falha
    enviar(api, admin, ARQUIVO, antiga)
    importacoes_na_fila(engine_etl, bucket)
    enviar(api, admin, ARQUIVO, nova)

    resultado = importacoes_na_fila(engine_etl, bucket)

    assert resultado["copias_s3"] == {"falharam": 1, "esperando": 1}          # a nova espera a antiga
    assert bucket.objetos == {}

    bucket.recusados.clear()
    assert importacoes_na_fila(engine_etl, bucket)["copias_s3"] == {"feitas": 2}
    assert bucket.versoes_de(ARQUIVO) == [antiga, nova]


def test_cada_arquivo_tem_a_sua_ordem(api, admin, bucket, engine_etl, tmp_path):
    outra = "RELATÓRIO - 86 - OUTRA.xlsx"
    teste = planilha(tmp_path)
    bucket.recusados.add(sha256_bytes(teste))
    enviar(api, admin, ARQUIVO, teste)
    enviar(api, admin, outra, planilha(tmp_path, outra, codigo=86, fazenda="OUTRA"))

    resultado = importacoes_na_fila(engine_etl, bucket)

    assert resultado["copias_s3"] == {"falharam": 1, "feitas": 1}             # a falha de um não segura o outro
    assert len(bucket.versoes_de(outra)) == 1


def test_a_chave_segue_as_pastas_do_envio_inicial():
    salva = pacote_salvo_em("2026-11-06T13:51:50Z")
    md5 = hashlib.md5(salva).hexdigest()[:8]

    assert chave_do_objeto("planilhas", "RELATÓRIO - 213 - SANTA MARIA- MARCA 30.xlsm", salva) == (
        f"planilhas/213/SANTA MARIA- MARCA 30/2026-11-06T135150Z_{md5}/RELATÓRIO - 213 - SANTA MARIA- MARCA 30.xlsm")
    # a pasta da fazenda vai sem acento e em maiúsculas; o código, sem os zeros da frente
    assert chave_do_objeto("planilhas/", "RELATÓRIOS - 099 - Califórnia.xlsx", salva).startswith(
        f"planilhas/99/CALIFORNIA/2026-11-06T135150Z_{md5}/")
    assert chave_do_objeto("planilhas", "RELATÓRIO - 90 - OLHO D`ÁGUA.xlsm", salva).startswith(
        "planilhas/90/OLHO D AGUA/")
    sem_data = pacote_salvo_em(None)
    assert chave_do_objeto("planilhas", "RELATÓRIO - 1 - A.xlsm", sem_data) == (
        f"planilhas/1/A/sem-data_{hashlib.md5(sem_data).hexdigest()[:8]}/RELATÓRIO - 1 - A.xlsm")
    with pytest.raises(ValueError):
        chave_do_objeto("planilhas", "planilha.xlsm", salva)


def test_enviador_s3_grava_a_versao_na_pasta_da_fazenda_sem_sobrescrever():
    cliente = boto3.client("s3", region_name="us-east-2", aws_access_key_id="teste", aws_secret_access_key="teste")
    importacao_id = uuid4()
    dados = pacote_salvo_em("2026-12-16T21:48:12Z")
    esperado = {"Bucket": "bucket-do-pipeline", "Key": chave_do_objeto("planilhas", ARQUIVO, dados), "Body": dados,
                "IfNoneMatch": "*",
                "ContentType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "ChecksumSHA256": base64.b64encode(hashlib.sha256(dados).digest()).decode("ascii"),
                "Metadata": {"origem": "plataforma", "importacao-id": str(importacao_id)}}
    with Stubber(cliente) as stub:
        stub.add_response("put_object", {"VersionId": "v1"}, esperado)
        stub.add_client_error("put_object", service_error_code="PreconditionFailed", http_status_code=412,
                              expected_params=esperado)
        stub.add_client_error("put_object", service_error_code="AccessDenied", http_status_code=403,
                              expected_params=esperado)
        enviador = EnviadorS3("bucket-do-pipeline", "planilhas/", "us-east-2", cliente)
        assert enviador.enviar(ARQUIVO, dados, sha256_bytes(dados), importacao_id) == "v1"
        assert enviador.enviar(ARQUIVO, dados, sha256_bytes(dados), importacao_id) is None   # já estava lá
        with pytest.raises(Exception, match="AccessDenied"):
            enviador.enviar(ARQUIVO, dados, sha256_bytes(dados), importacao_id)               # outra falha espera
        stub.assert_no_pending_responses()


def test_sem_bucket_a_copia_fica_desligada():
    assert enviador_da_configuracao(Settings(s3_planilhas_bucket="")) is None
    assert enviador_da_configuracao(Settings(s3_planilhas_bucket="  ")) is None
    enviador = enviador_da_configuracao(Settings(s3_planilhas_bucket="bucket-do-pipeline"))
    assert (enviador.bucket, enviador.prefixo) == ("bucket-do-pipeline", "planilhas")
