"""Metryx pelo Lake: as tabelas do pipeline dlt geram o mesmo pacote e o mesmo canônico que a API.

O Lake de teste é um schema `metryx` no banco descartável, montado como o pipeline grava: colunas com o nome da API em
minúsculas, os renomes do dicionário do Pentaho, o idCustomer do dono do token em toda linha, o `customer` onde a API
não manda, datas em date, valores em numeric, as colunas de controle do dlt e a posição da linha na resposta da API
(`posicao_na_api`). As linhas entram na ordem inversa da API: a ordem tem de vir da posição, não da tabela.
"""

import json
import re
from datetime import date

import pytest
from sqlalchemy import Engine, text

from app.core.config import RAIZ_REPO
from app.etl.adapters.metryx import credenciais
from app.etl.adapters.metryx.adapter import AdapterMetryx
from app.etl.adapters.metryx.cliente import ClienteMetryx, ErroMetryx
from app.etl.adapters.metryx.endpoints import ENDPOINTS
from app.etl.adapters.metryx.lake import COLUNA_DA_POSICAO, NOMES_DA_API, SCHEMA, TABELAS, AdapterMetryxPeloLake
from app.etl.adapters.metryx.normalizar import normalizar
from app.etl.pipeline import MotorCarga
from tests.conftest import TABELAS_DADOS
from tests.sinteticos import CAT_BEZ, CLIENTE, payloads_metryx, transporte_metryx

DATA_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}")
NOME_DO_CLIENTE = "Cliente Teste"


# --- o Lake de teste, gravado como o pipeline grava -------------------------------------------------------------------

def linha_do_lake(item: dict, renomes_da_api: dict[str, str], posicao: int | None) -> dict:
    """O `preparar` do pipeline: renomes, o cliente do token em toda linha, o `customer` onde a API não manda e a
    posição do item na lista da API (None: o pipeline de antes da coluna)."""
    linha = {}
    for campo, valor in item.items():
        linha[renomes_da_api.get(campo, campo).lower()] = valor
    original = linha.get("idcustomer")
    if original is not None and str(original) != CLIENTE:
        linha["idcustomerorigem"] = str(original)
    linha["idcustomer"] = CLIENTE
    if "customer" not in linha and "customername" not in linha:
        linha["customer"] = NOME_DO_CLIENTE
    linha["_dlt_id"] = "controle-do-dlt"
    if posicao is not None:
        linha[COLUNA_DA_POSICAO] = posicao
    return linha


def tipo_da_coluna(valores: list) -> str:
    tipos = set()
    for valor in valores:
        if valor is None:
            continue
        if isinstance(valor, bool):
            tipos.add("boolean")
        elif isinstance(valor, int | float):
            tipos.add("numeric")
        elif isinstance(valor, str) and DATA_ISO.match(valor):
            tipos.add("date")
        else:
            tipos.add("text")
    if len(tipos) == 1:
        return tipos.pop()
    return "text"


def criar_tabela(conexao, tabela: str, linhas: list[dict]) -> None:
    colunas: dict[str, list] = {"idcustomer": [], "_dlt_id": []}
    for linha in linhas:
        for coluna in linha:
            colunas.setdefault(coluna, [])
    for linha in linhas:
        for coluna, valores in colunas.items():
            valores.append(linha.get(coluna))
    tipos = {coluna: tipo_da_coluna(valores) for coluna, valores in colunas.items()}
    definicao = ", ".join(f'"{coluna}" {tipo}' for coluna, tipo in tipos.items())
    conexao.execute(text(f"CREATE TABLE {SCHEMA}.{tabela} ({definicao})"))
    for linha in linhas:
        valores = {}
        for coluna, tipo in tipos.items():
            valor = linha.get(coluna)
            if tipo == "text" and valor is not None:
                valor = str(valor)
            valores[f"v{len(valores)}"] = valor
        marcadores = ", ".join(f"CAST(:{marcador} AS {tipos[coluna]})"
                               for marcador, coluna in zip(valores, tipos, strict=True))
        conexao.execute(text(f"INSERT INTO {SCHEMA}.{tabela} VALUES ({marcadores})"), valores)


def linhas_do_lake(itens: list[dict], renomes_da_api: dict[str, str], com_posicao: bool) -> list[dict]:
    linhas = []
    for posicao, item in enumerate(itens):
        if com_posicao:
            linhas.append(linha_do_lake(item, renomes_da_api, posicao))
        else:
            linhas.append(linha_do_lake(item, renomes_da_api, None))
    linhas.reverse()
    return linhas


