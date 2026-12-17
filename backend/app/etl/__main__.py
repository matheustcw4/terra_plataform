"""Linha de comando do motor de carga (roda como app_etl).

    python -m app.etl importacoes   (as planilhas enviadas pela tela que estão na fila; o worker faz o mesmo)
    python -m app.etl planilhas --pasta DIR [--arquivo NOME ...] [--forcar]   (carga em massa de uma pasta local)
    python -m app.etl planilhas-historico [--ate AAAA-MM] [--prop-faz CHAVE ...]   (carga única; depois de `planilhas`)
    python -m app.etl metryx [--cliente ID ...] [--forcar]
    python -m app.etl metryx-lake [--cliente ID ...] [--forcar]   (o Metryx lido do Lake, LAKE_URL; não chama a API)
    python -m app.etl metryx-credencial --cliente ID --nome "Nome do cliente"   (lê o token sem ecoar)
    python -m app.etl metryx-conta --nome "Terra"   (a conta mestre, que lista os clientes; lê o token sem ecoar)
    python -m app.etl metryx-clientes   (relê a lista de clientes das contas mestres, sem carregar os dados)
    python -m app.etl reprocessar VERSAO_ID --fonte planilha|metryx
    python -m app.etl estoque [--ate AAAA-MM-DD]

`--forcar` recarrega mesmo sem mudança na fonte; `--ignorar-guarda` aplica uma queda de volume que a guarda reteve
(só depois de confirmar que a queda é legítima).
"""

import argparse
import getpass
import logging
import os
import sys
from datetime import date
from uuid import UUID

from sqlalchemy import text

from app.core.logging import configurar_logging
from app.db.session import engine_etl, sessao
from app.etl.pipeline import MotorCarga, ResultadoJob


def _resumo(r: ResultadoJob) -> int:
    cont: dict[str, int] = {}
    for u in r.unidades:
        cont[u.status] = cont.get(u.status, 0) + 1
    print(f"job {r.job_id}: {r.status} | " + ", ".join(f"{k}: {v}" for k, v in sorted(cont.items())))
    for u in r.unidades:
        if u.status in ("erro", "ignorada"):
            print(f"  {u.status.upper()} {u.chave}: {(u.erro or '')[:300]}")
    return 1 if r.status == "erro" else 0


def _historico(engine, motor: MotorCarga, ate: date, prop_faz: list[str] | None) -> int:
    """Carrega o histórico e devolve a palavra final às planilhas: reprocessa (do bruto guardado) a última versão de
    cada planilha ativa, o que restaura os atributos da fazenda que o snapshot possa ter sobrescrito."""
    from app.etl.adapters.planilha.adapter import AdapterPlanilha
    from app.etl.adapters.planilha.historico import AdapterHistoricoPlanilha
    status = _resumo(motor.executar(AdapterHistoricoPlanilha(engine, ate=ate, prop_faz=prop_faz), forcar=True))
    with sessao(engine) as s:
        versoes = s.scalars(text("SELECT ultima_versao_id FROM ingest.unidade_origem WHERE fonte = 'planilha' "
                                 "AND status = 'ativa' AND metadados ? 'mtime' AND ultima_versao_id IS NOT NULL")).all()
    planilhas = AdapterPlanilha(".")          # o reprocessamento usa o bruto guardado, não relê a pasta
    erros = [r for r in (motor.reprocessar(planilhas, v) for v in versoes) if r.status == "erro"]
    print(f"planilhas reprocessadas por cima do histórico: {len(versoes)} ({len(erros)} com erro)")
    for r in erros:
        print(f"  ERRO {r.chave}: {(r.erro or '')[:300]}")
    return status or (1 if erros else 0)


SEM_CONTA_MESTRE = ('nenhuma conta mestre cadastrada: a carga só usa os clientes já cadastrados. Ponha o token em '
                    'METRYX_TOKEN_MESTRE (no servidor, no .env.producao, e terra up -d) ou cadastre com python -m '
                    'app.etl metryx-conta --nome "Terra" (no servidor: terra run --rm -it worker python -m app.etl '
                    'metryx-conta --nome "Terra"; o -it deixa digitar o token)')


