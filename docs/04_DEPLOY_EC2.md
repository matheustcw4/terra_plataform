# Deploy no EC2 aplicações (AWS), com o banco no RDS do Lake

> **Onde a plataforma vai rodar:** no "EC2 aplicações" da pilha `terra-dados` (decisão de 14/12/2026), no lugar da VPS.
>
> **O banco:** fica num banco `plataforma`, irmão do `dw` do Lake, no mesmo RDS.
>
> **O Metryx:** vem do Lake. Os pipelines já chamaram a API do Metryx; a plataforma não chama mais.
>
> O guia da VPS (`03_DEPLOY_VPS.md`) vale até a troca.
>
> **Estado (preparado em 15/12/2026):**
> - nada daqui foi rodado na AWS ainda;
> - o roteiro do banco foi ensaiado num Postgres 16 local com as restrições do RDS (seção 3.3).

## 1. Como fica

| Onde | O quê |
|---|---|
| EC2 aplicações | `i-0a9e9953afcebbe89`, t3.medium, Amazon Linux 2023, IP fixo `18.216.102.34`; sem SSH, só o Session Manager |
| RDS | `terra-dados-pg.cty2kaymeh9j.us-east-2.rds.amazonaws.com`, PostgreSQL 16.13, db.t4g.medium; o `dw` é dos pipelines e o `plataforma` é nosso |
| Configuração | `.env.ec2` no EC2: domínio, endereço do RDS e agendas, sem senha (modelo: `.env.ec2.example`) |
| Senhas | o segredo `terra-plataforma/producao` do Secrets Manager. O roteiro do banco grava; o `docker/ec2/montar_segredos.sh` escreve no `.env.segredos` do EC2 (só do root) |

O `docker-compose.ec2.yml` sobe os mesmos serviços da VPS, menos o Postgres:

| Serviço | O que faz | Credencial |
|---|---|---|
| `redis` | a fila das cargas | — |
| `migracao` | `alembic upgrade head` a cada subida, e sai | `terra_migracao`, que vira `app_owner` |
| `api` | FastAPI (uvicorn, 2 processos, keep-alive de 75 s) | `app_user` (RLS) |
| `worker` | as cargas, uma por vez; o Metryx pelo Lake | `app_etl` e, no `dw`, `plataforma_producao` |
| `beat` | dispara as cargas nos horários de `AGENDA_*` | — |
| `web` | Caddy: o painel e `/api`, com HTTPS automático (portas 80 e 443) | — |
| `backup` | `pg_dump` diário do `plataforma` no disco do EC2 | `terra_migracao`, que vira `app_owner` |

Os papéis no RDS são os da VPS, mais o login de migração e o leitor do Lake:

| Papel | Banco | Para quê |
|---|---|---|
| `app_owner` | plataforma | dono de tudo; NOLOGIN, BYPASSRLS (as migrações e as funções `SECURITY DEFINER` dependem disso) |
| `terra_migracao` | plataforma | login da migração, do backup, da restauração e do `app.comandos`. É membro do `app_owner` só para o `SET ROLE` e não herda nada; sozinho, não lê nenhuma tabela |
| `app_user` | plataforma | a API, com RLS de verdade |
| `app_etl` | plataforma | o worker, com as políticas próprias |
| `plataforma_producao` | dw | lê os schemas `metryx` e `planilhas`; toda transação dele é só de leitura |

O `plataforma_leitura`, o leitor da cópia de teste (`dados_exemplo/lake/conectar_lake.py`), fica como está. Produção tem
o seu leitor, para que trocar um não derrube o outro.

O que muda em relação à VPS:
- **Não há superusuário.** Quem fazia o trabalho do `postgres` agora é o `terra_migracao`, depois do `SET ROLE app_owner`:
  - o Alembic já fazia o `SET ROLE app_owner`;
  - o `app.comandos` passou a fazer;
  - o backup faz pelo `pg_dump --role`.
- **Toda conexão com o RDS usa TLS e confere o certificado** (`PGSSLMODE=verify-full`).
- **O fuso do banco é `America/Cuiaba`**, como o Postgres da VPS. No RDS o padrão é UTC, e o roteiro acerta isso no
  banco.
- **A carga do Metryx lê o Lake** quando o `LAKE_URL` está configurado (`app/tasks/cargas.py`). O "Atualizar agora" também
  lê o Lake, que só muda depois da carga diária do pipeline.
- **A agenda do Metryx fica às 06h30 de Cuiabá.** A carga do pipeline começa às 05h30 de Brasília (04h30 de Cuiabá) e pode
  levar até 1 hora, então sobra 1 hora de folga.

### 1.1 O que depende de fora

Do **projeto dos pipelines** (o template `terra-dados.yaml`, aplicado por *change set*):

```yaml
  SgAplicacoes:
    Properties:
      SecurityGroupIngress:
        - { IpProtocol: tcp, FromPort: 80, ToPort: 80, CidrIp: 0.0.0.0/0, Description: painel - certificado e redirecionamento }
        - { IpProtocol: tcp, FromPort: 443, ToPort: 443, CidrIp: 0.0.0.0/0, Description: painel }

  FuncaoAplicacoes:            # mais uma política, ao lado da gravar-planilhas
    Properties:
      Policies:
        - PolicyName: segredos-da-plataforma
          PolicyDocument:
            Version: "2012-10-17"
            Statement:
              - Effect: Allow
                Action: secretsmanager:GetSecretValue
                Resource: !Sub arn:aws:secretsmanager:${AWS::Region}:${AWS::AccountId}:secret:terra-plataforma/*
```

