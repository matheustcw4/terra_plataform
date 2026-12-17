"""A cópia das planilhas carregadas para o S3 que o pipeline das planilhas lê.

Contrato com o projeto dos pipelines (`airflow/docs/contrato-planilhas-s3.md`, 30/11/2026; pedido do usuário,
16/12/2026):
- quem copia é o worker, depois da carga e da conferência de acesso (app/etl/importacao.py). A API não copia ao receber
  o arquivo: só o worker sabe se quem enviou pode alimentar a fazenda dele, e uma cópia antes disso deixaria alguém
  sem acesso pôr no bucket a planilha de outra fazenda;
- copiam as importações 'carregada', 'carregada_com_avisos' e 'inalterada' (os bytes são os da versão que vale na
  plataforma: reenviar o mesmo arquivo recupera uma cópia que faltou); 'ignorada' e 'erro' não copiam;
- cada versão vai para a pasta da fazenda, no formato do envio inicial do Drive (`copiar_drive_publico.py` do projeto
  dos pipelines; pedido do usuário, 16/12/2026: o S3 guarda todas as versões, organizadas, e o DW só a mais recente):
  `<prefixo>/<código>/<FAZENDA sem acento>/<data em que o Excel salvou>_<md5 8>/<arquivo>`, com os mesmos bytes
  recebidos. Nada é sobrescrito: a mesma planilha dá sempre a mesma chave, e a que já está no bucket (enviada de novo,
  ou a mesma do envio inicial) não vira outra versão. O metadado leva a origem e o id da importação, nada de usuário;
- falha no S3 não desfaz a carga: o arquivo fica na importação ('pendente') e a próxima rodada da fila tenta de novo
  (a cada envio e na agenda AGENDA_IMPORTACOES, a cada 5 minutos). A tela mostra a cópia que falhou;
- as cópias de um mesmo nome saem na ordem da carga: enquanto uma falha, as mais novas do mesmo nome esperam, e o
  bucket recebe as versões na ordem em que a plataforma as carregou. Quem envia é só o worker, com a trava das cargas
  na mão: não há duas cópias ao mesmo tempo.
A role do EC2 só grava (s3:PutObject no prefixo), sem ler nem listar o bucket: a gravação condicional (IfNoneMatch) diz
se a versão já estava lá.
"""

import base64
import hashlib
import io
import logging
import re
import unicodedata
import zipfile
from collections import Counter
from typing import Protocol
from uuid import UUID

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from sqlalchemy import Engine, text

from app.core.config import Settings
from app.db.session import sessao
from app.etl.adapters.planilha.template import REGEX_ARQUIVO

log = logging.getLogger(__name__)

COPIAM = ("carregada", "carregada_com_avisos", "inalterada")
# a maior planilha tem uns 10 MB (o limite da tela é 50 MB): um PUT só, sem envio em partes
CONFIGURACAO_DO_CLIENTE = Config(retries={"total_max_attempts": 3, "mode": "standard"}, connect_timeout=10,
                                 read_timeout=120)
# o Excel grava em docProps/core.xml quando salvou o arquivo, em UTC; a pasta da versão vai até os segundos e ignora
# o fuso, como no envio inicial
DATA_DO_EXCEL = re.compile(r"<dcterms:modified[^>]*>(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)")
TIPO_XLSM = "application/vnd.ms-excel.sheet.macroEnabled.12"
TIPO_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

PENDENTES = "SELECT id, arquivo FROM ingest.importacao WHERE copia_s3 = 'pendente' ORDER BY enviado_em, id"
ARQUIVO_PENDENTE = """
    SELECT arquivo, conteudo, sha256 FROM ingest.importacao WHERE id = :id AND copia_s3 = 'pendente'
"""
FEITA = """
    UPDATE ingest.importacao
    SET copia_s3 = 'feita', copia_s3_em = now(), copia_s3_versao = :versao, copia_s3_erro = NULL, conteudo = NULL
    WHERE id = :id
"""
FALHOU = """
    UPDATE ingest.importacao SET copia_s3_tentativas = copia_s3_tentativas + 1, copia_s3_erro = :erro WHERE id = :id
"""


class EnviadorDePlanilhas(Protocol):
    """Quem grava o objeto no bucket (nos testes, um enviador falso que guarda o que recebeu)."""

    def enviar(self, arquivo: str, conteudo: bytes, sha256: str, importacao_id: UUID) -> str | None:
        """Grava a versão na pasta da fazenda e devolve a versão que o S3 deu ao objeto (None se ela já estava lá)."""


class EnviadorS3:
    """O envio de verdade. As credenciais são as da role do EC2, pela cadeia padrão do boto3 (o IMDS do EC2 responde
    aos containers: o limite de saltos dele é 2)."""

    def __init__(self, bucket: str, prefixo: str, regiao: str, cliente=None):
        self.bucket = bucket
        self.prefixo = prefixo
        if cliente is None:
            cliente = boto3.client("s3", region_name=regiao, config=CONFIGURACAO_DO_CLIENTE)
        self.cliente = cliente

    def enviar(self, arquivo: str, conteudo: bytes, sha256: str, importacao_id: UUID) -> str | None:
        # o S3 confere os bytes pelo sha256 e recusa o envio que chegou diferente do que foi carregado. O IfNoneMatch
        # recusa a chave que já existe, e ela só existe com estes mesmos bytes: o md5 faz parte da chave
        try:
            resposta = self.cliente.put_object(
                Bucket=self.bucket, Key=chave_do_objeto(self.prefixo, arquivo, conteudo), Body=conteudo,
                IfNoneMatch="*", ContentType=tipo_do_arquivo(arquivo), ChecksumSHA256=sha256_em_base64(sha256),
                Metadata={"origem": "plataforma", "importacao-id": str(importacao_id)})
        except ClientError as erro:
            if erro.response.get("Error", {}).get("Code") == "PreconditionFailed":
                log.info("a versão de %s já estava no S3", arquivo)
                return None
            raise
        return resposta.get("VersionId")


