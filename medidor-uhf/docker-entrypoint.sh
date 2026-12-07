#!/bin/sh
# Monta os argumentos do medidor a partir das variáveis de ambiente.
set -e

ARGS="--port 8080 --host 0.0.0.0 --rate ${TAXA:-3.2e6} --gain ${GANHO:-20} --cal ${CAL:--40} --ppm ${PPM:-0}"

if [ -n "$FREQ" ]; then
  ARGS="$ARGS --freq $FREQ"
else
  ARGS="$ARGS --canal ${CANAL:-30}"
fi

if [ -n "$LOG" ]; then
  mkdir -p "$(dirname "$LOG")"
  ARGS="$ARGS --log $LOG"
fi

case "$SIMULACAO" in
  1|true|sim|SIM|yes) ARGS="$ARGS --sim --sim-cn ${SIM_CN:-26}" ;;
esac

echo "Iniciando: python uhf_monitor.py $ARGS $*"
exec python /app/uhf_monitor.py $ARGS "$@"