def montar_lake(engine_super: Engine, dados: dict[str, list[dict]], sem_permissao: tuple[str, ...] = (),
                com_posicao: bool = True) -> None:
    with engine_super.begin() as conexao:
        conexao.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
        conexao.execute(text(f"CREATE SCHEMA {SCHEMA}"))
        conexao.execute(text(f"CREATE TABLE {SCHEMA}.stg_customers (idcustomer text, customer text, tokenname text, "
                             f"visto_em date)"))
        conexao.execute(text(f"INSERT INTO {SCHEMA}.stg_customers VALUES (:id, 'Nome antigo', 'velho', '2026-01-01'), "
                             f"(:id, :nome, 'principal', '2026-12-01')"), {"id": CLIENTE, "nome": NOME_DO_CLIENTE})
        conexao.execute(text(f"CREATE TABLE {SCHEMA}.stg_customers_permissions (idcustomer text, permission text)"))
        for nome, tabela in TABELAS.items():
            if nome not in sem_permissao:
                conexao.execute(text(f"INSERT INTO {SCHEMA}.stg_customers_permissions VALUES (:id, :permissao)"),
                                {"id": CLIENTE, "permissao": tabela.permissao})
            renomes_da_api = {campo: coluna for coluna, campo in tabela.renomes.items()}
            linhas = linhas_do_lake(dados.get(nome, []), renomes_da_api, com_posicao)
            criar_tabela(conexao, tabela.tabela, linhas)


@pytest.fixture
def lake(engine_super: Engine):
    yield AdapterMetryxPeloLake(engine_super.url.set(drivername="postgresql").render_as_string(hide_password=False))
    with engine_super.begin() as conexao:
        conexao.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))


def conteudo_da_api(dados: dict[str, list[dict]]) -> dict:
    """O pacote que o AdapterMetryx monta com a API, com todas as permissões."""
    return {"idCustomer": CLIENTE, "endpoints": {nome: "ok" for nome in ENDPOINTS},
            "dados": {nome: dados.get(nome, []) for nome in ENDPOINTS}}


def comparavel(lote) -> dict[str, list[str]]:
    """O lote sem depender da ordem das listas. A `origem_linha` entra: ela leva a posição do item na resposta da API,
    e só bate se o Lake devolveu os itens na ordem da API."""
    saida = {}
    for campo, valor in lote.model_dump(mode="json").items():
        if isinstance(valor, list):
            saida[campo] = sorted(repr(item) for item in valor)
        else:
            saida[campo] = valor
    return saida


# --- o pacote ---------------------------------------------------------------------------------------------------------

def test_o_lake_gera_o_mesmo_canonico_que_a_api(engine_super, lake):
    dados = payloads_metryx()
    montar_lake(engine_super, dados)
    unidades = lake.descobrir()
    assert [(unidade.chave, unidade.descricao) for unidade in unidades] == [(f"metryx:{CLIENTE}", NOME_DO_CLIENTE)]
    bruto = lake.extrair(unidades[0])
    assert bruto.conteudo["endpoints"]["saldo_inicial"] == "ausente"
    assert bruto.metadados["sem_a_ordem_da_api"] == []
    assert comparavel(lake.normalizar(bruto)) == comparavel(normalizar(conteudo_da_api(dados)))


def test_nomes_tipos_e_renomes_voltam_ao_formato_da_api(engine_super, lake):
    dados = payloads_metryx()
    montar_lake(engine_super, dados)
    conteudo = lake.extrair(lake.descobrir()[0]).conteudo
    fazenda = conteudo["dados"]["fazenda"][0]
    assert {"idCustomer", "idFarm", "farmName"} <= set(fazenda)
    assert not [campo for campo in fazenda if campo.startswith("_dlt") or campo == COLUNA_DA_POSICAO]
    nascimento = conteudo["dados"]["nascimento"][0]
    assert nascimento["date"] == "2025-07-10" and nascimento["amount"] == 120          # date e numeric do Lake
    venda_planejada = conteudo["dados"]["venda_plano"]
    if venda_planejada:
        assert "type" in venda_planejada[0] and "tipo" not in venda_planejada[0]
    saldos = [item["amount"] for item in conteudo["dados"]["balanco"]]
    assert saldos == [item["amount"] for item in dados["balanco"]]                     # a ordem da API


def campos_do_openapi() -> set[str]:
    especificacao = json.loads((RAIZ_REPO / "docs" / "referencias" / "metryx_openapi.json").read_text("utf-8-sig"))
    campos: set[str] = set()
    pendentes = [especificacao]
    while pendentes:
        no = pendentes.pop()
        if isinstance(no, dict):
            if isinstance(no.get("properties"), dict):
                campos.update(no["properties"])
            pendentes.extend(no.values())
        elif isinstance(no, list):
            pendentes.extend(no)
    return campos


def test_todo_campo_do_openapi_volta_com_o_nome_da_api():
    com_maiusculas = {campo for campo in campos_do_openapi() if campo != campo.lower()}
    assert com_maiusculas - set(NOMES_DA_API) == set()
    # dois campos com o mesmo nome em minúsculas não teriam como voltar
    assert len({nome.lower() for nome in NOMES_DA_API}) == len(NOMES_DA_API)


# --- a ordem da resposta: o desempate dos bezerros mamando --------------------------------------------------------------

def com_empate_nos_bezerros(dados: dict[str, list[dict]]) -> dict[str, list[dict]]:
    """Um segundo registro da coorte dos bezerros no último dia de julho, ANTES do de 815 na lista da API: vale ele (o
    primeiro da API, como no BI). Pelo conteúdo, o de 815 viria antes ('815' < '9')."""
    julho = dict(dados["balanco"][1])
    assert (julho["date"], julho["uuidCategory"], julho["amount"]) == ("2025-07-31", CAT_BEZ, 815)
    julho["amount"] = 9
    dados["balanco"].insert(1, julho)
    return dados


