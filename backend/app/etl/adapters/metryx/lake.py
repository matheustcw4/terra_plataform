"""Adapter Metryx pelo Lake: os dados do Metryx lidos do Lake (Postgres `dw`, schema `metryx`), sem chamar a API.

O pipeline dlt `metryx_completa` (projeto "Pipelines dlt", `airflow/dags/plataforma/metryx.py`) chama a API todo dia
e grava uma tabela stg_* por endpoint. Este adapter lê essas tabelas e entrega ao normalizador o MESMO pacote que o
AdapterMetryx monta com a API ({"idCustomer", "endpoints", "dados"}). Por isso o normalizador, o canônico e os KPIs não
mudam, e a identidade das fazendas é a mesma da API (fonte 'metryx', unidade `metryx:<idCustomer>`). A cota da API
(5 chamadas por dia, por endpoint e token) fica toda para o pipeline.

O que o Lake muda e este adapter desfaz:
- as colunas têm o nome da API em minúsculas (idCustomer -> idcustomer): voltam ao nome da API (NOMES_DA_API);
- dois renomes do dicionário do Pentaho: `tipo` volta a `type` na venda planejada, e `customer` volta a
  `customerName` no nascimento planejado;
- datas em date e valores em numeric: voltam ao formato do JSON da API (texto AAAA-MM-DD e número);
- as colunas de controle do dlt (_dlt_*) ficam de fora;
- a ordem das linhas: o Postgres não guarda a ordem de inserção, e a ordem da resposta decide um empate. Nos bezerros
  mamando, dois registros da mesma coorte no mesmo dia: vale o primeiro da lista da API, como no BI (`saldo.py`; o
  inventário e o rebanho médio). O pipeline grava a posição de cada linha na lista que a API devolveu
  (`posicao_na_api`, 0 = a primeira) e os itens voltam nessa ordem. Sem ela (tabela de antes da coluna, ou o
  cliente cuja chamada falhou desde então e ficou com as linhas antigas), os itens vão na ordem do conteúdo, para o
  mesmo dado dar o mesmo hash, e a carga avisa (LAKE_SEM_ORDEM_DA_API) quando isso atinge o balanço.

A situação de cada endpoint segue o que a API responderia:
- o cliente tem a permissão (stg_customers_permissions): "ok", mesmo sem linhas;
- não tem: "proibido" (os dados dele no banco ficam como estavam, como no 401/403 da API);
- a tabela não existe no Lake (o saldo inicial, cuja URL o pipeline ainda não confirmou): "ausente".
Endpoint obrigatório (fazenda, categoria) sem linhas: a unidade falha e nada muda.

A conexão é só de leitura. Os tokens não estão no Lake (o pipeline só os guarda em memória).
"""

import json
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from app.core.config import get_settings
from app.etl.adapters.base import Bruto, UnidadeOrigem, sha256_json
from app.etl.adapters.metryx.adapter import PREFIXO
from app.etl.adapters.metryx.cliente import ErroMetryx
from app.etl.adapters.metryx.endpoints import ENDPOINTS
from app.etl.adapters.metryx.normalizar import normalizar
from app.etl.canonical import LoteCanonico, Ocorrencia

SCHEMA = "metryx"
PREFIXO_DO_DLT = "_dlt"
COLUNA_DA_POSICAO = "posicao_na_api"     # gravada pelo pipeline: a posição da linha na lista JSON da API
ENDPOINTS_DO_DESEMPATE = ("balanco",)    # onde a ordem muda número (o desempate dos bezerros mamando)
TEMPO_PARA_CONECTAR = 15     # segundos: com o túnel fechado, a carga falha logo em vez de ficar parada


@dataclass(frozen=True)
class TabelaDoLake:
    tabela: str
    permissao: str                                            # a permissão do token que o pipeline confere
    renomes: dict[str, str] = field(default_factory=dict)     # coluna do Lake -> campo da API