O segredo fica num prefixo próprio (`terra-plataforma/`) para o EC2 dos pipelines, que lê `terra-dados/*`, não ver as
senhas da plataforma. Opcional: um `s3:PutObject` em `backups/plataforma/*` do bucket, para copiar os backups para fora
do EC2 (seção 7.2).

A `gravar-planilhas` (`s3:PutObject` em `planilhas/*` do bucket do pipeline) já existia e agora é usada pelo worker,
na cópia das planilhas carregadas pela tela (seção 7.3).

De **você**:
- o registro DNS `A` do domínio do painel apontando para `18.216.102.34`, com TTL baixo (300) na véspera da troca;
- a chave de deploy (só leitura) no GitHub para o EC2 clonar o repositório (seção 4);
- rodar o roteiro do banco, cujo `criar` usa o usuário mestre do RDS (seção 3);
- marcar a janela da troca e avisar a equipe;
- decidir a retenção dos backups automáticos do RDS. Hoje são 7 dias, no template (`BackupRetentionPeriod`), e valem para
  o `dw` e o `plataforma` juntos; o RDS aceita até 35.

O código do EC2 precisa estar na `main`:
- o adapter do Lake (`app/etl/adapters/metryx/lake.py`);
- este compose e os roteiros de `docker/ec2/`.

## 2. O túnel até o RDS (máquina Windows)

O RDS só abre para os dois EC2 da pilha. Da máquina Windows, chega-se a ele por um túnel do Session Manager pelo EC2 dos
pipelines. O túnel fica aberto num terminal enquanto se usa:

```powershell
& "$env:LOCALAPPDATA\Programs\Amazon\AWSCLIV2\aws.exe" ssm start-session --target i-0257a2becea2f12af --document-name AWS-StartPortForwardingSessionToRemoteHost --parameters "host=terra-dados-pg.cty2kaymeh9j.us-east-2.rds.amazonaws.com,portNumber=5432,localPortNumber=5442" --profile terra --region us-east-2
```

O RDS aparece em `127.0.0.1:5442`. Use o CLI 2 do caminho acima: o `aws` do PATH é o CLI 1, e o perfil `default` é de
outra conta.

## 3. O banco no RDS (uma vez)

O roteiro `docker/ec2/preparar_banco_no_rds.py` roda na máquina Windows, com o Python da cópia e o túnel aberto:
- a senha do mestre vem do Secrets Manager (perfil `terra`) e fica só na memória;
- as senhas novas são sorteadas ali e vão só para o segredo `terra-plataforma/producao`;
- nada aparece na tela ou na linha de comando;
- o Postgres recebe só o hash SCRAM das senhas, nunca o texto.

Primeiro, a conferência, que não muda nada:

```powershell
& .\backend\.venv\Scripts\python.exe -I .\docker\ec2\preparar_banco_no_rds.py conferir
```

Ela mostra a versão do servidor, se a conexão usa TLS e o que já existe. Mostra também o ponto que decide o resto: **se o
mestre consegue dar o BYPASSRLS**. Ela tenta criar um papel com BYPASSRLS numa transação e desfaz, porque a documentação
da AWS não diz se o mestre pode.

No RDS `terra-dados-pg`, em 16/12/2026, a resposta foi "sim" (PostgreSQL 16.13). O RDS exige TLS: o `rds.force_ssl`
vale 1 no grupo de parâmetros `default.postgres16`, embora não apareça pelo SQL. Com "sim", crie tudo:

```powershell
& .\backend\.venv\Scripts\python.exe -I .\docker\ec2\preparar_banco_no_rds.py criar
```

O `criar` cria ou reaplica:
- os papéis da seção 1;
- o banco `plataforma` (dono `app_owner`, fuso de Cuiabá, sem acesso do `PUBLIC`, `CONNECT` só para os três logins);
- no `dw`, a leitura do `plataforma_producao`;
- o segredo.

No fim, mostra o endereço do RDS. Rodar de novo reaplica tudo com as mesmas senhas. O mestre fica membro do `app_owner`
só durante o roteiro: o Postgres 16 exige isso para criar um banco com esse dono.

### 3.1 Se o mestre não puder dar o BYPASSRLS

No RDS de hoje ele pode (acima); esta seção fica para um RDS novo. O `criar` para antes de mudar qualquer coisa, e é preciso decidir. O `app_owner` precisa passar pelo RLS em três lugares:
- nas migrações;
- nas funções `SECURITY DEFINER` do login e do acesso (`app.dados_de_login`, `app.fazendas_visiveis`), que leem as
  tabelas de acesso;
- no backup.

A recomendação é uma migração que tira o `FORCE ROW LEVEL SECURITY` das tabelas:
- **Por que funciona:** sem o FORCE, o dono de uma tabela já não passa pelo RLS dela, e o `app_owner` é dono de todas.
- **O que fica igual:** para o `app_user` e o `app_etl` nada muda, porque eles não são donos. É o mesmo resultado de
  hoje, quando o BYPASSRLS do dono já anula o FORCE.
