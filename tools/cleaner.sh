#!/bin/sh
# Manutenção do disco:
#  1. "faststart": regrava (sem recodificar) os trechos já fechados para colocar o índice no
#     início do arquivo. Sem isso o navegador não consegue pular para um horário (timeline).
#  2. retenção por horas e teto de espaço.
# Não faz nada se o HDD não estiver disponível ou se a gravação estiver pausada.
. /app/common.sh

RETENTION_HOURS="${RETENTION_HOURS:-72}"
MAX_GB="${MAX_GB:-60}"
CLEAN_INTERVAL="${CLEAN_INTERVAL:-300}"
PAUSE_FLAG=/control/paused
REMUX_LIST="$REC_DIR/.remuxed"
REMUX_FAILED="$REC_DIR/.remux-failed"

trap 'exit 0' TERM INT
log cleaner "iniciado (retenção ${RETENTION_HOURS}h, teto ${MAX_GB} GB)"

# Sinal de vida para o healthcheck: se o laço travar (disco morto, ffmpeg preso), o arquivo envelhece.
ALIVE=/tmp/alive
beat() { : > "$ALIVE" 2>/dev/null || true; }
beat

remux_closed_files() {
  newest=$(ls -1 "$REC_DIR"/*.mp4 2>/dev/null | tail -n1)   # o mais novo pode estar sendo gravado
  for f in $(ls -1 "$REC_DIR"/*.mp4 2>/dev/null); do
    [ -f "$PAUSE_FLAG" ] && return
    beat
    [ "$f" = "$newest" ] && continue
    b=$(basename "$f")
    grep -qxF "$b" "$REMUX_LIST" 2>/dev/null && continue
    grep -qxF "$b" "$REMUX_FAILED" 2>/dev/null && continue
    tmp="$REC_DIR/$b.tmp"
    if timeout 300 ffmpeg -nostdin -loglevel error -y -i "$f" -c copy -movflags +faststart -f mp4 "$tmp" \
       && [ -s "$tmp" ]; then
      touch -r "$f" "$tmp"          # preserva a hora final do trecho (a timeline usa o mtime)
      mv -f "$tmp" "$f" && echo "$b" >> "$REMUX_LIST"
      log cleaner "faststart ok: $b"
    else
      rm -f "$tmp"
      echo "$b" >> "$REMUX_FAILED"
      log cleaner "faststart FALHOU (mantido como está): $b"
    fi
  done
  # poda as listas: só nomes que ainda existem
  for l in "$REMUX_LIST" "$REMUX_FAILED"; do
    [ -f "$l" ] && { ls -1 "$REC_DIR" | grep -xF -f "$l" > "$l.new"; mv -f "$l.new" "$l"; }
  done
}

while true; do
  beat
  if [ -f "$PAUSE_FLAG" ]; then
    :   # pausado: não toca no disco
  elif disk_ok; then
    remux_closed_files
    find "$REC_DIR" -maxdepth 1 -name '*.mp4' -mmin +$((RETENTION_HOURS * 60)) -delete

    # Teto de espaço: apaga os mais antigos, preservando sempre os 2 mais novos.
    max_kb=$((MAX_GB * 1024 * 1024))
    while :; do
      used_kb=$(du -sk "$REC_DIR" | cut -f1)
      [ "$used_kb" -gt "$max_kb" ] || break
      count=$(ls -1 "$REC_DIR"/*.mp4 2>/dev/null | wc -l)
      [ "$count" -gt 2 ] || break
      oldest=$(ls -1 "$REC_DIR"/*.mp4 | head -n1)
      log cleaner "teto excedido (${used_kb} KB): removendo $oldest"
      rm -f "$oldest"
    done
  else
    log cleaner "HDD indisponível: limpeza pulada"
  fi
  sleep "$CLEAN_INTERVAL" &
  wait $!
done
