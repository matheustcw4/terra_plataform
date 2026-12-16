"""Os comandos de administração com a credencial de migração do RDS, onde não há superusuário: um login comum, membro
do `app_owner` só para o SET ROLE (sem herdar nada), como o roteiro `docker/ec2/preparar_banco_no_rds.py` cria."""

import secrets
from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError

from app import comandos
from app.core.config import get_settings

LOGIN_DE_MIGRACAO = "terra_migracao_teste"


def executar_no_servidor(*comandos_sql: str) -> None:
    servidor = create_engine(get_settings().url_migracao("postgres"), isolation_level="AUTOCOMMIT")
    with servidor.connect() as conexao:
        for comando_sql in comandos_sql:
            conexao.execute(text(comando_sql))
    servidor.dispose()


@pytest.fixture
def url_do_login(banco: str, monkeypatch) -> Iterator[str]:
    senha = secrets.token_hex(16)
    executar_no_servidor(
        f"DROP ROLE IF EXISTS {LOGIN_DE_MIGRACAO}",
        f"CREATE ROLE {LOGIN_DE_MIGRACAO} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD '{senha}'",
        f"GRANT app_owner TO {LOGIN_DE_MIGRACAO} WITH INHERIT FALSE, SET TRUE",
    )
    url = make_url(get_settings().url_migracao(banco)).set(username=LOGIN_DE_MIGRACAO, password=senha)
    texto_da_url = url.render_as_string(hide_password=False)
    monkeypatch.setattr(get_settings(), "database_url_migracao", texto_da_url)
    yield texto_da_url
    executar_no_servidor(f"DROP ROLE IF EXISTS {LOGIN_DE_MIGRACAO}")


def test_o_login_sozinho_nao_le_as_tabelas(url_do_login):
    """Confere que o teste reproduz o RDS: sem o SET ROLE, o login não tem permissão nenhuma."""
    engine = create_engine(url_do_login)
    with engine.connect() as conexao, pytest.raises(ProgrammingError, match="permission denied"):
        conexao.execute(text("SELECT count(*) FROM core.usuario"))
    engine.dispose()


def test_criar_usuario_com_a_credencial_do_rds(url_do_login, engine_super, monkeypatch):
    monkeypatch.setenv("SENHA_NOVA", "senha-de-teste-123")
    comandos.criar_usuario("Admin@Terra.test ", "Admin", admin=True)
    with engine_super.connect() as conexao:
        usuario = conexao.execute(text("SELECT email, eh_admin FROM core.usuario")).one()
    assert tuple(usuario) == ("admin@terra.test", True)