- **O que muda junto:**
  - o `app/db/rls.py` deixa de pôr o FORCE;
  - o `docker/postgres/init/01-papeis.sh` cria o `app_owner` sem BYPASSRLS, para o desenvolvimento ficar igual à
    produção;
  - os testes de migração passam a conferir o dono e não o atributo;
  - o roteiro ganha a opção de criar o `app_owner` sem BYPASSRLS.

A outra saída seria manter o FORCE e criar uma política para o `app_owner` em cada tabela. Ela não é recomendada: o
`pg_dump` passaria a esbarrar no RLS e o backup precisaria do `--enable-row-security`.

### 3.2 Trocar as senhas

```powershell
& .\backend\.venv\Scripts\python.exe -I .\docker\ec2\preparar_banco_no_rds.py criar --trocar-senhas
```

As senhas valem no banco na hora. No EC2, rode `bash docker/ec2/montar_segredos.sh` e `terra up -d` em seguida: no
intervalo, a plataforma não conecta.

### 3.3 O ensaio local (15/12/2026)

Num Postgres 16 com TLS na porta 5442, o "mestre" foi um login com `CREATEDB CREATEROLE`, sem superusuário, membro do
dono do Lake, como o `terra_admin` do RDS. O Secrets Manager foi trocado por um cofre na memória. Resultado:

| Caso | Resultado |
|---|---|
| mestre sem BYPASSRLS | o `conferir` e o `criar` dizem "não" e nada é criado |
| mestre com BYPASSRLS, `criar` duas vezes | tudo criado; na segunda vez, as mesmas senhas |
| permissões | o `app_user` não conecta no `dw`; o leitor do Lake lê o `metryx`, não grava e não conecta no `plataforma`; o mestre sai só com a ADMIN do `app_owner`; o `terra_migracao` tem só o SET |
| `restaurar` no banco vazio | um dump do banco de validação (167 MB, 323 fazendas, 411 mil lançamentos), numa transação; versão 0032, as 37 tabelas com RLS e o `app_user` sem login sem ver fazenda nenhuma |
| `restaurar` de novo | recusa: o banco já tem dados |
| `restaurar --substituir` | troca os dados pelos do dump |
| `restaurar` de um dump cortado | falha antes de tocar no banco, e os dados continuam lá |
| depois da restauração | o `alembic upgrade head` não muda nada; o `criar-usuario` funciona; o backup (`backup.sh` com `PAPEL_DO_BACKUP`) grava 160 MB; o `app_etl` vê as 323 fazendas; a API como `app_user` faz login e abre a Movimentação |

O ensaio achou três defeitos, já corrigidos:
- No Postgres 16, um mestre que não é superusuário não pode citar o `NOSUPERUSER` num `ALTER ROLE`.
- O `pg_restore --clean` esbarra nas tabelas particionadas (`raw.payload`). A restauração passou a ser o
  `docker/backup/restaurar.sh`, que:
  - converte o dump inteiro em SQL antes de tocar no banco;
  - numa transação só, apaga o que é do `app_owner` (`DROP OWNED`) e carrega o dump.

  Com isso, a restauração não precisa do mestre nem de apagar o banco.
- O `app.comandos` usava a credencial de migração sem o `SET ROLE app_owner`: no RDS, o `criar-usuario` esbarraria no RLS.

No ensaio, a restauração levou de 3 a 3,5 minutos e o backup, 3, tudo numa máquina só. No RDS, a restauração
deve levar mais: o dump vira 2,4 GB de SQL, que passam todos pelo túnel. Esse SQL fica no `/tmp` do container
enquanto a restauração roda; no EC2, ele ocupa o disco de 30 GB.

## 4. O EC2 (uma vez)

Pelo Session Manager: no console, EC2 → instância `terra-dados-aplicacoes` → **Conectar** → **Session Manager**; ou, da
máquina Windows, numa janela só para isso:

```powershell
& "$env:LOCALAPPDATA\Programs\Amazon\AWSCLIV2\aws.exe" ssm start-session --target i-0a9e9953afcebbe89 --profile terra --region us-east-2
```

No cmd, o comando é o mesmo, sem o `&` e com `"%LOCALAPPDATA%\Programs\Amazon\AWSCLIV2\aws.exe"`. Você entra como
`ssm-user`; vire root:

```bash
sudo -i
```

A sessão cai depois de uns 20 minutos parada, e o comando que estava rodando morre junto. Por isso, o que demora (o
`terra build`, a restauração, uma carga) roda dentro do **tmux**, que mantém o terminal vivo no servidor:
- `tmux new -s terra` abre a sessão; se ela já existe, `tmux attach -t terra`;
- depois de uma queda, reconecte, rode `sudo -i` e `tmux attach -t terra`: a tela volta como estava;
- `Ctrl+B` e depois `D` sai sem parar nada; `Ctrl+B` e `C` abre uma segunda janela; `Ctrl+B` e `0` volta à primeira.

O Docker, com os plugins do compose e do buildx (o Amazon Linux 2023 traz o Docker sem os dois):

```bash
dnf install -y docker git nano tmux
systemctl enable --now docker
mkdir -p /usr/local/lib/docker/cli-plugins
curl -fsSL https://github.com/docker/compose/releases/download/v2.32.4/docker-compose-linux-x86_64 -o /usr/local/lib/docker/cli-plugins/docker-compose
curl -fsSL https://github.com/docker/buildx/releases/download/v0.20.1/buildx-v0.20.1.linux-amd64 -o /usr/local/lib/docker/cli-plugins/docker-buildx
chmod +x /usr/local/lib/docker/cli-plugins/*
docker compose version && docker buildx version
```