# endpoint do adapter (endpoints.py) -> tabela do pipeline; fazenda e categoria primeiro, como na allow-list
TABELAS: dict[str, TabelaDoLake] = {
    "fazenda": TabelaDoLake("stg_farm", "FAZENDA"),
    "categoria": TabelaDoLake("stg_category", "CATEGORIA_ANIMAL"),
    "retiro": TabelaDoLake("stg_retiro", "RETIRO"),
    "balanco": TabelaDoLake("stg_balanco_pecuario", "BALANCO_PECUARIO"),
    "nascimento": TabelaDoLake("stg_nascimentos", "NASCIMENTO"),
    "morte": TabelaDoLake("stg_mortes", "MORTE"),
    "desmame": TabelaDoLake("stg_desmames", "DESMAME"),
    "mudanca_categoria": TabelaDoLake("stg_mudanca_categoria", "MUDANCA_CATEGORIA"),
    "transferencia": TabelaDoLake("stg_transferencias", "TRANSFERENCIA_ANIMAL"),
    "venda": TabelaDoLake("stg_vendas", "VENDA"),
    "compra": TabelaDoLake("stg_compras", "COMPRA"),
    "rebanho_medio": TabelaDoLake("stg_rebanho_medio", "REBANHO_MEDIO_PECUARIO"),
    "lancamento": TabelaDoLake("stg_dre", "LANCAMENTO_FINANCEIRO"),
    "pasto": TabelaDoLake("stg_area", "UTILIZACAO_PASTO"),
    "compra_plano": TabelaDoLake("stg_comprasprevisto", "COMPRA_MENSAL_PLANEJAMENTO"),
    "venda_plano": TabelaDoLake("stg_vendasasprevisto", "VENDA_MENSAL_PLANEJAMENTO", {"tipo": "type"}),
    "nascimento_plano": TabelaDoLake("stg_nascimentosprevisto", "NASCIMENTO_MENSAL_PLANEJAMENTO",
                                     {"customer": "customerName"}),
    "morte_plano": TabelaDoLake("stg_mortesprevisto", "MORTE_MENSAL_PLANEJAMENTO"),
    "desmame_plano": TabelaDoLake("stg_desmameprevisto", "DESMAME_MENSAL_PLANEJAMENTO"),
    "rebanho_plano": TabelaDoLake("stg_rebanhomedioprevisto", "ESTOQUE_MEDIO_MENSAL_PLANEJAMENTO"),
    "previsao_financeiro": TabelaDoLake("stg_dreprevisto", "PREVISAO_FINANCEIRO"),
    "fluxo_caixa_plano": TabelaDoLake("stg_fluxocaixaprevisto", "PREVISAO_FLUXO_CAIXA_PLANEJAMENTO"),
}
# o pipeline ainda não grava: a URL do saldo inicial não foi confirmada pelo suporte do Metryx
FORA_DO_LAKE = ("saldo_inicial",)

# Os campos da API que têm maiúsculas: os de CAMPOS no pipeline (os que a API mandou em 21/11/2026, mais o
# idCustomerOrigem que ele acrescenta) e os do OpenAPI (docs/referencias/metryx_openapi.json), que o pipeline grava
# sozinho se a API passar a mandar. Nenhum par deles fica igual em minúsculas (test_metryx_lake confere). Os campos
# todos em minúsculas (amount, date, gender...) já vêm com o nome certo.
NOMES_DA_API = (
    "ageCategory", "amountPaid", "amountPayable", "animalGroupName", "anoSafra", "areaCalculada", "areaProdutiva",
    "areaTotal", "arrobaValue", "arrobaWeight", "averageValue", "averageWeight", "banckAccount", "birthDate",
    "categoryDestiny", "categoryGroup", "categoryId", "categoryName", "categoryOrigin", "classCode",
    "classificationAnalyticDescription", "classificationAnalyticDisbursement", "classificationAnalyticUuid",
    "className", "clientProvider", "clientProviderName", "codProduct", "conciliationDate", "costCenter",
    "costCenterCode", "costCenterName", "cpfCnpj", "cultivationName", "currencyCode", "currencyName", "customerId",
    "customerName", "dataFim", "dataInicio", "datePayment", "deadArrobaAvg", "deadWeightAvg", "docType", "dueDate",
    "emissionDate", "enumGeneration", "enumGroup", "farmDestination", "farmFiscal", "farmId", "farmName",
    "farmNameDestiny", "farmNameOrigin", "fazendaId", "fazendaNome", "genderName", "groupCategory", "idAnimalGroup",
    "idBankAccount", "idCategory", "idClass", "idClassificationAnalytic", "idCostCenter", "idCurrency", "idCustomer",
    "idCustomerOrigem", "idEvolution", "idFarm", "idfarmDestination", "idFarmDestiny", "idFarmFiscal", "idFarmOrigin",
    "idFinancialEntrie", "idOwner", "idPayment", "idPlHerdType", "idRetiro", "idRetiroDestiny", "idRetiroOrigin",
    "idSubCenter", "itemId", "liveWeightAVG", "moduloId", "moduloNome", "nameGeneration", "nameGroup", "newAge",
    "newAnimalGroupId", "newAnimalGroupName", "newCategory", "newCategoryId", "newCategoryName", "newGender", "oldAge",
    "oldAnimalGroupId", "oldAnimalGroupName", "oldCategory", "oldCategoryId", "oldCategoryName", "oldGender",
    "originMovement", "ownerName", "plHerdTypeName", "plProjectName", "plVersionCode", "plVersionName",
    "productEntryUuid", "reproductiveOption", "retiroId", "retiroName", "retiroNameDestiny", "retiroNameOrigin",
    "statusPecuaria", "subCenter", "subCenterCode", "subCenterName", "tipoUsoId", "totalFaturamento", "totalValue",
    "totalWeight", "typeActivity", "unitValue", "utilizacaoArea", "uuidActivity", "uuidCategory", "uuidCategoryDestiny",
    "uuidCategoryOrigin", "uuidClass", "uuidCostCenter", "uuidProduct", "uuidProject", "uuidSubCenter", "valorPrevisto",
    "valorRealizado", "valueArroba", "valueWeight", "weightTotal", "yearType",
)
NOME_DA_API_POR_COLUNA = {nome.lower(): nome for nome in NOMES_DA_API}

