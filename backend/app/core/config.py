"""Configuração da aplicação (pydantic-settings), lida do `.env` na raiz do repositório."""

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

RAIZ_REPO = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=RAIZ_REPO / ".env", env_file_encoding="utf-8", extra="ignore")

    ambiente: str = "dev"

    postgres_host: str = "127.0.0.1"  # "localhost" tenta ::1 antes e trava no Docker Desktop (Windows)
    postgres_port: int = 55432
    postgres_db: str = "terra"
    postgres_user: str = "postgres"
    postgres_password: str = ""
    app_user_password: str = ""
    app_etl_password: str = ""

    # Fontes: as planilhas chegam só pela tela de importação e o Metryx pela API (pedido do usuário, 10/11/2026: o
    # Google Drive deixou de ser fonte)
    metryx_base_url: str = "https://web-srv.metryx.app:8444/mtxserver"
    metryx_chave_cifra: str | None = None     # chave Fernet que cifra os tokens Metryx no banco (nunca no git)
    # o token da conta mestre (o que lista os clientes, GET /api-metryx/customers); com ele, toda carga do Metryx
    # cadastra a conta sozinha, sem o `metryx-conta` (19/11/2026). No banco ele fica cifrado, como os outros
    metryx_token_mestre: str = ""
    datalake_plan_url: str | None = None      # conninfo do datalake do BI de planilhas (só leitura; carga do histórico)
    # conninfo do Lake (o Postgres `dw` dos pipelines dlt), só leitura: o Metryx pelo Lake, `python -m app.etl
    # metryx-lake` (teste-lake). Em produção o RDS só abre pelo túnel do Session Manager e pede SSL (sslmode=require)
    lake_url: str | None = None
    # A cópia das planilhas carregadas para o S3 que o pipeline das planilhas lê (contrato
    # `airflow/docs/contrato-planilhas-s3.md` do projeto dos pipelines). Sem o bucket, a cópia fica desligada, como em
    # desenvolvimento e nos testes. Só o worker envia, com a role do EC2 (sem chave fixa no .env).
    s3_planilhas_bucket: str = ""
    s3_planilhas_prefixo: str = "planilhas"
    s3_planilhas_regiao: str = "us-east-2"

    # Cargas agendadas (Celery + Redis). Agenda no formato do cron, "minuto hora dia mês dia-da-semana", no fuso
    # America/Cuiaba; vazia desliga a carga.
    redis_url: str = "redis://127.0.0.1:56379/0"     # o Redis do docker-compose de desenvolvimento (terra_redis)
    agenda_importacoes: str = "*/5 * * * *"       # a rede de segurança da fila da tela (a API já avisa a cada envio)
    agenda_metryx: str = ""                       # desligada: chamar a API real do Metryx depende de autorização
    agenda_estoque: str = "30 0 1 * *"            # dia 1, 00:30: estende o estoque de todas as fazendas ao mês novo

    # API
    jwt_segredo: str = ""                     # chave que assina os tokens de login (nunca no git; gere uma aleatória)
    jwt_minutos: int = 480                    # validade do login: um dia de trabalho
    cors_origens: str = "http://localhost:5173"   # endereços do front que podem chamar a API (separados por vírgula)

    # Sobrescrevem as URLs montadas abaixo, se definidas.
    database_url_migracao: str | None = Field(default=None)
    database_url_api: str | None = Field(default=None)
    database_url_etl: str | None = Field(default=None)

    @property
    def metryx_ligado(self) -> bool:
        """A agenda do Metryx preenchida é a autorização para chamar a API real (CLAUDE.md, Segurança): o "Atualizar
        agora" segue a mesma regra da agenda."""
        return bool(self.agenda_metryx.strip())

    def _url(self, usuario: str, senha: str, banco: str | None = None) -> str:
        host = f"{self.postgres_host}:{self.postgres_port}"
        return f"postgresql+psycopg://{usuario}:{senha}@{host}/{banco or self.postgres_db}"

    def url_migracao(self, banco: str | None = None) -> str:
        """Superusuário: só para migrações (que fazem SET ROLE app_owner) e para os testes criarem bancos."""
        if self.database_url_migracao and banco is None:
            return self.database_url_migracao
        return self._url(self.postgres_user, self.postgres_password, banco)

    def url_api(self, banco: str | None = None) -> str:
        if self.database_url_api and banco is None:
            return self.database_url_api
        return self._url("app_user", self.app_user_password, banco)

    def url_etl(self, banco: str | None = None) -> str:
        if self.database_url_etl and banco is None:
            return self.database_url_etl
        return self._url("app_etl", self.app_etl_password, banco)


@lru_cache
def get_settings() -> Settings:
    return Settings()
