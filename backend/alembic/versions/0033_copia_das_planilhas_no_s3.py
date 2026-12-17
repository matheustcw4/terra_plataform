"""copia_das_planilhas_no_s3: a cópia de cada planilha carregada para o S3 que o pipeline das planilhas lê

Contrato com o projeto dos pipelines (`airflow/docs/contrato-planilhas-s3.md`, 30/11/2026; pedido do usuário,
16/12/2026): a planilha carregada pela tela vai para o bucket do pipeline com o mesmo nome e os mesmos bytes. A cópia
é do worker, depois da carga e da conferência de acesso, e não pode se perder: com o S3 fora do ar ou o worker caindo
no meio, o arquivo fica na importação até a cópia sair.

- `copia_s3`: 'pendente' (o arquivo espera o envio) ou 'feita'; vazio quando não há cópia (o envio desligado, ou um
  resultado que não copia: 'ignorada' e 'erro').
- `copia_s3_tentativas` e `copia_s3_erro`: as tentativas que falharam e o motivo da última, que a tela mostra.
- `copia_s3_em` e `copia_s3_versao`: quando a cópia saiu e a versão que o S3 deu ao objeto (o bucket é versionado).
O arquivo (`conteudo`) agora também fica enquanto a cópia está pendente.

Não é tabela nova: o RLS da importação (0021) vale para as colunas novas.

Revision ID: 0033
Revises: 0032
Create Date: 2026-12-16
"""

from alembic import op

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE ingest.importacao
            ADD COLUMN copia_s3 text,
            ADD COLUMN copia_s3_tentativas integer NOT NULL DEFAULT 0,
            ADD COLUMN copia_s3_erro text,
            ADD COLUMN copia_s3_em timestamptz,
            ADD COLUMN copia_s3_versao text,
            ADD CONSTRAINT ck_importacao_copia_s3 CHECK (copia_s3 IN ('pendente', 'feita'));

        ALTER TABLE ingest.importacao DROP CONSTRAINT ck_importacao_conteudo;
        -- o arquivo fica enquanto espera o worker ou a cópia para o S3
        ALTER TABLE ingest.importacao ADD CONSTRAINT ck_importacao_conteudo CHECK (
            conteudo IS NOT NULL OR (status NOT IN ('na_fila', 'processando') AND copia_s3 IS DISTINCT FROM 'pendente'));

        CREATE INDEX ix_importacao_copia_pendente ON ingest.importacao (enviado_em, id) WHERE copia_s3 = 'pendente';
    """)


def downgrade() -> None:
    op.execute("""
        DROP INDEX ingest.ix_importacao_copia_pendente;
        UPDATE ingest.importacao SET conteudo = NULL WHERE status NOT IN ('na_fila', 'processando');
        ALTER TABLE ingest.importacao DROP CONSTRAINT ck_importacao_conteudo;
        ALTER TABLE ingest.importacao ADD CONSTRAINT ck_importacao_conteudo CHECK (
            conteudo IS NOT NULL OR status NOT IN ('na_fila', 'processando'));
        ALTER TABLE ingest.importacao
            DROP CONSTRAINT ck_importacao_copia_s3,
            DROP COLUMN copia_s3_versao,
            DROP COLUMN copia_s3_em,
            DROP COLUMN copia_s3_erro,
            DROP COLUMN copia_s3_tentativas,
            DROP COLUMN copia_s3;
    """)
