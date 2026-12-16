#!/bin/bash
# Restaura um dump (pg_dump --format=custom) no banco do PGDATABASE, por cima do que houver, numa transação só: se
# qualquer coisa falhar, o banco fica como estava. Não precisa de superusuário nem de apagar o banco: o login vira o
# dono (PAPEL_DO_DONO, padrão app_owner), apaga o que é dele e carrega o dump.
#
# O `pg_restore --clean` não serve: ele esbarra nas tabelas particionadas (raw.payload).
# A conexão vem das variáveis PG* do ambiente.
# Quem usa:
#   - o `docker/ec2/preparar_banco_no_rds.py restaurar`, da máquina Windows pelo túnel;
#   - o serviço `backup` do docker-compose.ec2.yml, no EC2 (docs/04_DEPLOY_EC2.md, seção 7.1).
#
#   bash restaurar.sh /backups/terra-AAAAMMDD-HHMM.dump
set -euo pipefail

DUMP="$1"
DONO="${PAPEL_DO_DONO:-app_owner}"
SCRIPT="$(mktemp --suffix=.sql)"
trap 'rm -f "${SCRIPT}"' EXIT

# primeiro o dump inteiro vira SQL: um dump cortado ou corrompido falha aqui, antes de tocar no banco
echo "$(date '+%F %T') restaurar: lendo ${DUMP}"
pg_restore --file="${SCRIPT}" "${DUMP}"

# depois, numa transação só: o dono apaga tudo o que é dele (o banco, o fuso e os acessos ao banco ficam) e carrega o
# dump; com ON_ERROR_STOP, qualquer erro desfaz tudo
echo "$(date '+%F %T') restaurar: carregando em ${PGDATABASE} ($(du -h "${SCRIPT}" | cut -f1) de SQL)"
psql --single-transaction --no-psqlrc --quiet --set ON_ERROR_STOP=1 --output=/dev/null \
     --command="SET ROLE ${DONO}" \
     --command="DROP OWNED BY ${DONO} CASCADE" \
     --file="${SCRIPT}"
echo "$(date '+%F %T') restaurar: pronto"