# Um cliente com dois tokens tem duas linhas em stg_customers; vale o nome da mais recente.
SQL_CLIENTES = sql.SQL(
    "SELECT DISTINCT ON (idcustomer) idcustomer, customer FROM {schema}.stg_customers "
    "WHERE idcustomer IS NOT NULL ORDER BY idcustomer, visto_em DESC NULLS LAST"
).format(schema=sql.Identifier(SCHEMA))
SQL_TABELAS = "SELECT table_name FROM information_schema.tables WHERE table_schema = %s"
SQL_PERMISSOES = sql.SQL(
    "SELECT DISTINCT permission FROM {schema}.stg_customers_permissions WHERE idcustomer = %s"
).format(schema=sql.Identifier(SCHEMA))


def nome_da_api(coluna: str, renomes: dict[str, str]) -> str:
    if coluna in renomes:
        return renomes[coluna]
    return NOME_DA_API_POR_COLUNA.get(coluna, coluna)


def numero_da_api(valor: Decimal) -> int | float:
    """O número como o JSON da API traz: inteiro quando não tem casa decimal."""
    if valor == valor.to_integral_value():
        return int(valor)
    return float(valor)


def valor_da_api(valor: Any) -> Any:
    if isinstance(valor, bool):
        return valor
    if isinstance(valor, date):
        return valor.isoformat()
    if isinstance(valor, Decimal):
        return numero_da_api(valor)
    return valor


def item_da_api(linha: dict[str, Any], renomes: dict[str, str]) -> dict[str, Any]:
    item = {}
    for coluna, valor in linha.items():
        if coluna.startswith(PREFIXO_DO_DLT) or coluna == COLUNA_DA_POSICAO:
            continue
        item[nome_da_api(coluna, renomes)] = valor_da_api(valor)
    return item


def chave_de_ordem(item: dict[str, Any]) -> str:
    return json.dumps(item, sort_keys=True, default=str, ensure_ascii=False)


def posicao_do_par(par: tuple[Any, dict[str, Any]]) -> Any:
    return par[0]


def na_ordem_da_api(itens: list[dict[str, Any]], posicoes: list[Any]) -> tuple[list[dict[str, Any]], bool]:
    """Os itens na ordem em que a API os devolveu, se o pipeline gravou a posição de todos; senão, na ordem do
    conteúdo (o mesmo dado dá o mesmo hash). Devolve também se a ordem é a da API."""
    if None in posicoes:
        return sorted(itens, key=chave_de_ordem), False
    pares = sorted(zip(posicoes, itens, strict=True), key=posicao_do_par)
    return [item for _posicao, item in pares], True


def situacao_do_endpoint(tabela: TabelaDoLake, existentes: set[str], permissoes: set[str]) -> str:
    if tabela.tabela not in existentes:
        return "ausente"
    if tabela.permissao not in permissoes:
        return "proibido"
    return "ok"


def conferir_obrigatorios(cliente_metryx: str, status: dict[str, str], dados: dict[str, list]) -> None:
    for nome, endpoint in ENDPOINTS.items():
        if not endpoint.obrigatorio:
            continue
        if status.get(nome) != "ok" or not dados.get(nome):
            raise ErroMetryx(f"{nome}: o Lake não tem linhas do cliente {cliente_metryx} (situação: "
                             f"{status.get(nome, 'ausente')})")


@dataclass
class LeituraDoCliente:
    """O que o Lake tem de um cliente: a situação de cada endpoint, os itens e os endpoints sem a ordem da API."""
    status: dict[str, str] = field(default_factory=dict)
    dados: dict[str, list] = field(default_factory=dict)
    sem_a_ordem_da_api: list[str] = field(default_factory=list)


