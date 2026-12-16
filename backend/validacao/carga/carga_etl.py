"""Recarrega todos os clientes do Metryx a partir do bruto guardado (forçado), como a carga diária pelo Lake.

Roda DENTRO do container da API (mesma CPU que a API, como o worker no EC2) e grava no banco do teste. Imprime o
início, o fim e a situação de cada unidade.
"""

import time

from sqlalchemy import text

from app.db.session import engine_etl
from app.etl.adapters.base import Bruto, UnidadeOrigem, sha256_json
from app.etl.adapters.metryx.normalizar import normalizar
from app.etl.pipeline import MotorCarga


class AdapterDoBrutoGuardado:
    fonte = "metryx"

    def __init__(self, brutos: list) -> None:
        self.brutos = {chave: (descricao, conteudo) for chave, descricao, conteudo in brutos}

    def descobrir(self) -> list[UnidadeOrigem]:
        unidades = sorted(self.brutos.items())
        return [UnidadeOrigem(chave=chave, descricao=descricao) for chave, (descricao, _) in unidades]

    def extrair(self, unidade: UnidadeOrigem) -> Bruto:
        conteudo = self.brutos[unidade.chave][1]
        return Bruto(unidade, "json", conteudo, sha256_json(conteudo), 0,
                     {"endpoint": "*", "endpoints": conteudo["endpoints"]})

    def normalizar(self, bruto: Bruto):
        return normalizar(bruto.conteudo)


inicio = time.time()
engine = engine_etl()
with engine.connect() as conexao:
    brutos = conexao.execute(text(
        "SELECT DISTINCT ON (u.chave) u.chave, u.descricao, p.conteudo FROM raw.payload p "
        "JOIN ingest.versao_origem v ON v.id = p.versao_origem_id JOIN ingest.unidade_origem u ON u.id = v.unidade_id "
        "WHERE u.fonte = 'metryx' AND u.chave LIKE 'metryx:%' ORDER BY u.chave, p.recebido_em DESC")).all()
print(f"ETL: {len(brutos)} clientes lidos em {time.time() - inicio:.0f} s", flush=True)
resultado = MotorCarga(engine).executar(AdapterDoBrutoGuardado(brutos), forcar=True)
print(f"ETL: job {resultado.status} em {time.time() - inicio:.0f} s; "
      f"{sorted({unidade.status for unidade in resultado.unidades})}", flush=True)
