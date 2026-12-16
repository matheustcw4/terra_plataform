"""Prepara no RDS do Lake o banco da plataforma e restaura nele um dump do banco de produção.

Roda na máquina Windows, com o Python da cópia e o túnel do Session Manager aberto na porta 5442 (guia:
docs/04_DEPLOY_EC2.md). A partir da raiz do repositório:

    & .\\backend\\.venv\\Scripts\\python.exe -I .\\docker\\ec2\\preparar_banco_no_rds.py conferir
    & .\\backend\\.venv\\Scripts\\python.exe -I .\\docker\\ec2\\preparar_banco_no_rds.py criar
    & .\\backend\\.venv\\Scripts\\python.exe -I .\\docker\\ec2\\preparar_banco_no_rds.py restaurar --dump <arquivo>

- `conferir` não muda nada. Diz se o mestre do RDS consegue dar o BYPASSRLS (cria um papel de teste numa transação e
  desfaz) e o que já existe.
- `criar` cria ou reaplica:
  - o banco `plataforma`, irmão do `dw` e com dono `app_owner`;
  - os papéis do `docker/postgres/init/01-papeis.sh`, mais o login de migração `terra_migracao`. Ele é membro do
    `app_owner` só para o `SET ROLE`, como o Alembic e o backup usam;
  - no `dw`, o leitor do Lake `plataforma_producao`.

  As senhas e a chave dos logins (JWT) ficam só no segredo `terra-plataforma/producao` do Secrets Manager, de onde o
  EC2 as lê (`docker/ec2/montar_segredos.sh`). Rodar de novo reaplica as mesmas senhas; `--trocar-senhas` sorteia
  outras.
- `restaurar` carrega um dump (`pg_dump --format=custom`) no `plataforma`:
  - roda o `docker/backup/restaurar.sh` num container `postgres:16`, como o `terra_migracao`;
  - é uma transação só: se falhar, o banco fica como estava;
  - no fim, confere a versão das migrações, as contagens e o RLS;
  - com o banco já carregado, só com `--substituir`, que troca tudo o que é do `app_owner` pelo dump. Pare antes os
    serviços do EC2.

A senha do mestre vem do Secrets Manager (perfil `terra` da CLI) e fica só na memória deste processo. Nenhuma senha
aparece na tela, vai para a linha de comando ou chega ao servidor em texto: o Postgres recebe só o hash SCRAM.
"""

import argparse
import json
import os
import secrets
import socket
import string
import struct
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

import psycopg
from psycopg import sql

AWS = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Amazon" / "AWSCLIV2" / "aws.exe"
RESTAURAR_SH = Path(__file__).resolve().parent.parent / "backup" / "restaurar.sh"
PERFIL = ["--profile", "terra", "--region", "us-east-2"]
PILHA = "terra-dados"
PORTA_DO_TUNEL = 5442
SEGREDO = "terra-plataforma/producao"
# o pedido de TLS do protocolo do Postgres (SSLRequest): o servidor responde com um byte, sem login nenhum
PEDIDO_DE_TLS = struct.pack("!ii", 8, 80877103)

BANCO_DA_PLATAFORMA = "plataforma"
BANCO_DO_LAKE = "dw"
LOGIN_DE_MIGRACAO = "terra_migracao"
LEITOR_DO_LAKE = "plataforma_producao"
DONO_DO_LAKE = "dw_pipelines"
SCHEMAS_DO_LAKE = ("metryx", "planilhas")
# o mesmo fuso do Postgres da VPS (o container nasce com TZ=America/Cuiaba); no RDS o padrão é UTC
FUSO = "America/Cuiaba"

# o que o restaurar mostra no fim, para comparar com a mesma consulta no banco da VPS (guia, seção 6)
CONTAGENS = """
SELECT 'alembic' AS item, (SELECT version_num FROM alembic_version) AS valor
UNION ALL SELECT 'clientes', count(*)::text FROM core.cliente
UNION ALL SELECT 'fazendas', count(*)::text FROM core.fazenda
UNION ALL SELECT 'usuarios', count(*)::text FROM core.usuario
UNION ALL SELECT 'acessos', count(*)::text FROM core.usuario_fazenda
UNION ALL SELECT 'movimentos', count(*)::text FROM fato.mov_animal
UNION ALL SELECT 'lancamentos', count(*)::text FROM fato.lancamento_financeiro
UNION ALL SELECT 'orcamento', count(*)::text FROM fato.orcamento_financeiro
UNION ALL SELECT 'estoque_mensal', count(*)::text FROM fato.estoque_mensal
UNION ALL SELECT 'cargas', count(*)::text FROM ingest.job
UNION ALL SELECT 'tabelas_com_rls', count(*)::text FROM pg_class WHERE relrowsecurity AND relforcerowsecurity
"""