O código. O repositório é privado, então use uma chave de deploy só de leitura:

```bash
ssh-keygen -t ed25519 -f ~/.ssh/terra_deploy -N "" -C "ec2-aplicacoes-terra"
cat ~/.ssh/terra_deploy.pub
# no GitHub: repositório → Settings → Deploy keys → Add deploy key (só leitura), cole a chave
printf 'Host github.com\n  IdentityFile ~/.ssh/terra_deploy\n' >> ~/.ssh/config
ssh -T git@github.com    # "successfully authenticated"
mkdir -p /srv/terra/backups
git clone git@github.com:matheustcw4/terra_plataform.git /srv/terra/app
cd /srv/terra/app
```

Uma chave para o EC2 buscar o dump na VPS (seções 5 e 6). O EC2 não recebe arquivos, mas sai para a internet: ele
busca o dump por `scp`, de servidor para servidor (653 MB em 1min30s, em 16/12/2026):

```bash
ssh-keygen -t ed25519 -f ~/.ssh/vps_dump -N "" -C "ec2-aplicacoes-dump"
cat ~/.ssh/vps_dump.pub
```

Na VPS, autorize a chave só vinda do IP do EC2: cole a linha do `cat` no lugar de `ssh-ed25519 AAAA...`. Se o firewall
da VPS limita o SSH por IP, inclua o `18.216.102.34`. Depois da troca, apague a linha.

```bash
echo 'from="18.216.102.34" ssh-ed25519 AAAA... ec2-aplicacoes-dump' >> ~/.ssh/authorized_keys
```

O certificado do RDS, a configuração e as senhas:

```bash
curl -fsSo docker/ec2/certificados/rds-global-bundle.pem https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem
cp .env.ec2.example .env.ec2 && chmod 600 .env.ec2
nano .env.ec2                       # o domínio e o e-mail; o resto já vem certo
bash docker/ec2/montar_segredos.sh  # precisa da permissão da seção 1.1
echo "alias terra='docker compose -f /srv/terra/app/docker-compose.ec2.yml --env-file /srv/terra/app/.env.ec2 --env-file /srv/terra/app/.env.segredos'" >> ~/.bashrc
source ~/.bashrc
terra config --quiet && echo "configuração ok"
```

Os comandos abaixo usam o alias `terra`, sempre como root. Construa as imagens dentro do tmux (alguns minutos na
primeira vez):

```bash
terra build
```

## 5. O ensaio (antes da janela)

O ensaio usa uma cópia de hoje do banco da VPS, sem tirar a VPS do ar. Nas duas máquinas, `terra` é o alias do guia
dela: na VPS, o do `03_DEPLOY_VPS.md`; no EC2, o da seção 4.

O dump vai da VPS direto para o EC2, e a restauração roda no EC2, que fala com o RDS dentro da AWS. Pela máquina
Windows (`preparar_banco_no_rds.py restaurar`), a restauração manda o SQL inteiro pelo túnel. O banco da VPS vira 12 GB
de SQL, que passavam a 0,5 MB/s: seriam umas 6 horas (16/12/2026). Esse caminho fica para bancos pequenos.

1. **Na VPS**, um dump:

   ```bash
   terra exec -T db pg_dump -U postgres --format=custom terra > /srv/terra/backups/ensaio-ec2.dump
   ```

2. **No EC2**, traga o dump com a chave da seção 4. Use o mesmo usuário e o mesmo endereço do SSH da VPS; se a porta
   não for a 22, acrescente `-P porta`:

   ```bash
   df -h /
   scp -i ~/.ssh/vps_dump usuario@ip-da-vps:/srv/terra/backups/ensaio-ec2.dump /srv/terra/backups/
   ```

   A restauração precisa de uns 13 GB livres no disco do EC2, para o SQL temporário.

3. **No EC2, dentro do tmux**, pare a plataforma e restaure:

   ```bash
   cd /srv/terra/app
   terra stop
   terra run --rm --no-deps --entrypoint bash backup /restaurar.sh /backups/ensaio-ec2.dump
   ```

   - É o mesmo `restaurar.sh` da seção 7.1: numa transação só, ele troca tudo o que é do `app_owner` pelo dump. Se
     falhar, nada muda.
   - Em 16/12/2026, ficou 1min30s em "lendo" (o dump vira SQL) e uns 5 minutos em "carregando" (os 12 GB).
   - **Uma restauração por vez.** Duas ao mesmo tempo esperam uma pela outra (seção 9).
   - Para ver o progresso, abra uma segunda janela do tmux (`Ctrl+B` e `C`). A conta lê a posição do `psql` no SQL:

     ```bash
     PID=$(pgrep -x psql); for fd in /proc/$PID/fd/*; do case $(readlink $fd) in *.sql) TOTAL=$(stat -L -c %s $fd); POS=$(awk '/^pos/{print $2}' /proc/$PID/fdinfo/${fd##*/}); echo "$((POS*100/TOTAL))% ($((POS/1048576)) MB de $((TOTAL/1048576)) MB)";; esac; done
     ```