class AdapterMetryxPeloLake:
    fonte = "metryx"

    def __init__(self, conninfo: str | None = None, *, customers: list[str] | None = None):
        self.conninfo = conninfo or get_settings().lake_url
        if not self.conninfo:
            raise ErroMetryx("falta a conexão do Lake: LAKE_URL no .env (só leitura)")
        self.customers = customers

    def _conectar(self) -> psycopg.Connection:
        return psycopg.connect(self.conninfo, options="-c default_transaction_read_only=on", row_factory=dict_row,
                               connect_timeout=TEMPO_PARA_CONECTAR)

    def descobrir(self) -> list[UnidadeOrigem]:
        with self._conectar() as conexao:
            clientes = conexao.execute(SQL_CLIENTES).fetchall()
        unidades = []
        for cliente in clientes:
            cliente_metryx = cliente["idcustomer"]
            if self.customers and cliente_metryx not in self.customers:
                continue
            descricao = cliente["customer"] or f"Metryx cliente {cliente_metryx}"
            unidades.append(UnidadeOrigem(chave=f"{PREFIXO}{cliente_metryx}", descricao=descricao,
                                          metadados={"origem": "lake"}))
        return unidades

    def extrair(self, unidade: UnidadeOrigem) -> Bruto:
        cliente_metryx = unidade.chave.removeprefix(PREFIXO)
        with self._conectar() as conexao:
            leitura = self._ler_endpoints(conexao, cliente_metryx)
        conferir_obrigatorios(cliente_metryx, leitura.status, leitura.dados)
        conteudo = {"idCustomer": cliente_metryx, "endpoints": leitura.status, "dados": leitura.dados}
        tamanho = len(json.dumps(conteudo, ensure_ascii=False).encode("utf-8"))
        itens_por_endpoint = {nome: len(itens) for nome, itens in leitura.dados.items()}
        metadados = {"endpoint": "*", "endpoints": leitura.status, "itens": itens_por_endpoint, "origem": "lake",
                     "sem_a_ordem_da_api": leitura.sem_a_ordem_da_api}
        return Bruto(unidade, "json", conteudo, sha256_json(conteudo), tamanho, metadados)

    def _ler_endpoints(self, conexao: psycopg.Connection, cliente_metryx: str) -> LeituraDoCliente:
        existentes = {linha["table_name"] for linha in conexao.execute(SQL_TABELAS, (SCHEMA,))}
        permissoes = {linha["permission"] for linha in conexao.execute(SQL_PERMISSOES, (cliente_metryx,))}
        leitura = LeituraDoCliente()
        for nome, tabela in TABELAS.items():
            situacao = situacao_do_endpoint(tabela, existentes, permissoes)
            leitura.status[nome] = situacao
            if situacao != "ok":
                continue
            itens, na_ordem = self._ler_tabela(conexao, tabela, cliente_metryx)
            leitura.dados[nome] = itens
            if not na_ordem:
                leitura.sem_a_ordem_da_api.append(nome)
        for nome in FORA_DO_LAKE:
            leitura.status[nome] = "ausente"
        return leitura

    def _ler_tabela(self, conexao: psycopg.Connection, tabela: TabelaDoLake,
                    cliente_metryx: str) -> tuple[list[dict], bool]:
        consulta = sql.SQL("SELECT * FROM {schema}.{tabela} WHERE idcustomer = %s").format(
            schema=sql.Identifier(SCHEMA), tabela=sql.Identifier(tabela.tabela))
        itens = []
        posicoes = []
        for linha in conexao.execute(consulta, (cliente_metryx,)):
            posicoes.append(linha.get(COLUNA_DA_POSICAO))
            itens.append(item_da_api(linha, tabela.renomes))
        return na_ordem_da_api(itens, posicoes)

    def normalizar(self, bruto: Bruto) -> LoteCanonico:
        lote = normalizar(bruto.conteudo)
        sem_a_ordem = bruto.metadados.get("sem_a_ordem_da_api", [])
        for nome in ENDPOINTS_DO_DESEMPATE:
            if nome in sem_a_ordem:
                lote.ocorrencias.append(Ocorrencia(
                    nivel="aviso", codigo="LAKE_SEM_ORDEM_DA_API",
                    mensagem=f"{nome}: o Lake não tem a posição das linhas na resposta da API (posicao_na_api); "
                             f"no empate de bezerros mamando no mesmo dia, o saldo pode diferir do Metryx"))
        return lote