@dataclass
class Segredos:
    """O conteúdo do segredo `terra-plataforma/producao` (os nomes são os das variáveis do compose do EC2)."""

    POSTGRES_PASSWORD: str      # o login de migração (terra_migracao)
    APP_USER_PASSWORD: str
    APP_ETL_PASSWORD: str
    LAKE_SENHA: str             # o leitor do Lake (plataforma_producao)
    JWT_SEGREDO: str


# ---------------------------------------------------------------- AWS


def aws(*argumentos: str) -> subprocess.CompletedProcess:
    return subprocess.run([str(AWS), *argumentos, *PERFIL, "--output", "text"], capture_output=True, text=True)


def aws_ou_sai(*argumentos: str) -> str:
    resultado = aws(*argumentos)
    if resultado.returncode != 0:
        raise SystemExit(f"aws {argumentos[0]} {argumentos[1]} falhou: {resultado.stderr.strip()}")
    return resultado.stdout.strip()


def credencial_do_mestre() -> dict:
    arn = aws_ou_sai("cloudformation", "describe-stacks", "--stack-name", PILHA, "--query",
                     "Stacks[0].Outputs[?OutputKey=='RdsSegredoMestre'].OutputValue")
    if not arn or arn == "None":
        raise SystemExit(f"a pilha {PILHA} não tem a saída RdsSegredoMestre")
    return json.loads(aws_ou_sai("secretsmanager", "get-secret-value", "--secret-id", arn, "--query", "SecretString"))


def endereco_do_rds() -> str:
    return aws_ou_sai("cloudformation", "describe-stacks", "--stack-name", PILHA, "--query",
                      "Stacks[0].Outputs[?OutputKey=='RdsEndereco'].OutputValue")


def ler_segredos() -> Segredos | None:
    resultado = aws("secretsmanager", "get-secret-value", "--secret-id", SEGREDO, "--query", "SecretString")
    if resultado.returncode != 0:
        if "ResourceNotFoundException" in resultado.stderr:
            return None
        raise SystemExit(f"não consegui ler o segredo {SEGREDO}: {resultado.stderr.strip()}")
    return Segredos(**json.loads(resultado.stdout))


def gravar_segredos(segredos: Segredos, ja_existe: bool) -> None:
    """O conteúdo vai por um arquivo temporário (só do usuário, apagado logo depois), não pela linha de comando."""
    descritor, caminho = tempfile.mkstemp(suffix=".json")
    try:
        with os.fdopen(descritor, "w", encoding="utf-8") as arquivo:
            json.dump(asdict(segredos), arquivo)
        valor = f"file://{caminho}"
        if ja_existe:
            aws_ou_sai("secretsmanager", "put-secret-value", "--secret-id", SEGREDO, "--secret-string", valor)
        else:
            aws_ou_sai("secretsmanager", "create-secret", "--name", SEGREDO, "--secret-string", valor,
                       "--description", "Plataforma Terra no EC2: senhas do banco plataforma, do leitor do Lake e JWT")
    finally:
        os.remove(caminho)
    print(f"segredo {SEGREDO}: gravado")


# ---------------------------------------------------------------- senhas


def sortear(tamanho: int = 32) -> str:
    # só letras e números: as senhas vão dentro de URLs e de arquivos .env, sem escape
    alfabeto = string.ascii_letters + string.digits
    caracteres = []
    for _ in range(tamanho):
        caracteres.append(secrets.choice(alfabeto))
    return "".join(caracteres)


def segredos_novos() -> Segredos:
    return Segredos(POSTGRES_PASSWORD=sortear(), APP_USER_PASSWORD=sortear(), APP_ETL_PASSWORD=sortear(),
                    LAKE_SENHA=sortear(), JWT_SEGREDO=sortear(48))


def segredos_da_execucao(guardados: Segredos | None, trocar: bool) -> Segredos:
    if guardados is None or trocar:
        return segredos_novos()
    return guardados


# ---------------------------------------------------------------- banco


def tunel_aberto() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", PORTA_DO_TUNEL), timeout=3):
            return True
    except OSError:
        return False


def rds_responde_pelo_tunel() -> bool:
    """Pelo túnel, o RDS responde ao pedido de TLS em menos de um segundo. Sem resposta, a sessão do Session Manager
    travou: a porta continua aberta, mas nada passa (visto em 16/12/2026), e só fechar e abrir o túnel resolve."""
    try:
        with socket.create_connection(("127.0.0.1", PORTA_DO_TUNEL), timeout=3) as conexao:
            conexao.settimeout(10)
            conexao.sendall(PEDIDO_DE_TLS)
            return len(conexao.recv(1)) == 1
    except OSError:
        return False


