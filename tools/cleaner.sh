#!/bin/sh
# Manutenção do disco:
#  1. "faststart": regrava (sem recodificar) os trechos já fechados para colocar o índice no
#     início do arquivo. Sem isso o navegador não consegue pular para um horário (timeline).
#  2. retenção por horas e teto de espaço.
# Não faz nada se o HDD não estiver disponível ou se a gravação estiver pausada.
. "${NVR_COMMON:-/app/common.sh}"        # NVR_*: sobrescritas de uso interno

RETENTION_HOURS="${RETENTION_HOURS:-72}"
MAX_GB="${MAX_GB:-60}"
CLEAN_INTERVAL="${CLEAN_INTERVAL:-300}"
CTL="${CONTROL_DIR:-/control}"
PAUSE_FLAG="$CTL/paused"
# idle|busy: o hd-ctl.sh (host) espera o cleaner largar o disco antes de desmontar. "busy" é renovado a
# cada segundo enquanto há trabalho; "busy" velho (cleaner morto) é ignorado pelo host.
STATE_FILE="$CTL/cleaner-state"
REMUX_LIST="$REC_DIR/.remuxed"
REMUX_FAILED="$REC_DIR/.remux-failed"

trap 'exit 0' TERM INT
log cleaner "iniciado (retenção ${RETENTION_HOURS}h, teto ${MAX_GB} GB)"

# Sinal de vida para o healthcheck: se o laço travar (disco morto, ffmpeg preso), o arquivo envelhece.
ALIVE="${ALIVE_FILE:-/tmp/alive}"
beat() { : > "$ALIVE" 2>/dev/null || true; }
beat
set_state() { echo "$1" > "$STATE_FILE" 2>/dev/null || true; }
set_state idle

# Regrava $1 em $2 (cópia, sem recodificar) com o ffmpeg em segundo plano, vigiando a pausa.
# Retorna 0 = ok, 1 = falhou/estourou 300 s, 2 = interrompido porque o usuário pediu pausa/desmontar.
run_faststart() {
  ffmpeg -nostdin -loglevel error -y -i "$1" -c copy -movflags +faststart -f mp4 "$2" &
  fpid=$!
  secs=0
  while kill -0 "$fpid" 2>/dev/null; do
    if [ -f "$PAUSE_FLAG" ]; then
      kill -TERM "$fpid" 2>/dev/null
      i=0; while kill -0 "$fpid" 2>/dev/null && [ "$i" -lt 3 ]; do sleep 1; i=$((i + 1)); done
      kill -KILL "$fpid" 2>/dev/null
      wait "$fpid" 2>/dev/null
      return 2
    fi
    if [ "$secs" -ge 300 ]; then
      kill -TERM "$fpid" 2>/dev/null; sleep 1; kill -KILL "$fpid" 2>/dev/null
      wait "$fpid" 2>/dev/null
      return 1
    fi
    set_state busy
    beat
    sleep 1
    secs=$((secs + 1))
  done
  wait "$fpid"
}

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
    set_state busy
    run_faststart "$f" "$tmp"; rc=$?
    if [ "$rc" -eq 0 ] && [ -s "$tmp" ]; then
      touch -r "$f" "$tmp"          # preserva a hora final do trecho (a timeline usa o mtime)
      mv -f "$tmp" "$f" && echo "$b" >> "$REMUX_LIST"
      log cleaner "faststart ok: $b"
    elif [ "$rc" -eq 2 ]; then
      rm -f "$tmp"                  # pausa/desmontar pedido: o original fica intacto e será processado depois
      log cleaner "faststart interrompido pela pausa (será refeito depois): $b"
      return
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

main_loop() { while true; do
  beat
  if [ -f "$PAUSE_FLAG" ]; then
    set_state idle   # pausado: não toca no disco
  elif disk_ok; then
    set_state busy
    remux_closed_files
    find "$REC_DIR" -maxdepth 1 -name '*.mp4' -mmin +$((RETENTION_HOURS * 60)) -delete

    # Teto de espaço: apaga os mais antigos, preservando sempre os 2 mais novos.
    max_kb=$((MAX_GB * 1024 * 1024))
    while :; do
      set_state busy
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
  set_state idle
  sleep "$CLEAN_INTERVAL" &
  wait $!
done; }

[ "${NVR_NO_MAIN:-}" = 1 ] || main_loop      # NVR_NO_MAIN=1: só carrega as funções, sem iniciar o laço