def chave_do_objeto(prefixo: str, arquivo: str, conteudo: bytes) -> str:
    """`planilhas/213/SANTA MARIA- MARCA 30/2026-11-06T135150Z_09b89003/RELATÓRIO - 213 - SANTA MARIA- MARCA 30.xlsm`:
    o código e a fazenda do nome do arquivo e, para a versão, a data em que o Excel salvou e o começo do md5."""
    nome = REGEX_ARQUIVO.match(arquivo)
    if nome is None:
        # a tela só aceita o nome no padrão (services/importacoes.py); sem ele, a cópia falha à vista do admin
        raise ValueError(f"o nome {arquivo!r} não segue o padrão RELATÓRIO - código - fazenda")
    codigo = int(nome.group(1))
    fazenda = pasta_da_fazenda(nome.group(2))
    md5 = hashlib.md5(conteudo, usedforsecurity=False).hexdigest()
    versao = f"{data_em_que_o_excel_salvou(conteudo)}_{md5[:8]}"
    return f"{prefixo.strip('/')}/{codigo}/{fazenda}/{versao}/{arquivo}"


def pasta_da_fazenda(fazenda: str) -> str:
    """Sem acento, em maiúsculas e só com letras, números, espaço e `. ( ) & -`, como no envio inicial."""
    sem_acento = unicodedata.normalize("NFKD", fazenda).encode("ascii", "ignore").decode()
    so_permitidos = re.sub(r"[^A-Za-z0-9 .()&-]", " ", sem_acento)
    return re.sub(r"\s+", " ", so_permitidos).strip().upper()


def data_em_que_o_excel_salvou(conteudo: bytes) -> str:
    """`2026-11-06T135150Z`, como o Excel gravou (em UTC); sem a data, `sem-data`."""
    try:
        with zipfile.ZipFile(io.BytesIO(conteudo)) as pacote:
            propriedades = pacote.read("docProps/core.xml").decode("utf-8", "replace")
    except (KeyError, zipfile.BadZipFile):
        return "sem-data"
    data = DATA_DO_EXCEL.search(propriedades)
    if data is None:
        return "sem-data"
    ano, mes, dia, hora, minuto, segundo = data.groups()
    return f"{ano}-{mes}-{dia}T{hora}{minuto}{segundo}Z"


def tipo_do_arquivo(arquivo: str) -> str:
    """O tipo do conteúdo, para o console da AWS baixar o objeto como planilha."""
    if arquivo.lower().endswith(".xlsx"):
        return TIPO_XLSX
    return TIPO_XLSM


def sha256_em_base64(sha256: str) -> str:
    return base64.b64encode(bytes.fromhex(sha256)).decode("ascii")


def enviador_da_configuracao(configuracao: Settings) -> EnviadorS3 | None:
    """Sem o bucket configurado (desenvolvimento, testes, a VPS), a cópia fica desligada."""
    bucket = configuracao.s3_planilhas_bucket.strip()
    if not bucket:
        return None
    return EnviadorS3(bucket, configuracao.s3_planilhas_prefixo, configuracao.s3_planilhas_regiao)


def situacao_da_copia(status: str, copiar: bool) -> str | None:
    """'pendente' quando a importação vai para o S3; None quando não há cópia."""
    if copiar and status in COPIAM:
        return "pendente"
    return None


def enviar_copias_pendentes(engine: Engine, enviador: EnviadorDePlanilhas) -> dict[str, int]:
    """Envia as cópias pendentes na ordem da carga. Devolve quantas saíram, quantas falharam e quantas esperam uma
    cópia mais antiga do mesmo nome."""
    with sessao(engine) as s:
        pendentes = s.execute(text(PENDENTES)).mappings().all()
    contagem: Counter = Counter()
    nomes_que_falharam: set[str] = set()
    for pendente in pendentes:
        if pendente["arquivo"] in nomes_que_falharam:
            contagem["esperando"] += 1
            continue
        if enviar_uma(engine, enviador, pendente["id"]):
            contagem["feitas"] += 1
        else:
            contagem["falharam"] += 1
            nomes_que_falharam.add(pendente["arquivo"])
    return dict(contagem)


def enviar_uma(engine: Engine, enviador: EnviadorDePlanilhas, importacao_id: UUID) -> bool:
    """Uma cópia: feita, o arquivo sai do banco; com falha, fica para a próxima rodada, com o motivo para a tela."""
    with sessao(engine) as s:
        pendente = s.execute(text(ARQUIVO_PENDENTE), {"id": importacao_id}).mappings().one()
    try:
        versao = enviador.enviar(pendente["arquivo"], pendente["conteudo"], pendente["sha256"], importacao_id)
    except Exception as exc:  # noqa: BLE001 — rede, permissão ou S3 fora do ar: a cópia espera a próxima rodada
        log.warning("cópia de %s para o S3 falhou (fica pendente): %s", pendente["arquivo"], exc)
        with sessao(engine) as s:
            s.execute(text(FALHOU), {"id": importacao_id, "erro": str(exc)[:1000]})
        return False
    with sessao(engine) as s:
        s.execute(text(FEITA), {"id": importacao_id, "versao": versao})
    return True