def conectar(usuario: str, senha: str, banco: str) -> psycopg.Connection:
    return psycopg.connect(host="127.0.0.1", port=PORTA_DO_TUNEL, dbname=banco, user=usuario, password=senha,
                           sslmode="require", connect_timeout=15, autocommit=True)


def hash_da_senha(conexao: psycopg.Connection, usuario: str, senha: str) -> str:
    """O hash SCRAM, feito aqui pela libpq: a senha em texto não passa pelo servidor (nem pelos logs dele)."""
    return conexao.pgconn.encrypt_password(senha.encode(), usuario.encode(), b"scram-sha-256").decode()


def papel_existe(conexao: psycopg.Connection, nome: str) -> bool:
    return conexao.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (nome,)).fetchone() is not None


def banco_existe(conexao: psycopg.Connection, nome: str) -> bool:
    return conexao.execute("SELECT 1 FROM pg_database WHERE datname = %s", (nome,)).fetchone() is not None


def mestre_da_bypassrls(conexao: psycopg.Connection) -> bool:
    """Cria um papel com BYPASSRLS numa transação e desfaz: é o único jeito certo de saber, no RDS, se o mestre pode."""
    try:
        with conexao.transaction(force_rollback=True):
            conexao.execute("CREATE ROLE terra_teste_bypassrls NOLOGIN BYPASSRLS")
    except psycopg.errors.InsufficientPrivilege:
        return False
    return True


def criar_ou_ajustar_papel(conexao: psycopg.Connection, nome: str, atributos: str, senha: str | None) -> None:
    papel = sql.Identifier(nome)
    if not papel_existe(conexao, nome):
        conexao.execute(sql.SQL("CREATE ROLE {}").format(papel))
    comando = sql.SQL("ALTER ROLE {} WITH " + atributos).format(papel)
    if senha is not None:
        comando = sql.SQL("{} PASSWORD {}").format(comando, sql.Literal(hash_da_senha(conexao, nome, senha)))
    conexao.execute(comando)
    print(f"papel {nome}: ok")


def criar_papeis(conexao: psycopg.Connection, segredos: Segredos) -> None:
    # sem NOSUPERUSER: no Postgres 16 só um superusuário pode citar esse atributo num ALTER ROLE, e o papel criado
    # pelo mestre nunca é superusuário
    comum = "NOCREATEDB NOCREATEROLE"
    criar_ou_ajustar_papel(conexao, "app_owner", f"NOLOGIN {comum} BYPASSRLS", None)
    criar_ou_ajustar_papel(conexao, "app_user", f"LOGIN {comum} NOBYPASSRLS", segredos.APP_USER_PASSWORD)
    criar_ou_ajustar_papel(conexao, "app_etl", f"LOGIN {comum} NOBYPASSRLS", segredos.APP_ETL_PASSWORD)
    criar_ou_ajustar_papel(conexao, LOGIN_DE_MIGRACAO, f"LOGIN {comum} NOBYPASSRLS", segredos.POSTGRES_PASSWORD)
    # sem herdar nada: o login só vira dono com SET ROLE app_owner (Alembic, app.comandos, backup, pg_restore)
    conexao.execute(sql.SQL("GRANT app_owner TO {} WITH INHERIT FALSE, SET TRUE").format(
        sql.Identifier(LOGIN_DE_MIGRACAO)))


@contextmanager
def membro_do_dono(conexao: psycopg.Connection) -> Iterator[None]:
    """O mestre fica membro do app_owner só pelo tempo do bloco. O Postgres 16 pede isso para criar um banco com esse
    dono; mexer no banco depois (fuso, acesso, apagar) é só do dono, com SET ROLE app_owner."""
    conexao.execute("GRANT app_owner TO CURRENT_USER WITH INHERIT FALSE, SET TRUE")
    try:
        yield
    finally:
        conexao.execute("RESET ROLE")
        conexao.execute("REVOKE app_owner FROM CURRENT_USER")