def saldo_dos_bezerros_em_julho(lote) -> list:
    return [linha.qtd for linha in lote.inventario if linha.data.month == 7 and linha.categoria.id_externo == CAT_BEZ]


def test_o_empate_dos_bezerros_segue_a_ordem_da_api(engine_super, lake):
    dados = com_empate_nos_bezerros(payloads_metryx())
    pela_api = normalizar(conteudo_da_api(dados))
    assert saldo_dos_bezerros_em_julho(pela_api) == [9]
    montar_lake(engine_super, dados)
    pelo_lake = lake.normalizar(lake.extrair(lake.descobrir()[0]))
    assert comparavel(pelo_lake) == comparavel(pela_api)
    assert "LAKE_SEM_ORDEM_DA_API" not in [ocorrencia.codigo for ocorrencia in pelo_lake.ocorrencias]


def test_sem_a_posicao_vai_pela_ordem_do_conteudo_e_avisa(engine_super, lake):
    montar_lake(engine_super, com_empate_nos_bezerros(payloads_metryx()), com_posicao=False)
    bruto = lake.extrair(lake.descobrir()[0])
    assert "balanco" in bruto.metadados["sem_a_ordem_da_api"]
    lote = lake.normalizar(bruto)
    assert saldo_dos_bezerros_em_julho(lote) == [815]                                  # o empate muda o número
    assert "LAKE_SEM_ORDEM_DA_API" in [ocorrencia.codigo for ocorrencia in lote.ocorrencias]
    # o mesmo dado, lido duas vezes, dá o mesmo hash (a ordem física das linhas não conta)
    assert lake.extrair(lake.descobrir()[0]).sha256 == bruto.sha256


def test_sem_a_permissao_o_endpoint_fica_como_estava(engine_super, lake):
    montar_lake(engine_super, payloads_metryx(), sem_permissao=("venda",))
    bruto = lake.extrair(lake.descobrir()[0])
    assert bruto.conteudo["endpoints"]["venda"] == "proibido"
    assert "venda" not in bruto.conteudo["dados"]
    assert bruto.conteudo["endpoints"]["compra"] == "ok"                               # com a permissão, mesmo vazio


def test_sem_fazenda_no_lake_a_unidade_falha(engine_super, lake):
    dados = payloads_metryx()
    dados["fazenda"] = []
    montar_lake(engine_super, dados)
    with pytest.raises(ErroMetryx, match="fazenda"):
        lake.extrair(lake.descobrir()[0])


# --- a carga pelo motor -----------------------------------------------------------------------------------------------

CONFERENCIAS = (
    "SELECT tipo, count(*), sum(qtd), sum(valor_total) FROM fato.mov_animal GROUP BY tipo ORDER BY tipo",
    "SELECT count(*), sum(qtd) FROM fato.inventario",
    "SELECT situacao, count(*), sum(valor) FROM fato.lancamento_financeiro GROUP BY situacao ORDER BY situacao",
    "SELECT tipo, count(*), sum(valor) FROM fato.orcamento_financeiro GROUP BY tipo ORDER BY tipo",
    "SELECT count(*), sum(area_pasto_ha) FROM fato.area_mensal",
    "SELECT cenario, count(*), sum(saldo_final) FROM fato.estoque_mensal GROUP BY cenario ORDER BY cenario",
    "SELECT string_agg(nome || ':' || proprietario, ' ' ORDER BY nome) FROM core.fazenda",
)


def numeros_da_carga(engine_super: Engine) -> list:
    with engine_super.connect() as conexao:
        return [conexao.execute(text(consulta)).all() for consulta in CONFERENCIAS]


def motor(engine_etl) -> MotorCarga:
    return MotorCarga(engine_etl, hoje=date(2025, 10, 1), estoque_ate=date(2025, 9, 1))


def test_a_carga_pelo_lake_grava_os_mesmos_numeros_que_a_pela_api(engine_etl, engine_super, lake):
    dados = payloads_metryx()
    montar_lake(engine_super, dados)
    resultado = motor(engine_etl).executar(lake)
    assert resultado.unidades[0].status == "carregada_com_avisos", resultado.unidades[0].erro
    pelo_lake = numeros_da_carga(engine_super)
    with engine_super.connect() as conexao:
        assert conexao.execute(text("SELECT descricao FROM ingest.unidade_origem")).scalar() == NOME_DO_CLIENTE

    with engine_super.begin() as conexao:
        conexao.execute(text(f"TRUNCATE {', '.join(TABELAS_DADOS)} CASCADE"))
    credenciais.registrar(engine_etl, CLIENTE, "token-teste", NOME_DO_CLIENTE)
    cliente_http = ClienteMetryx("https://metryx.teste/mtxserver", transport=transporte_metryx(dados),
                                 tentativas=1, espera_max=0.01)
    motor(engine_etl).executar(AdapterMetryx(engine_etl, cliente_http))
    assert pelo_lake == numeros_da_carga(engine_super)