def _cadastrar_conta_metryx(engine, nome: str) -> int:
    """Grava a conta mestre e já confere a lista de clientes dela (o mesmo que a carga faz no começo)."""
    from app.etl.adapters.metryx import contas
    token = os.environ.pop("METRYX_TOKEN_NOVO", None) or getpass.getpass("token da conta mestre (não aparece): ")
    if not token.strip():
        print("token vazio: nada foi cadastrado")
        return 1
    conta_id = contas.registrar_conta(engine, token.strip(), nome)
    print(f"conta mestre cadastrada ({conta_id}); conferindo a lista de clientes no Metryx")
    return _clientes_metryx(engine)


def _sem_conta_ativa(engine) -> bool:
    """Explica por que a lista não vai ser lida: nenhuma conta, ou só contas recusadas pelo Metryx."""
    from app.etl.adapters.metryx import contas
    situacoes = contas.situacao_das_contas(engine)
    if not situacoes:
        print(SEM_CONTA_MESTRE)
        return True
    ativas = [situacao for situacao in situacoes if situacao.status == "ativa"]
    if ativas:
        return False
    for situacao in situacoes:
        print(f"a conta mestre {situacao.nome} está {situacao.status} ({situacao.ultimo_erro or 'sem detalhe'}): "
              "cadastre o token de novo com metryx-conta")
    return True


def _clientes_metryx(engine) -> int:
    """Relê a lista das contas mestres (chama a API real: só o GET /customers) e mostra os clientes com token."""
    from app.core.config import get_settings
    from app.etl.adapters.metryx import contas, credenciais
    from app.etl.adapters.metryx.cliente import ClienteMetryx
    contas.conta_da_configuracao(engine, get_settings().metryx_token_mestre)
    if _sem_conta_ativa(engine):
        return 1
    cliente_http = ClienteMetryx(get_settings().metryx_base_url)
    try:
        descoberta = contas.descobrir_clientes(engine, cliente_http)
    finally:
        cliente_http.fechar()
    print(f"listados: {descoberta.clientes} | novos: {descoberta.novos} | tokens trocados: {descoberta.trocados} | "
          f"sem token: {descoberta.sem_token} | contas com erro: {descoberta.contas_com_erro}")
    for situacao in contas.situacao_das_contas(engine):
        if situacao.ultimo_erro:
            print(f"  a conta {situacao.nome} falhou: {situacao.ultimo_erro}")
    print("clientes com token ativo:")
    for credencial in credenciais.credenciais_ativas(engine):
        print(f"  {credencial.metryx_customer_id}  {credencial.cliente_nome}")
    return 1 if descoberta.contas_com_erro else 0


