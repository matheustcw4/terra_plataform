# Teste de carga: 40 usuários no desenho EC2 + RDS (15/12/2026)

Mede o desenho proposto para a produção: a API no EC2 aplicações (t3.medium) e o banco da plataforma no RDS do Lake
(db.t4g.medium), com 40 pessoas usando o painel ao mesmo tempo e filtrando.

## Como foi montado

- **Banco:** um Postgres 16 em container com o tamanho do RDS: 2 vCPU, 4 GB, `shared_buffers` de 1 GB e
  `effective_cache_size` de 2 GB, como o RDS calcula para 4 GB. Dentro dele, uma cópia do `terra_validacao`: 323
  fazendas, 111 clientes, 411 mil lançamentos e 94 mil movimentos, com planilhas e Metryx. Os papéis `app_owner`,
  `app_user` e `app_etl` são os de produção, com o RLS com FORCE em 37 tabelas.
- **API:** a imagem de produção (`backend/Dockerfile`, uvicorn com 2 workers) em container com 2 vCPU e 4 GB, o
  tamanho do t3.medium.
- **40 usuários de teste:**
  - 2 admins, que veem tudo;
  - 30 técnicos, com 1 a 4 clientes cada (de 1 a 20 fazendas);
  - 8 gestores, com um cliente só.
- **O comportamento de cada pessoa** (`validacao/carga/simulador.py`):
  - entra (login e escopo);
  - repete um ciclo: escolhe cliente, fazendas, safra ou ano e às vezes alguns meses no MENU, que pede as versões do
    plano;
  - abre de 2 a 5 páginas, às vezes com o filtro da situação dos lançamentos;
  - em 8% dos ciclos exporta o PDF (o boletim analítico) e em 10% abre as pendências;
  - a mesma página com o mesmo filtro não é pedida de novo, porque o front guarda o que já abriu.
- **A carga do Metryx junto com o uso:** o túnel estava fechado, então em vez de ler o Lake ela recarregou os 17
  clientes a partir do bruto guardado, forçada, dentro do container da API. A escrita no banco é a mesma da carga pelo
  Lake, e a carga divide a CPU com a API, como o worker no EC2.

## Cenários

- **a_realista:** 40 pessoas entrando ao longo de 60 s e usando o painel por 5 min, com 3 a 8 s entre os cliques.
- **b_pico:** 40 pessoas clicando sem parar (pausa de 0 a 0,2 s), por 2 min: cerca de 10 vezes o uso normal.
- **c_metade:** os mesmos cenários com 1 vCPU em cada máquina. É a estimativa conservadora para a AWS, porque o núcleo
  desta máquina (i9-13900HX) é bem mais rápido que o vCPU do t4g ou do t3.
- **d_base:** 0,4 vCPU em cada máquina, o limite de base do t4g.medium e do t3.medium (20% por vCPU), como se os
  créditos de CPU tivessem acabado.
- **e_com_etl:** o uso normal, com a recarga do Metryx começando 40 s depois do início.

## Resultados

| cenário | pedidos/s | páginas p95 | páginas até 1 s | CPU API média / p90 | CPU banco média / p90 | conexões (máx.) |
|---|---|---|---|---|---|---|
| a_realista | 6,7 | 40 ms | 100% | 7% / 16% | 10% / 24% | 7 |
| b_pico | 76,2 | 524 ms | 99,3% | 142% / 183% | 157% / 200% | 29 |
| c_metade_realista | 6,6 | 43 ms | 100% | 7% / 16% | 9% / 27% | 10 |
| c_metade_pico | 49,0 | 818 ms | 97,4% | 70% / 91% | 82% / 104% | 28 |
| d_base_realista | 6,6 | 64 ms | 100% | 7% / 14% | 10% / 23% | 10 |
| e_com_etl | 6,8 | 60 ms | 100% | 22% / 86% | 22% / 68% | 12 |

Na CPU, 100% é um vCPU inteiro, e as duas máquinas têm 200%. "Páginas" são todos os pedidos de tela, sem o login, o
escopo e o PDF.

**Tempo de cada pedido no uso normal (a_realista) e no pico (b_pico), p50 / p95 em ms:**

