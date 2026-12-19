#!/usr/bin/env bash
# Atalho de terminal (rodar NO Pi) com o mesmo efeito dos botões da página: ./hd.sh off | on
set -euo pipefail
cd "$(dirname "$0")"
bid=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || true)   # linha 2 do pedido: descarta pedido de antes de reinício
case "${1:-}" in
  off) echo 1 > control/paused; printf 'off\n%s\n' "$bid" > control/request ;;
  on)  printf 'on\n%s\n' "$bid" > control/request ;;
  *)   echo "uso: $0 off|on" >&2; exit 1 ;;
esac
echo "pedido enviado; acompanhe em /run/camera-nvr/state.json"
