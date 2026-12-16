#!/bin/bash
# Escreve o .env.segredos do compose do EC2 a partir do segredo terra-plataforma/producao do Secrets Manager (que o
# docker/ec2/preparar_banco_no_rds.py grava, na máquina Windows). Roda no EC2 aplicações, como root, com a função do
# servidor: ela precisa do secretsmanager:GetSecretValue nesse segredo (docs/04_DEPLOY_EC2.md, seção 1).
# Rode de novo depois de um `criar --trocar-senhas` e recrie os serviços (terra up -d).
#
#   bash docker/ec2/montar_segredos.sh [destino]       # padrão: o .env.segredos ao lado deste repositório
set -euo pipefail

SEGREDO="terra-plataforma/producao"
REGIAO="us-east-2"
RAIZ="$(cd "$(dirname "$0")/../.." && pwd)"
DESTINO="${1:-${RAIZ}/.env.segredos}"

# o arquivo nasce só do dono (600) e só substitui o antigo quando estiver completo
umask 077
trap 'rm -f "${DESTINO}.novo"' EXIT
aws secretsmanager get-secret-value --region "${REGIAO}" --secret-id "${SEGREDO}" \
    --query SecretString --output text \
  | python3 -c '
import json
import sys

segredos = json.load(sys.stdin)
for nome in sorted(segredos):
    print(f"{nome}={segredos[nome]}")
' > "${DESTINO}.novo"
mv "${DESTINO}.novo" "${DESTINO}"
echo "$(wc -l < "${DESTINO}") variáveis gravadas em ${DESTINO} (os valores não aparecem aqui)"
