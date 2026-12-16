#!/bin/bash
# Roda os cenários em sequência; cada um grava em resultados/<nome>. Só mexe nos dois containers do teste.
S="$1"
PY="/c/Workspace/terra_boletim_lake/backend/.venv/Scripts/python"
export PYTHONIOENCODING=utf-8
cpus() { docker update --cpus "$1" terra_carga_api terra_carga_db > /dev/null; echo "cpus=$1 $(date +%T)"; }
sim() { echo "== $1 $(date +%T)"; "$PY" "$S/simulador.py" "$@" > "$S/$1.log" 2>&1; echo "   fim $1: $? $(date +%T)"; }

cpus 2
sim b_pico --usuarios 40 --duracao 120 --rampa 10 --pausa 0 0.2
cpus 1
sim c_metade_realista --usuarios 40 --duracao 180 --rampa 30 --pausa 3 8
sim c_metade_pico --usuarios 40 --duracao 90 --rampa 10 --pausa 0 0.2
cpus 0.4
sim d_base_realista --usuarios 40 --duracao 180 --rampa 30 --pausa 3 8
cpus 2
echo "== e_com_etl $(date +%T)"
"$PY" "$S/simulador.py" e_com_etl --usuarios 40 --duracao 300 --rampa 30 --pausa 3 8 > "$S/e_com_etl.log" 2>&1 &
SIMULADOR=$!
sleep 40
MSYS_NO_PATHCONV=1 docker exec terra_carga_api python /tmp/carga_etl.py > "$S/etl.log" 2>&1
echo "   etl: $? $(date +%T)"
wait $SIMULADOR
echo "   fim e_com_etl: $? $(date +%T)"