4. **No EC2**, confira as contagens e o RLS:

   ```bash
   terra run --rm --no-deps -T --entrypoint psql backup -X -c "SET ROLE app_owner" -f - < docker/ec2/contagens.sql
   terra run --rm --no-deps -T api python -c "from sqlalchemy import text; from app.db.session import engine_api; print(engine_api().connect().scalar(text('SELECT count(*) FROM core.fazenda')), 'fazendas para o app_user sem usuário')"
   ```

   As contagens têm de ser as da VPS (a mesma consulta, na seção 6, passo 2). O segundo comando tem de mostrar 0. Em
   16/12/2026: versão 0032, 324 fazendas, 38 usuários, 416.540 lançamentos e as 37 tabelas com RLS.

5. **No EC2**, uma carga do Metryx pelo Lake, só com o worker, sem o painel:

   ```bash
   terra up -d worker
   terra exec -T worker celery -A app.tasks.fila call cargas.metryx
   terra logs -f worker
   ```

   Os números do Metryx devem bater com os da VPS, menos o que mudou no Metryx desde a última carga dela. O
   resultado aparece no fim do log (`carga do Metryx: {'status': ...}`) e, com o painel de pé, na aba Integrações →
   Metryx.

   Em 16/12/2026, comparada com a carga pela API da VPS das 03h00 do mesmo dia:
   - Levou 3min45s: 17 clientes carregados e 1 com erro, o "TESTE - Kasé Metryx", que na VPS dá o mesmo erro (o token
     não tem a permissão da fazenda). Nenhum aviso `LAKE_SEM_ORDEM_DA_API`.
   - As contagens de todas as tabelas ficaram iguais.
   - Os movimentos do realizado e do planejado (cabeças, kg e valor por tipo) e o orçamento bateram exatamente.
   - Os lançamentos bateram a menos de centavos: de R$ 0,01 a R$ 0,20 por fazenda, nas mesmas linhas. A causa é o
     Lake arredondar na 10ª casa antes da plataforma arredondar na 2ª.
   - O estoque **não bateu** em 53 fins de mês de 11 fazendas (ex.: Fazenda Junqueira, jan/2024: 2.851 cabeças pela
     API e 1.435 pelo Lake).
     - O balanço tem os mesmos registros, em outra ordem. A ordem é da própria API, que muda de uma chamada para
       outra.
     - O desempate dos bezerros mamando ("primeiro" da lista, no `saldo.py`) depende dela. Por isso, nem duas cargas
       pela API garantem o mesmo estoque nesses dias.
     - A correção é uma regra de desempate pelo conteúdo, na plataforma. Detalhes em
       `docs/lake/pedido_ao_pipeline_posicao_na_api.md`, "Conferido em 16/12/2026".
     - **Pendente, com o usuário (16/12/2026):** o estudo recomenda o "maior", a regra das outras categorias.
       O usuário valida antes da troca da regra. Não trava a migração: a VPS, pela API, tem o mesmo problema.

6. **O painel, com HTTPS.** As portas 80 e 443 estão abertas para a internet (seção 1.1). Por isso o painel não usa
   `DOMINIO=:80`, que o deixaria público sem HTTPS.

   **Sem domínio, pelo IP** (decisão do usuário, 16/12/2026: não há DNS nem domínio por ora, e a VPS continua no ar):
   no `.env.ec2`, `DOMINIO=18.216.102.34` e `CERTIFICADO=ip`. O painel fica em `https://18.216.102.34`.
   - O Let's Encrypt emite certificado para IP desde janeiro de 2026, mas só o de 6 dias (perfil `shortlived`). O
     Caddy renova sozinho. Se ele falhar, o Caddy usa o certificado próprio, e o navegador avisa.
   - Quem entra pelo IP não manda o nome do servidor no TLS (SNI). Sem o `default_sni` do Caddyfile, o Caddy recusa
     a conexão (o navegador mostra erro de TLS).
   - Em 16/12/2026 o certificado saiu na primeira tentativa (validação `tls-alpn-01`, pela 443).

   **Com domínio:** crie o registro `A` do domínio (ou de um subdomínio de teste) em `18.216.102.34`, ponha o nome
   no `DOMINIO` e tire o `CERTIFICADO` (ou `CERTIFICADO=dominio`).

   Depois, suba tudo:

     ```bash
     terra up -d
     terra ps                              # api "healthy" e web de pé
     terra logs web | grep -i certificate  # o Caddy tirou o certificado
     ```

   - Confira o login, o MENU e as páginas de algumas fazendas de planilha e do Metryx. Confira também o backup, que
     sai na subida: `ls -lh /srv/terra/backups`.
   - Na troca, mudam só o `DOMINIO` e o registro do domínio de sempre. Depois dela, apague o subdomínio de teste.
   - Com o EC2 no ar ao lado da VPS, os dois bancos se separam: a planilha enviada numa não chega à outra, e o
     usuário criado numa não existe na outra. Combine com a equipe qual endereço usar. Para trazer a VPS de novo, o
     dump (passo 1) não precisa parar a VPS; a restauração (passos 2 a 4) apaga o que entrou no EC2.

