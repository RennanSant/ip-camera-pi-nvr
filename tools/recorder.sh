#!/bin/sh
# Supervisor de gravação: roda o ffmpeg só enquanto o armazenamento (HDD, pendrive ou
# pasta) estiver disponível e a gravação não estiver pausada. Sumiu -> mata o ffmpeg; voltou -> reinicia.
. /app/common.sh

SEGMENT_SECONDS="${SEGMENT_SECONDS:-600}"
CHECK_INTERVAL="${CHECK_INTERVAL:-5}"
AUDIO_MODE="${AUDIO_MODE:-aac}"   # aac | none
STALL_SECONDS="${STALL_SECONDS:-120}"   # sem gravar nada por esse tempo = ffmpeg travado; reinicia
WATCHDOG_EVERY="${WATCHDOG_EVERY:-30}"                       # de quanto em quanto tempo confere (segundos)
STATE_FILE=/tmp/state             # lido pelo healthcheck
CTL_DIR=/control
PAUSE_FLAG="$CTL_DIR/paused"      # criado pela página web antes de desmontar o HDD
CTL_STATE="$CTL_DIR/recorder-state"  # lido pelo controller e pelo serviço do host

[ -n "${RTSP_URL:-}" ] || { log recorder "RTSP_URL não definida (.env)"; exit 1; }

FF_PID=""
FF_START=0
LAST_WD=0

set_state() {
  echo "$1" > "$STATE_FILE"
  echo "$1" > "$CTL_STATE" 2>/dev/null || true
}

stop_ff() {
  if [ -n "$FF_PID" ]; then
    kill -TERM "$FF_PID" 2>/dev/null
    # espera até 10s pelo encerramento limpo; depois força
    i=0
    while kill -0 "$FF_PID" 2>/dev/null && [ $i -lt 10 ]; do sleep 1; i=$((i+1)); done
    kill -KILL "$FF_PID" 2>/dev/null
    wait "$FF_PID" 2>/dev/null
    FF_PID=""
  fi
}

start_ff() {
  if [ "$AUDIO_MODE" = "aac" ]; then
    set -- -map 0:a:0? -c:a aac -b:a 24k -ac 1
  else
    set -- -an
  fi
  ffmpeg -nostdin -hide_banner -loglevel error \
    -rtsp_transport tcp -timeout 15000000 -i "$RTSP_URL" \
    -map 0:v:0 -c:v copy -tag:v hvc1 \
    "$@" \
    -f segment -segment_time "$SEGMENT_SECONDS" -segment_atclocktime 1 \
    -strftime 1 -reset_timestamps 1 \
    -segment_format mp4 \
    -segment_format_options movflags=+frag_keyframe+empty_moov+default_base_moof \
    "$REC_DIR/%Y-%m-%d_%H-%M-%S.mp4" &
  FF_PID=$!
  FF_START=$(date +%s)
}

# O ffmpeg está vivo mas parou de gravar? (rede da câmera caiu e a conexão ficou pendurada:
# o processo não termina sozinho). Vale se o arquivo mais recente não é mexido há STALL_SECONDS.
rec_stalled() {
  now=$(date +%s)
  [ $((now - LAST_WD)) -ge "$WATCHDOG_EVERY" ] || return 1
  LAST_WD=$now
  [ $((now - FF_START)) -ge "$STALL_SECONDS" ] || return 1     # dá tempo de conectar ao iniciar
  newest=$(ls -t "$REC_DIR"/*.mp4 2>/dev/null | head -n 1)
  [ -n "$newest" ] || return 0                                  # nenhum arquivo desde que iniciou
  mt=$(stat -c %Y "$newest" 2>/dev/null) || return 1
  [ $((now - mt)) -ge "$STALL_SECONDS" ]
}

trap 'log recorder "encerrando"; stop_ff; exit 0' TERM INT

set_state starting
log recorder "supervisor iniciado (segmentos de ${SEGMENT_SECONDS}s, áudio=${AUDIO_MODE})"

INIT_FLAG="$CTL_DIR/init-storage"   # criado pelo assistente de primeiro acesso

while true; do
  if [ -f "$INIT_FLAG" ] && init_storage; then rm -f "$INIT_FLAG"; fi
  if [ -f "$PAUSE_FLAG" ]; then
    # Pausado pelo usuário: solta o disco (sem tocar nele) para permitir desmontar.
    if [ -n "$FF_PID" ]; then
      log recorder "pausa solicitada: parando gravação"
      stop_ff
    fi
    set_state paused
  elif disk_ok; then
    if [ -n "$FF_PID" ] && ! kill -0 "$FF_PID" 2>/dev/null; then
      wait "$FF_PID" 2>/dev/null
      FF_PID=""
      if [ $(( $(date +%s) - FF_START )) -lt 20 ]; then
        log recorder "ffmpeg caiu logo ao iniciar (câmera fora do ar ou credencial errada?); aguardando 25s"
        set_state camera_error
        sleep 25 &
        wait $!
      else
        log recorder "ffmpeg encerrou; reiniciando"
      fi
    fi
    if [ -z "$FF_PID" ]; then
      log recorder "iniciando gravação"
      start_ff
    fi
    if [ -n "$FF_PID" ] && kill -0 "$FF_PID" 2>/dev/null && rec_stalled; then
      log recorder "ffmpeg vivo, mas sem gravar há mais de ${STALL_SECONDS}s (conexão com a câmera travada); reiniciando"
      stop_ff
      set_state camera_error
      sleep 5 &
      wait $!
    elif [ -n "$FF_PID" ] && kill -0 "$FF_PID" 2>/dev/null; then
      set_state recording
    fi
  else
    if [ -n "$FF_PID" ]; then
      log recorder "armazenamento indisponível: parando gravação"
      stop_ff
    fi
    set_state waiting_disk
  fi
  sleep "$CHECK_INTERVAL" &
  wait $!
done