| pedido | uso normal | pico | KB |
|---|---|---|---|
| versões do plano (MENU) | 13 / 20 | 157 / 429 | 0,4 |
| Previsto × Realizado | 28 / 44 | 237 / 602 | 4,5 |
| Financeiro | 38 / 64 | 349 / 822 | 3,1 |
| Movimentação | 20 / 30 | 244 / 541 | 1,6 |
| Vendas abate / em pé | 18 / 27 e 16 / 24 | 181 / 445 e 178 / 436 | 2,7 |
| Compras, Nascimentos, Mortes, Transferências | 17–21 / 26–33 | 179–245 / 433–525 | 1,6–2,8 |
| Pendências | 11 / 18 | 139 / 364 | 17,7 |
| PDF (boletim analítico) | 342 / 519 | 3.268 / 6.418 | 54,5 |
| escopo (uma vez por login) | 170 / 255 | 3.414 / 7.140 | 12,8 |
| login | 58 / 72 | 12.011 / 15.779 | 0,3 |

**Erros:** nenhum erro da API (nenhum 4xx ou 5xx). De cerca de 23 mil pedidos, 15 caíram com "Server disconnected" em
cerca de 3 ms, sem nada no log da API. É a corrida do keep-alive: o uvicorn fecha a conexão ociosa depois de 5 s, e o
cliente do teste reaproveitou uma conexão que estava sendo fechada. O navegador e o Caddy (Go) repetem sozinhos esse
pedido.

**A carga do Metryx:** os 17 clientes foram recarregados em 84 s. Durante a carga, o p95 das páginas subiu de 40 ms
para 60 ms.

## O que isso diz

- **40 usuários ficam muito longe do limite.** No uso normal, cada pessoa faz cerca de 0,17 pedido por segundo, e as
  duas máquinas usam em média um décimo de um vCPU.
- **Capacidade estimada:** 76 pedidos/s com 2 vCPU e 49 pedidos/s com metade da CPU, ainda com o p95 abaixo de 1 s.
  Isso equivale a algo entre 290 e 450 pessoas usando ao mesmo tempo. Os 40 de hoje usam de 9% a 14% disso.
- **Mesmo sem créditos de CPU** (0,4 vCPU por máquina), o uso normal dos 40 fica com o p95 de 64 ms. O login vai a
  0,8 s e o escopo a 1,3 s no p95, uma vez por sessão.
- **Custo dos créditos:** o banco ficou em média em 10% de um vCPU, que são 5% da instância. O limite de base do
  t4g.medium é 20% da instância, então o uso normal não gasta crédito.
- **O ponto mais pesado é o pico de logins.** Com 40 logins em 10 s e a CPU já cheia, o login chegou a 16 s, porque o
  argon2 disputa a CPU com as páginas. No uso normal, os logins se espalham e levam 60–70 ms.

## O que o teste não cobre

- **A rede:** EC2 e RDS conversam pela VPC, a cerca de 0,3–1 ms por ida e volta; aqui foi a rede do Docker. Cada
  pedido faz em média 14 comandos no banco (com o BEGIN, a marcação do usuário para o RLS e o COMMIT), o que deve
  somar de 5 a 15 ms por pedido na AWS.
- **O processador:** o fator de velocidade entre esta máquina e o Graviton2/Xeon da AWS é estimado. O cenário com
  metade da CPU cobre a diferença com folga, mas só a medição no EC2 confirma.
- **A carga diária do pipeline no RDS** (dlt, 05h30): não foi simulada. Ela roda fora do horário de uso.
- **O disco:** o banco (542 MB) cabe na memória (1 GB de `shared_buffers`), então o disco do RDS (gp3) quase não
  entra depois que o cache aquece.
- **O front e o TLS:** os arquivos do front saem do Caddy, e o TLS custa pouco perto disso.

## Recomendações

- Aumentar o `--timeout-keep-alive` do uvicorn (o padrão é 5 s) para um valor acima do tempo ocioso do Caddy. Hoje
  essa corrida é invisível para o usuário, mas sem isso cada conexão parada por 5 s é refeita.
- Pool de conexões: no pico, a API abriu 29 de 30 conexões possíveis (2 workers com 5 + 10 cada). Para 40 pessoas
  sobra; se os workers aumentarem, somar as conexões do pipeline e da carga e conferir o `max_connections` do RDS.
- Repetir este teste no EC2 de verdade antes de abrir para a equipe: o mesmo `validacao/carga/simulador.py`, com o
  `BASE` apontando para a API no EC2 e usuários de teste num banco de ensaio.

## Como repetir

Os roteiros estão em `backend/validacao/carga/`:
- `usuarios.py` cria os 40 usuários;
- `simulador.py NOME --usuarios 40 --duracao 300 --rampa 60 --pausa 3 8` roda um cenário;
- `cenarios.sh` encadeia os cenários;
- `comparar_cenarios.py` junta os resultados em tabelas.

As senhas de teste ficam num `carga.env` ao lado dos roteiros, que não vai para o git.
