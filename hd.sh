#!/usr/bin/env bash
# Atalho de terminal (rodar NO Pi) com o mesmo efeito dos botões da página: ./hd.sh off | on
set -euo pipefail
cd "$(dirname "$0")"
case "${1:-}" in
  off) echo 1 > control/paused; echo off > control/request ;;
  on)  echo on > control/request ;;
  *)   echo "uso: $0 off|on" >&2; exit 1 ;;
esac
echo "pedido enviado; acompanhe em /run/camera-nvr/state.json"