def criar_banco(conexao: psycopg.Connection) -> None:
    banco = sql.Identifier(BANCO_DA_PLATAFORMA)
    with membro_do_dono(conexao):
        if not banco_existe(conexao, BANCO_DA_PLATAFORMA):
            # o CREATE DATABASE sai do mestre (o app_owner não tem CREATEDB)
            conexao.execute(sql.SQL("CREATE DATABASE {} OWNER app_owner ENCODING 'UTF8' TEMPLATE template0").format(
                banco))
        conexao.execute("SET ROLE app_owner")
        conexao.execute(sql.SQL("ALTER DATABASE {} SET timezone TO {}").format(banco, sql.Literal(FUSO)))
        conexao.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(banco))
        conexao.execute(sql.SQL("GRANT CONNECT, TEMPORARY ON DATABASE {} TO app_user, app_etl, {}").format(
            banco, sql.Identifier(LOGIN_DE_MIGRACAO)))
    print(f"banco {BANCO_DA_PLATAFORMA}: ok (dono app_owner, fuso {FUSO}, sem acesso do PUBLIC)")


def dar_leitura_do_lake(conexao: psycopg.Connection, senha: str) -> None:
    """No `dw`, como o leitor de teste (dados_exemplo/lake/conectar_lake.py), mas com usuário e senha próprios."""
    criar_ou_ajustar_papel(conexao, LEITOR_DO_LAKE, "LOGIN NOCREATEDB NOCREATEROLE NOINHERIT", senha)
    leitor = sql.Identifier(LEITOR_DO_LAKE)
    conexao.execute(sql.SQL("ALTER ROLE {} SET default_transaction_read_only = on").format(leitor))
    conexao.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(sql.Identifier(BANCO_DO_LAKE), leitor))
    for nome in SCHEMAS_DO_LAKE:
        if conexao.execute("SELECT to_regnamespace(%s)", (nome,)).fetchone()[0] is None:
            print(f"o schema {nome} ainda não existe no Lake: fica sem permissão por enquanto")
            continue
        schema = sql.Identifier(nome)
        conexao.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(schema, leitor))
        conexao.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}").format(schema, leitor))
        padrao = sql.SQL("ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA {} GRANT SELECT ON TABLES TO {}")
        conexao.execute(padrao.format(sql.Identifier(DONO_DO_LAKE), schema, leitor))
        print(f"leitura do Lake no schema {nome}: ok")


def banco_vazio(conexao: psycopg.Connection) -> bool:
    """Vazio = nenhum schema além dos do sistema e do public."""
    schemas = conexao.execute("SELECT count(*) FROM pg_namespace WHERE nspname NOT LIKE 'pg\\_%' "
                              "AND nspname NOT IN ('public', 'information_schema')").fetchone()[0]
    return schemas == 0


# ---------------------------------------------------------------- comandos


def exigir_tunel() -> None:
    if not tunel_aberto():
        raise SystemExit(f"o túnel não está aberto em 127.0.0.1:{PORTA_DO_TUNEL} (guia, seção 2)")
    if not rds_responde_pelo_tunel():
        raise SystemExit("o túnel está aberto, mas o RDS não responde por ele: a sessão travou. Feche o túnel "
                         "(Ctrl+C na janela dele), abra de novo e rode o roteiro outra vez")


def existe_ou_nao(existe: bool) -> str:
    if existe:
        return "existe"
    return "não existe"


def conferir() -> int:
    exigir_tunel()
    mestre = credencial_do_mestre()
    with conectar(mestre["username"], mestre["password"], "postgres") as conexao:
        # o rds.force_ssl não aparece pelo SQL (fica no grupo de parâmetros); o que se confere aqui é a própria conexão
        versao, com_tls = conexao.execute(
            "SELECT current_setting('server_version'), ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()").fetchone()
        print(f"servidor: PostgreSQL {versao}; esta conexão usa TLS: {'sim' if com_tls else 'NÃO'}")
        pode = mestre_da_bypassrls(conexao)
        print(f"o mestre consegue dar o BYPASSRLS: {'sim' if pode else 'NÃO (guia, seção 3.1)'}")
        print(f"banco {BANCO_DA_PLATAFORMA}: {existe_ou_nao(banco_existe(conexao, BANCO_DA_PLATAFORMA))}")
        for nome in ("app_owner", "app_user", "app_etl", LOGIN_DE_MIGRACAO, LEITOR_DO_LAKE):
            print(f"papel {nome}: {existe_ou_nao(papel_existe(conexao, nome))}")
    print(f"segredo {SEGREDO}: {existe_ou_nao(ler_segredos() is not None)}")
    return 0 if pode else 1