7. **O teste de carga no EC2**: o mesmo de `docs/lake/teste_de_carga_2026-12-15.md`, de dentro da rede do compose (o
   túnel distorceria os tempos).
   - O `usuarios.py` cria os 40 usuários de teste.
   - O `simulador.py` roda com o `BASE` em `http://api:8000/api/v1`.
   - Os usuários de teste somem na troca, com a restauração.

O ensaio pode se repetir quantas vezes for preciso: cada restauração traz uma cópia nova. Depois, apague os dumps de
ensaio do EC2 e da VPS (`rm /srv/terra/backups/ensaio-ec2.dump` nas duas): eles têm dados de clientes.

## 6. A janela da troca

Em 16/12/2026 o EC2 entrou no ar pelo IP, ao lado da VPS, sem parar a VPS (decisão do usuário). Esta janela fica para
quando o domínio passar para o EC2 e a VPS for desligada.

Na véspera:
- baixe o TTL do registro DNS para 300;
- avise a equipe do horário;
- confira que o ensaio passou.

1. **Na VPS**, pare quem escreve. O painel sai do ar; o banco fica de pé:

   ```bash
   terra stop web api worker beat
   ```

2. **Na VPS**, as contagens, para comparar no fim:

   ```bash
   terra exec -T db psql -U postgres -d terra -At -F ' ' -c "
   SELECT 'alembic', (SELECT version_num FROM alembic_version)
   UNION ALL SELECT 'clientes', count(*)::text FROM core.cliente
   UNION ALL SELECT 'fazendas', count(*)::text FROM core.fazenda
   UNION ALL SELECT 'usuarios', count(*)::text FROM core.usuario
   UNION ALL SELECT 'acessos', count(*)::text FROM core.usuario_fazenda
   UNION ALL SELECT 'movimentos', count(*)::text FROM fato.mov_animal
   UNION ALL SELECT 'lancamentos', count(*)::text FROM fato.lancamento_financeiro
   UNION ALL SELECT 'orcamento', count(*)::text FROM fato.orcamento_financeiro
   UNION ALL SELECT 'estoque_mensal', count(*)::text FROM fato.estoque_mensal
   UNION ALL SELECT 'cargas', count(*)::text FROM ingest.job
   UNION ALL SELECT 'tabelas_com_rls', count(*)::text FROM pg_class WHERE relrowsecurity AND relforcerowsecurity"
   ```

3. **Na VPS**, o dump final:

   ```bash
   terra exec -T db pg_dump -U postgres --format=custom terra > /srv/terra/backups/troca-ec2.dump
   ```

4. **No EC2, dentro do tmux**, traga o dump e restaure por cima do ensaio:

   ```bash
   scp -i ~/.ssh/vps_dump usuario@ip-da-vps:/srv/terra/backups/troca-ec2.dump /srv/terra/backups/
   cd /srv/terra/app
   terra stop
   terra run --rm --no-deps --entrypoint bash backup /restaurar.sh /backups/troca-ec2.dump
   terra run --rm --no-deps -T --entrypoint psql backup -X -c "SET ROLE app_owner" -f - < docker/ec2/contagens.sql
   ```

   As contagens têm de ser as do passo 2. Pelo ensaio, o painel fica fora do ar uns 15 minutos entre o passo 1 e este:
   o dump na VPS, 1min30s de cópia e uns 7 minutos de restauração.

5. **No EC2**, o domínio de verdade no `.env.ec2` (`DOMINIO=painel...`) e tudo de pé:

   ```bash
   terra up -d
   terra ps
   ```

6. **No DNS**, aponte o registro `A` para `18.216.102.34`. Quando o nome resolver para o EC2, o Caddy tira o certificado
   sozinho (`terra logs -f web` mostra).

   ```bash
   dig +short painel.exemplo.com.br        # 18.216.102.34
   ```

7. **Confira:**
   - o login pelo endereço de sempre;
   - a aba Integrações, com o histórico vindo junto;
   - uma importação de planilha;
   - uma carga do Metryx (`terra exec worker celery -A app.tasks.fila call cargas.metryx`).

8. **Na VPS**, desligue tudo sem apagar o volume do banco, e guarde a VPS e o `troca-ec2.dump` por 30 dias. Apague
   também a linha `ec2-aplicacoes-dump` do `~/.ssh/authorized_keys` (seção 4):

   ```bash
   terra down
   ```

**Voltar atrás:**
- **Antes do DNS mudar:** `terra start` na VPS, e nada se perdeu.
- **Depois:** o que entrou no EC2 (planilhas enviadas, usuários novos) não existe na VPS. Volte só por um dump do EC2
  restaurado na VPS.

## 7. Operação

```bash
terra ps                                   # tudo de pé? (api "healthy")
terra logs -f worker                       # as cargas
terra logs --since 24h beat                # quando cada carga foi disparada
terra exec worker celery -A app.tasks.fila call cargas.metryx         # o Metryx pelo Lake, agora
terra exec worker celery -A app.tasks.fila call cargas.importacoes    # a fila das planilhas enviadas pela tela
terra run --rm -it migracao python -m app.comandos criar-usuario --email voce@terra.com --nome "Seu Nome" --admin
```

Consultas no banco, como dono:

```bash
terra run --rm --no-deps --entrypoint psql backup -c "SET ROLE app_owner" -c \
  "SELECT fonte, status, iniciado_em, unidades_carregadas, unidades_com_erro FROM ingest.job ORDER BY criado_em DESC LIMIT 10"
```

