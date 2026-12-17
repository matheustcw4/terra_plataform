"""A cópia das planilhas carregadas para o S3 que o pipeline das planilhas lê.

Contrato com o projeto dos pipelines (`airflow/docs/contrato-planilhas-s3.md`, 30/11/2026; pedido do usuário,
16/12/2026):
- quem copia é o worker, depois da carga e da conferência de acesso (app/etl/importacao.py). A API não copia ao receber
  o arquivo: só o worker sabe se quem enviou pode alimentar a fazenda dele, e uma cópia antes disso deixaria alguém
  sem acesso sobrescrever a planilha de outra fazenda;
- copiam as importações 'carregada', 'carregada_com_avisos' e 'inalterada' (os bytes são os da versão que vale na
  plataforma: reenviar o mesmo arquivo recupera uma cópia que faltou); 'ignorada' e 'erro' não copiam;
- o objeto é `<prefixo>/<arquivo>`, com o nome da importação e os mesmos bytes recebidos (o pipeline lê no arquivo a
  data em que o Excel o salvou). Enviar de novo com o mesmo nome substitui o objeto, e o versionamento do bucket guarda
  o anterior. O metadado leva só o id da importação: nada de usuário, e nunca o `origem=carga-inicial` do envio inicial;
- falha no S3 não desfaz a carga: o arquivo fica na importação ('pendente') e a próxima rodada da fila tenta de novo
  (a cada envio e na agenda AGENDA_IMPORTACOES, a cada 5 minutos). A tela mostra a cópia que falhou;
- as cópias de um mesmo nome saem na ordem da carga: enquanto uma falha, as mais novas do mesmo nome esperam, e uma
  tentativa atrasada nunca chega depois de uma versão mais nova. Quem envia é só o worker, com a trava das cargas na
  mão: não há duas cópias ao mesmo tempo.
A role do EC2 só grava (s3:PutObject no prefixo), sem ler nem listar o bucket: a ordem é garantida deste lado.
"""

import base64
import logging
from collections import Counter
from typing import Protocol
from uuid import UUID

import boto3
from botocore.config import Config
from sqlalchemy import Engine, text

from app.core.config import Settings
from app.db.session import sessao

log = logging.getLogger(__name__)

COPIAM = ("carregada", "carregada_com_avisos", "inalterada")
# a maior planilha tem uns 10 MB (o limite da tela é 50 MB): um PUT só, sem envio em partes
CONFIGURACAO_DO_CLIENTE = Config(retries={"total_max_attempts": 3, "mode": "standard"}, connect_timeout=10,
                                 read_timeout=120)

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
        """Grava `<prefixo>/<arquivo>` e devolve a versão que o S3 deu ao objeto."""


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
        # o S3 confere os bytes pelo sha256 e recusa o envio que chegou diferente do que foi carregado
        resposta = self.cliente.put_object(
            Bucket=self.bucket, Key=chave_do_objeto(self.prefixo, arquivo), Body=conteudo,
            ChecksumSHA256=sha256_em_base64(sha256), Metadata={"importacao-id": str(importacao_id)})
        return resposta.get("VersionId")


def chave_do_objeto(prefixo: str, arquivo: str) -> str:
    """`planilhas/RELATÓRIO - 144 - ATTO SEMENTES.xlsm`: o nome do arquivo como está na importação, sem data nem id."""
    return f"{prefixo.strip('/')}/{arquivo}"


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
