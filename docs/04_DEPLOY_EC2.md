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

Pelo Session Manager (console → EC2 → instância `terra-dados-aplicacoes` → **Conectar** → **Session Manager**), vire
root:

```bash
sudo -i
```

O Docker, com os plugins do compose e do buildx (o Amazon Linux 2023 traz o Docker sem os dois):

```bash
dnf install -y docker git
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

Os comandos abaixo usam o alias `terra`, sempre como root. Construa as imagens (alguns minutos na primeira vez):

```bash
terra build
```

## 5. O ensaio (antes da janela)

O ensaio usa uma cópia de hoje do banco da VPS, sem tirar a VPS do ar. Nas duas máquinas, `terra` é o alias do guia
dela: na VPS, o do `03_DEPLOY_VPS.md`; no EC2, o da seção 4.

1. **Na VPS**, um dump:

   ```bash
   terra exec -T db pg_dump -U postgres --format=custom terra > /srv/terra/backups/ensaio-ec2.dump
   ```

2. **Na máquina Windows**, traga o dump e restaure com o túnel aberto. A restauração roda num container `postgres:16`
   do Docker Desktop, que chega ao túnel pelo `host.docker.internal`. Conferido em 15/12/2026: um container alcança
   uma porta aberta só no `127.0.0.1` da máquina, como a do túnel.

   ```powershell
   New-Item -ItemType Directory -Force C:\Workspace\terra_boletim_lake\backups
   ```

   ```powershell
   scp usuario@ip-da-vps:/srv/terra/backups/ensaio-ec2.dump C:\Workspace\terra_boletim_lake\backups\
   ```

   A pasta `backups/` fica fora do git: o dump tem dados de clientes. Apague-o depois do ensaio.

   ```powershell
   & .\backend\.venv\Scripts\python.exe -I .\docker\ec2\preparar_banco_no_rds.py restaurar --dump C:\Workspace\terra_boletim_lake\backups\ensaio-ec2.dump
   ```

   No fim, ele mostra a versão das migrações, as contagens e a prova de que o RLS vale. As contagens devem ser as da VPS
   (seção 6, passo 2).

3. **No EC2**, suba sem domínio: ponha `DOMINIO=:80` no `.env.ec2`, e o Caddy serve só HTTP, sem certificado.

   ```bash
   terra up -d
   terra ps        # api "healthy" e web de pé
   ```

4. **Na máquina Windows**, abra o painel por um túnel até a porta 80 do EC2 e entre em http://localhost:8089, sem abrir
   porta nenhuma:

   ```powershell
   & "$env:LOCALAPPDATA\Programs\Amazon\AWSCLIV2\aws.exe" ssm start-session --target i-0a9e9953afcebbe89 --document-name AWS-StartPortForwardingSession --parameters "portNumber=80,localPortNumber=8089" --profile terra --region us-east-2
   ```

5. **Confira:**
   - o login, o MENU e as páginas de algumas fazendas de planilha e do Metryx;
   - uma carga do Metryx pelo Lake:

     ```bash
     terra exec worker celery -A app.tasks.fila call cargas.metryx
     terra logs -f worker
     ```

     Os números do Metryx devem bater com os da VPS. Fazem exceção o que mudou no Metryx desde a última carga da VPS e os
     bezerros mamando até a carga do pipeline com a `posicao_na_api` (16/12/2026).
   - o backup, que sai na subida: `ls -lh /srv/terra/backups`.

6. **O teste de carga no EC2**: o mesmo de `docs/lake/teste_de_carga_2026-12-15.md`, de dentro da rede do compose (o
   túnel distorceria os tempos).
   - O `usuarios.py` cria os 40 usuários de teste.
   - O `simulador.py` roda com o `BASE` em `http://api:8000/api/v1`.
   - Os usuários de teste somem na troca, com a restauração `--substituir`.

O ensaio pode se repetir quantas vezes for preciso. Cada `restaurar --substituir` traz uma cópia nova.

## 6. A janela da troca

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

4. **Na máquina Windows**, traga o dump e restaure por cima do ensaio, com o túnel aberto:

   ```powershell
   scp usuario@ip-da-vps:/srv/terra/backups/troca-ec2.dump C:\Workspace\terra_boletim_lake\backups\
   ```

   Antes, pare o EC2 (`terra stop web api worker beat backup`): com conexões abertas, a restauração fica esperando
   por elas.

   ```powershell
   & .\backend\.venv\Scripts\python.exe -I .\docker\ec2\preparar_banco_no_rds.py restaurar --dump C:\Workspace\terra_boletim_lake\backups\troca-ec2.dump --substituir
   ```

   As contagens têm de ser as do passo 2.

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

8. **Na VPS**, desligue tudo sem apagar o volume do banco, e guarde a VPS e o `troca-ec2.dump` por 30 dias:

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
| o `restaurar` diz que o banco já tem dados | é o comportamento padrão | `--substituir`, com o EC2 parado |
| a restauração fica parada em "carregando" | há conexões abertas (o EC2 de pé) segurando as tabelas | `terra stop web api worker beat backup` |
| o painel não abre em HTTPS | o DNS ainda não aponta para o EC2, ou a 80/443 está fechada | `dig`; `terra logs web`; o *security group* (seção 1.1) |
| o Metryx não mudou depois do "Atualizar agora" | o Lake só muda na carga diária do pipeline | normal; a carga do dia aparece depois das 06h30 de Cuiabá |