def criar(trocar_senhas: bool) -> int:
    exigir_tunel()
    mestre = credencial_do_mestre()
    guardados = ler_segredos()
    segredos = segredos_da_execucao(guardados, trocar_senhas)
    with conectar(mestre["username"], mestre["password"], "postgres") as conexao:
        if not mestre_da_bypassrls(conexao):
            print("o mestre do RDS não consegue dar o BYPASSRLS ao app_owner: nada foi criado (guia, seção 3.1)")
            return 1
        criar_papeis(conexao, segredos)
        criar_banco(conexao)
    with conectar(mestre["username"], mestre["password"], BANCO_DO_LAKE) as conexao:
        dar_leitura_do_lake(conexao, segredos.LAKE_SENHA)
    if segredos is not guardados:
        gravar_segredos(segredos, ja_existe=guardados is not None)
    print(f"pronto. Endereço do RDS (RDS_ENDERECO do .env.ec2): {endereco_do_rds()}")
    return 0


def rodar_restauracao(dump: Path, senha: str) -> None:
    """O `restaurar.sh` num `postgres:16`, com o dump montado só para leitura. O container chega ao túnel da máquina
    pelo host.docker.internal."""
    comando = ["docker", "run", "--rm", "-e", "PGPASSWORD", "-e", "PGSSLMODE=require",
               "-e", "PGHOST=host.docker.internal", "-e", f"PGPORT={PORTA_DO_TUNEL}",
               "-e", f"PGDATABASE={BANCO_DA_PLATAFORMA}", "-e", f"PGUSER={LOGIN_DE_MIGRACAO}",
               "-v", f"{dump.parent}:/dump:ro", "-v", f"{RESTAURAR_SH}:/restaurar.sh:ro",
               "postgres:16", "bash", "/restaurar.sh", f"/dump/{dump.name}"]
    ambiente = dict(os.environ)
    ambiente["PGPASSWORD"] = senha
    print(f"restaurando {dump.name} (alguns minutos pelo túnel)...")
    resultado = subprocess.run(comando, env=ambiente)
    if resultado.returncode != 0:
        raise SystemExit("a restauração falhou: a transação foi desfeita e o banco ficou como estava")


def conferir_restauracao(segredos: Segredos) -> None:
    with conectar(LOGIN_DE_MIGRACAO, segredos.POSTGRES_PASSWORD, BANCO_DA_PLATAFORMA) as conexao:
        conexao.execute("SET ROLE app_owner")
        for item, valor in conexao.execute(CONTAGENS).fetchall():
            print(f"  {item:<16} {valor}")
    with conectar("app_user", segredos.APP_USER_PASSWORD, BANCO_DA_PLATAFORMA) as conexao:
        vistas = conexao.execute("SELECT count(*) FROM core.fazenda").fetchone()[0]
    if vistas != 0:
        raise SystemExit(f"o app_user sem login viu {vistas} fazenda(s): o RLS não está valendo")
    print("  RLS: o app_user sem login não vê nenhuma fazenda (certo)")


def restaurar(dump: Path, substituir: bool) -> int:
    if not dump.is_file():
        raise SystemExit(f"o dump {dump} não existe")
    exigir_tunel()
    segredos = ler_segredos()
    if segredos is None:
        raise SystemExit(f"o segredo {SEGREDO} não existe: rode o `criar` antes")
    with conectar(LOGIN_DE_MIGRACAO, segredos.POSTGRES_PASSWORD, BANCO_DA_PLATAFORMA) as conexao:
        vazio = banco_vazio(conexao)
    if not vazio and not substituir:
        print(f"o banco {BANCO_DA_PLATAFORMA} já tem dados: rode com --substituir para trocá-los pelos do dump")
        return 1
    rodar_restauracao(dump, segredos.POSTGRES_PASSWORD)
    conferir_restauracao(segredos)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="O banco da plataforma no RDS do Lake (docs/04_DEPLOY_EC2.md)")
    comandos = parser.add_subparsers(dest="comando", required=True)
    comandos.add_parser("conferir", help="não muda nada: o BYPASSRLS do mestre e o que já existe")
    criacao = comandos.add_parser("criar", help="cria ou reaplica o banco, os papéis e o segredo")
    criacao.add_argument("--trocar-senhas", action="store_true", help="sorteia senhas novas (reinicie o EC2 depois)")
    restauracao = comandos.add_parser("restaurar", help="carrega um dump no banco plataforma")
    restauracao.add_argument("--dump", type=Path, required=True)
    restauracao.add_argument("--substituir", action="store_true", help="troca os dados que o banco já tem")
    argumentos = parser.parse_args(argv)
    if argumentos.comando == "conferir":
        return conferir()
    if argumentos.comando == "criar":
        return criar(argumentos.trocar_senhas)
    return restaurar(argumentos.dump, argumentos.substituir)


if __name__ == "__main__":
    sys.exit(main())
