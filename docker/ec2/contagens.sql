-- As contagens que conferem uma restauração: as mesmas no banco de origem e no RDS.
-- Usadas pelo `preparar_banco_no_rds.py restaurar` e, no EC2, pelo psql do container de backup (guia, seção 5).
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
UNION ALL SELECT 'tabelas_com_rls', count(*)::text FROM pg_class WHERE relrowsecurity AND relforcerowsecurity;
