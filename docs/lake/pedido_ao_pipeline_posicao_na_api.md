# Pedido ao pipeline do Metryx: a posição de cada linha na resposta da API

Para o projeto "Pipelines dlt" (`airflow/dags/plataforma/metryx.py`, pipeline `metryx_completa`). A plataforma só
**lê** o Lake. Este pedido é o lado do pipeline; o lado da plataforma já está pronto na branch `teste-lake`
(`backend/app/etl/adapters/metryx/lake.py`).

## Por quê

O saldo dos bezerros mamando segue a regra do BI: quando uma coorte tem dois registros do `balanco-pecuario` no
mesmo dia, vale o **primeiro da lista que a API devolveu** (`saldo.py`, desempate "primeiro"). Isso vale para o
inventário e para o rebanho médio. O Postgres não guarda a ordem de inserção, e hoje o Lake não tem como dizer qual
linha veio primeiro. A plataforma ordena as linhas pelo conteúdo, e o empate escolhe outro registro.

Na comparação de 15/12/2026, com o mesmo código e o mesmo período (até out/26), saíram **122 fins de mês diferentes**
nos bezerros e só 9 nas outras categorias (8 delas em outubro). Exemplo: na LAGUNA MISION, as bezerras de jan/26 dão 0
pelo Lake e 284 pela API.

## O que muda no pipeline

1. **Coluna nova `posicao_na_api`** (bigint, nullable): a posição do registro na lista JSON da chamada, com 0 para o
   primeiro. Cada chamada é de um cliente e um endpoint, com o histórico todo e sem paginação. A contagem segue
   pelos blocos de `BLOCO` linhas, sem recomeçar em cada bloco.
   - Lugar: `extrair.executar`, no laço `for reg in buscar(ch)`. Por exemplo,
     `for posicao, reg in enumerate(buscar(ch)):` com `reg["posicao_na_api"] = posicao`, antes ou dentro do
     `preparar`.
   - Declarar a coluna no hint de **todas** as tabelas de endpoint (`Endpoint.colunas()`), porque o contrato é
     `data_type: freeze`. Ela não é campo da API, então não entra em `CAMPOS`. As linhas marcadoras ficam com nulo.
2. **Em todas as tabelas de endpoint, não só no balanço.** Hoje só o balanço muda número. Nas outras, a posição faz
   a `origem_linha` do canônico (o rastro da linha de origem) bater com a da carga pela API.
3. **Teste no pipeline:** a posição segue a ordem da resposta e não recomeça entre blocos (`tests/metryx/test_metryx.py`).

## O que acontece com as linhas que já estão no Lake

A carga substitui as linhas de cada cliente inteiras (merge delete-insert por `idcustomer`). Depois de uma carga
completa com a coluna, todo cliente que veio certo fica com a posição em todas as linhas.

O cliente cuja chamada falhou fica com as linhas antigas, sem posição. Para esse cliente, a plataforma volta à ordem
pelo conteúdo, e a carga dele traz o aviso **`LAKE_SEM_ORDEM_DA_API`** (aba Integrações → Metryx), só quando isso
atinge o balanço. Não precisa de recarga especial.

## Como conferir depois

```sql
-- toda linha de cliente com posição, e posições sem buraco nem repetição
SELECT idcustomer, count(*) AS linhas, count(posicao_na_api) AS com_posicao,
       min(posicao_na_api) AS primeira, max(posicao_na_api) AS ultima,
       count(DISTINCT posicao_na_api) AS distintas
FROM metryx.stg_balanco_pecuario GROUP BY idcustomer ORDER BY idcustomer;
-- esperado por cliente: com_posicao = linhas = distintas, primeira = 0 e ultima = linhas - 1
```

Na plataforma, `python -m app.etl metryx-lake` não deve trazer mais o aviso `LAKE_SEM_ORDEM_DA_API`. Os bezerros
mamando devem voltar a bater com a carga pela API, exceto onde o dado mudou no Metryx desde 19/11/2026.