def _adapter_da_carga(engine, a: argparse.Namespace):
    if a.cmd == "planilhas":
        from app.etl.adapters.planilha.adapter import AdapterPlanilha
        return AdapterPlanilha(a.pasta, arquivos=a.arquivo)
    if a.cmd == "reprocessar" and a.fonte == "planilha":
        from app.etl.adapters.planilha.adapter import AdapterPlanilha
        return AdapterPlanilha(".")          # o reprocessamento usa o bruto guardado, não relê a pasta
    if a.cmd == "metryx-lake":
        from app.etl.adapters.metryx.lake import AdapterMetryxPeloLake
        return AdapterMetryxPeloLake(customers=a.cliente)
    from app.etl.adapters.metryx.adapter import AdapterMetryx
    return AdapterMetryx(engine, customers=getattr(a, "cliente", None))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m app.etl", description="Cargas do Projeto Terra")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("importacoes", help="carrega as planilhas da fila da tela (e as copia para o S3, se ligado)")
    p = sub.add_parser("planilhas", help="carga em massa dos RELATÓRIO*.xlsm de uma pasta local (no dia a dia, a tela)")
    p.add_argument("--pasta", required=True)
    p.add_argument("--arquivo", action="append")
    p.add_argument("--forcar", action="store_true")
    p.add_argument("--ignorar-guarda", action="store_true")
    h = sub.add_parser("planilhas-historico",
                       help="carga única do histórico das planilhas a partir do snapshot do datalake do BI (Q6)")
    h.add_argument("--ate", default="2026-06", help="último mês do histórico (AAAA-MM)")
    h.add_argument("--prop-faz", action="append", help="só estas fazendas (chave PROP_FAZ do BI)")
    m = sub.add_parser("metryx", help="sincroniza os clientes Metryx com credencial ativa")
    m.add_argument("--cliente", action="append")
    m.add_argument("--forcar", action="store_true")
    m.add_argument("--ignorar-guarda", action="store_true")
    lake = sub.add_parser("metryx-lake", help="carrega os clientes Metryx a partir do Lake (as tabelas do pipeline "
                                              "dlt), sem chamar a API")
    lake.add_argument("--cliente", action="append")
    lake.add_argument("--forcar", action="store_true")
    lake.add_argument("--ignorar-guarda", action="store_true")
    c = sub.add_parser("metryx-credencial", help="cadastra/rotaciona o token de um cliente Metryx")
    c.add_argument("--cliente", required=True, help="idCustomer do Metryx")
    c.add_argument("--nome", required=True, help="nome do cliente (para o cadastro)")
    conta = sub.add_parser("metryx-conta", help="cadastra a conta mestre do Metryx (lista os clientes e os tokens)")
    conta.add_argument("--nome", required=True, help="nome para reconhecer a conta (ex.: Terra)")
    sub.add_parser("metryx-clientes", help="relê a lista de clientes das contas mestres e mostra os cadastrados")
    r = sub.add_parser("reprocessar", help="renormaliza uma versão a partir do bruto guardado")
    r.add_argument("versao", type=UUID)
    r.add_argument("--fonte", choices=("planilha", "metryx"), required=True)
    e = sub.add_parser("estoque", help="recalcula fato.estoque_mensal de todas as fazendas")
    e.add_argument("--ate", type=date.fromisoformat, default=date.today())
    a = ap.parse_args(argv)

    configurar_logging(logging.INFO)
    engine = engine_etl()

    if a.cmd == "metryx-credencial":
        from app.etl.adapters.metryx import credenciais
        token = os.environ.pop("METRYX_TOKEN_NOVO", None) or getpass.getpass("token do cliente (não aparece): ")
        cliente_id = credenciais.registrar(engine, a.cliente.strip(), token.strip(), a.nome)
        print(f"credencial cadastrada para o cliente Metryx {a.cliente} (cliente interno {cliente_id})")
        return 0

    if a.cmd == "metryx-conta":
        return _cadastrar_conta_metryx(engine, a.nome)

    if a.cmd == "metryx-clientes":
        return _clientes_metryx(engine)

    if a.cmd == "importacoes":
        from app.core.config import get_settings
        from app.etl.copia_s3 import enviador_da_configuracao
        from app.tasks.cargas import importacoes_na_fila
        print(importacoes_na_fila(engine, enviador_da_configuracao(get_settings())))
        return 0

    if a.cmd == "estoque":
        with sessao(engine) as s:
            n = s.execute(text("SELECT fato.recalcular_estoque_mensal(array_agg(id), :ate) FROM core.fazenda"),
                          {"ate": a.ate}).scalar()
        print(f"estoque recalculado: {n} linhas")
        return 0

    motor = MotorCarga(engine, ignorar_guarda=getattr(a, "ignorar_guarda", False))
    if a.cmd == "planilhas-historico":
        return _historico(engine, motor, date.fromisoformat(a.ate + "-01"), a.prop_faz)
    adapter = _adapter_da_carga(engine, a)
    if a.cmd == "reprocessar":
        res = motor.reprocessar(adapter, a.versao)
        print(f"{res.chave}: {res.status} {dict(res.gravadas)} quarentena={res.quarentena} {res.erro or ''}")
        return 0 if res.status != "erro" else 1
    return _resumo(motor.executar(adapter, forcar=a.forcar))


if __name__ == "__main__":
    sys.exit(main())