Atualizar a versão:

```bash
cd /srv/terra/app && git pull && terra up -d --build && terra ps
```

### 7.1 Backup e restauração

Há duas camadas:
- **Os backups automáticos do RDS**, com 7 dias de recuperação a qualquer momento. Eles cobrem a instância inteira (o
  `dw` e o `plataforma`) e restauram numa instância nova. São o último recurso, combinado com o projeto dos pipelines.
- **O `pg_dump` diário só do `plataforma`**, às 03h de Cuiabá, em `/srv/terra/backups`. São 14 dias (`DIAS_DE_BACKUP`).

Para restaurar um desses dumps no próprio EC2, use a mesma versão do código do dump:

```bash
terra stop web api worker beat backup
terra run --rm --no-deps --entrypoint bash backup /restaurar.sh /backups/terra-AAAAMMDD-HHMM.dump
terra up -d
```

O `restaurar.sh` é o mesmo do `restaurar` da máquina Windows. Ele troca tudo o que é do `app_owner` pelo dump numa
transação só: se falhar, nada muda. O banco, o fuso e os acessos ao banco ficam. Depois, a migração sobe o banco até
a versão do código, se o dump for de uma versão anterior.

### 7.2 Cópia dos backups para fora do EC2

O disco do EC2 tem 30 GB, e um backup que fica só nele some junto com ele. Com o `s3:PutObject` da seção 1.1, uma linha
no cron do root copia os dumps do dia para o bucket, e o versionamento do bucket guarda o histórico:

```bash
aws s3 cp /srv/terra/backups/ s3://terra-dados-planilhas-147248321191/backups/plataforma/ --recursive --exclude "*" --include "terra-$(date +%Y%m%d)-*.dump"
```

### 7.3 A cópia das planilhas para o S3 do pipeline

A planilha carregada pela tela vai para o bucket que o pipeline das planilhas lê, com os mesmos bytes, numa pasta
por fazenda e, dentro dela, uma pasta por versão, no formato do envio inicial do Drive:

`planilhas/<código>/<FAZENDA sem acento>/<data em que o Excel salvou>_<md5 8>/<nome do arquivo>`

Ex.: `planilhas/213/SANTA MARIA- MARCA 30/2026-11-06T135150Z_09b89003/RELATÓRIO - 213 - SANTA MARIA- MARCA 30.xlsm`.
O S3 guarda todas as versões e nada é sobrescrito (pedido do usuário, 16/12/2026). A DAG `planilhas_ingestao` do
pipeline (05h30) lê só os arquivos novos, carrega de cada fazenda a versão que o Excel salvou por último e faz o
insert/update no schema `planilhas` do Lake, que fica só com a mais recente. O contrato é o
`airflow/docs/contrato-planilhas-s3.md`, no projeto dos pipelines, e o código fica em `backend/app/etl/copia_s3.py`.

- **Quem copia:** o worker, depois da carga e da conferência do acesso de quem enviou. Copiam as importações
  `carregada`, `carregada_com_avisos` e `inalterada`; `ignorada` e `erro` não copiam. Reenviar o mesmo arquivo pela
  tela sai `inalterada` e recupera uma cópia que faltou.
- **Com falha** (o S3 fora do ar, a permissão), a carga continua valendo: o arquivo fica na importação, e a fila
  tenta de novo a cada envio e a cada 5 minutos (`AGENDA_IMPORTACOES`). A aba Planilhas da tela Integrações avisa
  "A cópia para o Lake ainda não saiu", e o admin vê o motivo. O worker cair no meio também não perde a cópia.
- **A mesma planilha não vira outra versão:** a chave sai do conteúdo (a data do Excel e o md5), e a gravação é
  condicional (`IfNoneMatch`). Reenviar o mesmo arquivo, ou o mesmo que veio do Drive no envio inicial, encontra a
  versão no bucket e dá a cópia por feita.
- **A ordem:** as cópias de um mesmo nome saem na ordem da carga. Enquanto uma falha, as mais novas do mesmo nome
  esperam, e o bucket recebe as versões na ordem em que a plataforma as carregou. A role só grava (`s3:PutObject` em
  `planilhas/*`): a plataforma não lê nem lista o bucket.
- **Liga e desliga** pelo `S3_PLANILHAS_BUCKET` do `.env.ec2` (vazio desliga), seguido de `terra up -d worker`. A VPS
  não copia: ela não tem a role, e a planilha enviada por ela não chega ao Lake.
- **Ligada em 16/12/2026**, com o OK do usuário. O worker tira as credenciais da role dentro do container (o
  `GetCallerIdentity` da AWS respondeu com a `FuncaoAplicacoes`). A primeira cópia de verdade, a da 213, saiu antes
  das pastas por versão, solta em `planilhas/`.

**A passagem do envio inicial para a plataforma.** O envio inicial (12/12/2026, da máquina Windows) levou as planilhas
da pasta. Uma versão enviada pela plataforma depois disso pode existir só no computador do consultor, porque a
plataforma não guarda o arquivo carregado. Antes de ligar, veja os envios aceitos depois do envio inicial:

```bash
terra run --rm --no-deps -T --entrypoint psql backup -X -c "SET ROLE app_owner" -c \
  "SELECT DISTINCT ON (arquivo) arquivo, enviado_em, enviado_por FROM ingest.importacao WHERE status IN ('carregada', 'carregada_com_avisos', 'inalterada') AND enviado_em >= '2026-12-12' ORDER BY arquivo, enviado_em DESC"
```

