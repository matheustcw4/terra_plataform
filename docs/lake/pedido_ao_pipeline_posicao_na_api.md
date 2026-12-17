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

## Conferido em 16/12/2026: a ordem da própria API muda entre chamadas

A carga pelo Lake no EC2 (16/12, 16h53 de Cuiabá, sobre a cópia do banco da VPS) foi comparada com a carga pela API
que a VPS fez às 03h01 do mesmo dia. As duas respostas ficam lado a lado no bruto da plataforma (`raw.payload`).

- **A coluna está certa.** Não houve o aviso `LAKE_SEM_ORDEM_DA_API`, e cada cliente tem as posições de 0 a n − 1,
  sem buraco nem repetição. O pipeline conta a posição no stream do JSON, no mesmo laço que grava as linhas, e não
  reordena nada depois. A chamada dele é a mesma da plataforma: um GET só, sem parâmetro nem paginação.
- **A ordem é da própria API, e ela muda entre chamadas.** O bruto das cargas diárias da VPS mostra a ordem trocando
  sem nenhum registro novo:
  - Pedro de Sousa Junqueira: de 05/12 para 06/12, 0 registros novos e 2.517 posições trocadas; de 06/12 para 07/12,
    a ordem volta;
  - Maister: de 04/12 para 05/12, 0 registros novos e 18.470 posições trocadas;
  - U6: de 05/12 para 06/12, 0 registros novos e 4.497 posições trocadas.

  Parece um `ORDER BY` incompleto do lado do Metryx, em que a ordem depende do plano da consulta. A chamada do
  pipeline (05h30 de Brasília) pegou uma ordem, e a da VPS (03h01 de Cuiabá) outra.
- **O efeito no estoque.** O que inverte é a ordem de dois registros da mesma coorte no mesmo dia, justamente o empate
  que o desempate "primeiro" decide (`saldo.py`).
  - No cliente Pedro de Sousa Junqueira (`21a1369e-...`), há 20 dias de coorte com dois registros de quantidades
    diferentes. Nos 20, a ordem entre os dois está invertida. Por exemplo, Bezerras F nascidas em 11/23, em
    31/01/2024: a API trouxe 80 e 0; o Lake, 0 e 80.
  - Isso dá 18 fins de mês diferentes nesse cliente, todos de bezerros mamando (Bezerro M em jan/2024: 785 pela API
    e 20 pelo Lake).
  - Nos 11 clientes, são 53 fins de mês de estoque diferentes.
- **Consequência.** O desempate pela posição não se reproduz nem entre duas chamadas à API. O estoque da VPS desses
  dias também muda de uma carga para outra. A correção não é no pipeline: é trocar, no `saldo.py`, o desempate pela
  posição por uma regra pelo conteúdo. A regra ainda vai ser escolhida.
  - Um indício para a escolha: nos 58 meses em que o ajuste de inventário diverge, a ordem da API das 03h01 deu ajuste
    menor em 41 (27.899 cabeças de |ajuste|, contra 33.705 pela ordem do Lake).
  - A conferência que decide é o inventário do relatório do próprio Metryx nesses meses.
- **O estudo das regras (16/12/2026).** Nos 17 clientes do bruto de 16/12, sem chamar a API, as quatro regras
  foram comparadas pelo ajuste de inventário dos bezerros mamando (o que o inventário não explica pelos
  movimentos). Pelo "primeiro", 62.542 cabeças; pelo "maior", 50.872; pelo "menor", 66.228; e com o zero
  vencendo, 69.705.
  - Em 85% dos empates com um registro zerado, o registro seguinte da coorte continua no valor maior: o zero é
    um registro fantasma.
  - Só o `amount` varia entre os registros empatados; nenhum campo dá a hora ou a ordem do evento.
  - O DMG da Serra Dourada e o rebanho médio de jul–set/2026 do U6 e da Maister dão o mesmo nas quatro regras.
  - Na VPS, de 27/11 a 16/12, a Fazenda Junqueira mostrou 41 bezerros mamando em 31/01/2024 em três cargas e
    1.457 nas outras. Na carga de 16/12, 10 clientes tinham 346 fins de mês diferentes do "maior".

  **Recomendação: o "maior", a mesma regra das outras categorias. Pendente: o usuário valida** (por exemplo,
  pelo inventário do Metryx da Fazenda Junqueira em 31/01/2024: 1.457 bezerros mamando pelo "maior" e 41 pelo
  "menor"). Com o "maior", a `posicao_na_api` deixa de ser necessária.
- **Centavos.** Os lançamentos diferem de R$ 0,01 a R$ 0,20 por fazenda, nas mesmas linhas. A API manda valores com
  até 19 casas, e o Lake grava em `numeric(38,10)`. A plataforma arredonda cada linha para 2 casas
  (`numeric(16,2)`), então o valor passa por dois arredondamentos: um x,xx4999999... vira x,xx50000000 e sobe um
  centavo.
  - No bruto da Maister, 48 valores mudam de centavo por esse caminho, somando R$ 0,48. É exatamente a soma das
    diferenças nas fazendas dela.
  - Para bater no centavo, o Lake teria de guardar o valor com a precisão inteira. Sem isso, a diferença fica em
    centavos.