Depois de ligar, peça a quem enviou cada um desses arquivos que o envie de novo pela tela do EC2. Sai `inalterada`
quando o arquivo é o mesmo que a plataforma carregou, e a cópia vai para o S3.

Para acompanhar as cópias:

```bash
terra logs --since 24h worker | grep -i "cópia"
terra run --rm --no-deps -T --entrypoint psql backup -X -c "SET ROLE app_owner" -c \
  "SELECT copia_s3, count(*), max(copia_s3_tentativas) AS tentativas, max(copia_s3_em) AS ultima FROM ingest.importacao GROUP BY 1"
```

Para ver as versões de uma fazenda no bucket, da máquina Windows (o código da fazenda no prefixo):

```powershell
& "$env:LOCALAPPDATA\Programs\Amazon\AWSCLIV2\aws.exe" s3api list-objects-v2 --bucket terra-dados-planilhas-147248321191 --prefix "planilhas/213/" --query "Contents[].[Key,LastModified,Size]" --output table --profile terra --region us-east-2
```

Se a cópia for desligada com cópias pendentes, elas ficam no banco, com o arquivo, até a cópia ser ligada de novo.

## 8. Segurança (lista de conferência)

- `.env.ec2` e `.env.segredos` com `chmod 600`, fora do git (o `.gitignore` já ignora `.env.*`);
- as senhas só no Secrets Manager e no `.env.segredos`; a senha do mestre do RDS nunca sai do Secrets Manager para
  arquivo;
- o EC2 sem SSH e sem porta de entrada além da 80 e da 443; o RDS só aceita os dois EC2 da pilha;
- TLS com o certificado conferido em toda conexão com o RDS;
- a API como `app_user` e o worker como `app_etl`, como na VPS. O `terra_migracao` não lê nada sem o `SET ROLE`, e o leitor
  do Lake só lê;
- o mestre do RDS não fica membro do `app_owner` depois do roteiro;
- os backups copiados para fora do EC2, com acesso restrito (seção 7.2).

## 9. Problemas comuns

| Sintoma | Causa provável | O que fazer |
|---|---|---|
| o roteiro diz que o túnel está aberto, mas o RDS não responde | a sessão do túnel travou: a porta abre e nada passa (visto em 16/12/2026, com o RDS e os EC2 normais) | `Ctrl+C` na janela do túnel e o comando da seção 2 de novo |
| `terra config` reclama de `POSTGRES_PASSWORD` | o `.env.segredos` não existe | `bash docker/ec2/montar_segredos.sh`; sem a permissão da seção 1.1, ele devolve `AccessDenied` |
| a migração falha com "certificate verify failed" | falta o pacote de certificados do RDS | o `curl` da seção 4 |
| a migração falha com "permission denied to set role" | o `terra_migracao` não é membro do `app_owner` | rode o `criar` de novo (seção 3) |
| o `restaurar` da máquina Windows diz que o banco já tem dados | é o comportamento padrão | `--substituir`, com o EC2 parado |
| a restauração fica em "carregando" com o progresso parado perto de 0% | outra sessão segura o banco: o EC2 de pé, outra restauração, ou uma restauração interrompida cuja conexão ficou aberta no RDS (16/12/2026: a da máquina Windows, já parada, seguia aberta pelo túnel) | `terra stop`; depois, as consultas abaixo |
| a sessão do Session Manager caiu no meio de um comando | ela cai depois de uns 20 minutos parada | o tmux (seção 4) |
| o painel não abre em HTTPS | o DNS ainda não aponta para o EC2, ou a 80/443 está fechada | `dig`; `terra logs web`; o *security group* (seção 1.1) |
| o Metryx não mudou depois do "Atualizar agora" | o Lake só muda na carga diária do pipeline | normal; a carga do dia aparece depois das 06h30 de Cuiabá |
| a aba Planilhas avisa "A cópia para o Lake ainda não saiu" | o S3 não respondeu, ou a role perdeu o `s3:PutObject` em `planilhas/*` | o motivo aparece para o admin na própria aba e em `terra logs worker`; a fila tenta de novo a cada 5 minutos (seção 7.3) |
| a planilha enviada pela tela não chegou ao schema `planilhas` do Lake | a cópia está pendente, ela foi enviada pela VPS, ou a DAG ainda não rodou | a seção 7.3; a DAG roda às 05h30 |

A sessão que segura o banco aparece no `pg_stat_activity`, com a coluna `bloqueado_por` da que espera apontando para
ela. Ela é do mesmo login da restauração, e o próprio `terra_migracao` pode encerrá-la. O RDS desfaz a transação dela, e
a restauração que esperava segue sozinha:

```bash
terra run --rm --no-deps -T --entrypoint psql backup -X -c "SELECT pid, client_addr, backend_start, state, pg_blocking_pids(pid) AS bloqueado_por, left(query, 50) AS comando FROM pg_stat_activity WHERE usename = 'terra_migracao' AND pid <> pg_backend_pid()"
terra run --rm --no-deps -T --entrypoint psql backup -X -c "SELECT pg_terminate_backend(PID_DA_SESSAO_QUE_SOBROU)"
```
