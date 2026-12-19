#!/bin/bash
# Roda como ROOT no host (acionado pelo camera-nvr-hd.path). Só aceita "on" e "off".
# Instalado em /usr/local/sbin (root:root) pelo install-host.sh; nunca executar a
# partir de pasta gravável pelo usuário.
set -u

# Configuração gerada pelo install-host.sh a partir do .env (APP, MOUNT_POINT, REC_DIR, DEPENDENTS).
# O arquivo é de root; os valores já vêm escapados (printf %q).
# As variáveis NVR_* (uso interno) sobrescrevem os caminhos; em produção valem os padrões.
CONF="${NVR_CONF:-/etc/camera-nvr.conf}"
[ -f "$CONF" ] && . "$CONF"
APP="${APP:-}"
MP="${MOUNT_POINT:-}"
CONTROL="$APP/control"
REQ="$CONTROL/request"
STATE_DIR="${NVR_STATE_DIR:-/run/camera-nvr}"
STATE="$STATE_DIR/state.json"
PERSIST="${NVR_PERSIST:-/var/lib/camera-nvr}"
BOOT_ID_FILE="${NVR_BOOT_ID_FILE:-/proc/sys/kernel/random/boot_id}"
DEV_DIR="${NVR_DEV_DIR:-/dev}"
# Containers de outros projetos que usam o HDD e precisam ser parados antes de desmontar
# (eles montam o disco com rprivate e ficariam vendo o disco antigo). Separados por espaço.
DEPENDENTS="${DEPENDENTS:-}"
# Montar/desmontar SEMPRE pela unidade do systemd (gerada do fstab) e não com mount/umount:
# um sistema de arquivos FUSE (ex.: ntfs-3g) usa um daemon que, se iniciado daqui, morreria junto com
# este serviço oneshot (o systemd mata o cgroup ao terminar) e o disco "desmontaria" sozinho.
UNIT=""
[ -n "$MP" ] && UNIT="$(systemd-escape -p --suffix=mount "$MP")"

mkdir -p "$STATE_DIR" "$PERSIST"

# Serializa execuções deste script (ex.: dois pedidos em sequência rápida). Só vale para o próprio NVR:
# não coordena com controladores de outros projetos.
if command -v flock >/dev/null 2>&1; then
  exec 9>"$STATE_DIR/hd.lock"
  flock -w 180 9 || exit 0
fi

json_escape() {  # escapa o texto para ir dentro de uma string JSON
  local s=$1
  s=${s//\\/\\\\}; s=${s//\"/\\\"}; s=${s//$'\n'/ }; s=${s//$'\r'/ }; s=${s//$'\t'/ }
  printf '%s' "$s"
}

setstate() {  # $1=estado (busy|ok|unmounted|error)  $2=mensagem (qualquer texto: é escapado aqui)
  printf '{"state":"%s","message":"%s","ts":%s}\n' "$1" "$(json_escape "$2")" "$(date +%s)" > "$STATE.tmp" \
    && mv -f "$STATE.tmp" "$STATE"
}

recorder_paused() {
  [ "$(head -c 32 "$CONTROL/recorder-state" 2>/dev/null)" = paused ] \
    && [ -n "$(find "$CONTROL/recorder-state" -mmin -1 2>/dev/null)" ]
}

# O cleaner publica "busy" enquanto mexe no disco (e renova o arquivo a cada ~1 s). "busy" velho (cleaner
# morto) não conta: só vale se o arquivo foi atualizado nos últimos 30 s.
cleaner_busy() {
  local f="$CONTROL/cleaner-state" m
  [ "$(head -c 16 "$f" 2>/dev/null)" = busy ] || return 1
  m=$(stat -c %Y "$f" 2>/dev/null) || return 1
  [ $(( $(date +%s) - m )) -lt 30 ]
}

# Ponto de montagem "morto" (FUSE sem daemon: aparece em mountinfo mas stat falha com
# "Transport endpoint is not connected"). Se ficar para trás, contamina novas montagens.
clean_dead_mount() {
  if grep -q " $MP " /proc/self/mountinfo 2>/dev/null && ! timeout 5 stat "$MP" >/dev/null 2>&1; then
    umount -l "$MP" 2>/dev/null
  fi
}

is_running() { [ "$(docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null)" = true ]; }

# O container tem algum mount que cobre o disco (está sob MOUNT_POINT, ou é um pai dele, como /mnt)?
# Saída: uma linha "origem|propagação" por mount relevante.
mounts_covering_mp() {
  local line src mp="${MP%/}"
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    src="${line%%|*}"; src="${src%/}"
    case "$src/" in "$mp/"*) echo "$line" ;; esac          # sob o ponto de montagem (ou ele mesmo)
    case "$mp/" in "$src/"*) echo "$line" ;; esac          # pai do ponto de montagem
  done < <(docker inspect -f '{{range .Mounts}}{{.Source}}|{{.Propagation}}{{println}}{{end}}' "$1" 2>/dev/null) | sort -u
}

# --- dependentes -------------------------------------------------------------------------------
FAILED=""      # nomes que não consegui iniciar/reiniciar
RESTARTED=""   # reiniciados por estarem com a visão antiga do disco
note_failed() { FAILED="${FAILED:+$FAILED }$1"; }

stop_dependent() {  # $1=container; registra o flag só se o stop deu certo
  if docker stop -t 10 "$1" >/dev/null 2>&1; then touch "$PERSIST/stopped-$1"; else note_failed "$1"; fi
}

# Religa quem foi parado por nós. O flag só some se o docker start deu certo (senão fica para nova tentativa).
start_stopped_dependents() {
  local f c
  for f in "$PERSIST"/stopped-*; do
    [ -e "$f" ] || continue
    c=${f##*/stopped-}
    if docker start "$c" >/dev/null 2>&1; then rm -f "$f"; else note_failed "$c"; fi
  done
}

# Dependente que já estava rodando e subiu ANTES do disco ser montado, com bind rprivate cobrindo o
# disco, continua vendo a pasta vazia do cartão SD: precisa reiniciar.
restart_stale_dependents() {
  local c mount_ts started_ts line prop
  mount_ts=$(systemctl show "$UNIT" -p ActiveEnterTimestamp --value --timestamp=unix 2>/dev/null | tr -d '@[:space:]')
  [[ "$mount_ts" =~ ^[0-9]+$ ]] && [ "$mount_ts" -gt 0 ] || return 0
  for c in $DEPENDENTS; do
    is_running "$c" || continue
    started_ts=$(date -d "$(docker inspect -f '{{.State.StartedAt}}' "$c" 2>/dev/null)" +%s 2>/dev/null) || continue
    [ "$started_ts" -lt "$mount_ts" ] || continue
    while IFS= read -r line; do
      [ -n "$line" ] || continue
      prop="${line#*|}"
      case "$prop" in rslave|rshared|slave|shared) continue ;; esac
      if docker restart -t 10 "$c" >/dev/null 2>&1; then RESTARTED="${RESTARTED:+$RESTARTED }$c"; else note_failed "$c"; fi
      break
    done < <(mounts_covering_mp "$c")
  done
}

# --- motor do disco ----------------------------------------------------------------------------
# Disco físico (/dev/sdX) do HDD. Chamar ENQUANTO está montado ou, se já desmontado, pelo UUID/último visto.
find_disk() {
  local src pk
  src=$(findmnt -no SOURCE "$MP" 2>/dev/null | head -1)
  if [ -z "$src" ] && [ -n "${HDD_UUID:-}" ]; then src=$(readlink -f "/dev/disk/by-uuid/$HDD_UUID" 2>/dev/null); fi
  if [ -z "$src" ] && [ -f "$PERSIST/hdd-source" ]; then src=$(head -1 "$PERSIST/hdd-source"); fi
  [ -n "$src" ] && [ -e "$src" ] || return 1
  printf '%s\n' "$src" > "$PERSIST/hdd-source" 2>/dev/null     # mesmo arquivo que o coletor de SMART usa
  pk=$(lsblk -no PKNAME "$src" 2>/dev/null | head -1)
  if [ -n "$pk" ]; then echo "$DEV_DIR/$pk"; else echo "$src"; fi
}

# Para o motor (hdparm é opcional). Define SPIN: ok | nohdparm | unknown | unconfirmed.
spin_down() {
  local dev=$1 _
  SPIN=unknown
  command -v hdparm >/dev/null 2>&1 || { SPIN=nohdparm; return 0; }
  [ -n "$dev" ] && [ -e "$dev" ] || { SPIN=unknown; return 0; }
  hdparm -y "$dev" >/dev/null 2>&1
  SPIN=unconfirmed
  for _ in $(seq 1 15); do
    if hdparm -C "$dev" 2>/dev/null | grep -qi 'standby'; then SPIN=ok; return 0; fi
    sleep 1
  done
  return 0
}

spin_msg() {
  case "${SPIN:-unknown}" in
    ok)          echo "O motor parou. Pode remover com segurança." ;;
    nohdparm)    echo "Instale o hdparm para parar o motor automaticamente; sem ele, espere o disco silenciar antes de remover." ;;
    unconfirmed) echo "Não consegui confirmar que o motor parou: espere o disco silenciar antes de remover." ;;
    *)           echo "Não identifiquei o disco para parar o motor: espere o disco silenciar antes de remover." ;;
  esac
}

who_holds_disk() {  # nomes dos programas que seguram o disco (se fuser existir)
  command -v fuser >/dev/null 2>&1 || return 0
  fuser -vm "$MP" 2>&1 | tail -n +2 | awk '{print $NF}' | sort -u | head -5 | tr '\n' ' '
}

do_off() {
  local dev holder c
  clean_dead_mount
  setstate busy "Pausando a gravação..."
  for _ in $(seq 1 20); do recorder_paused && ! cleaner_busy && break; sleep 2; done

  if ! mountpoint -q "$MP"; then
    # Já desmontado (ex.: desmontado por fora): ainda assim para quem ficou com a visão antiga e o motor.
    setstate busy "O HDD já estava desmontado. Conferindo serviços e motor..."
    for c in $DEPENDENTS; do
      if is_running "$c" && [ -n "$(mounts_covering_mp "$c")" ]; then stop_dependent "$c"; fi
    done
    dev=$(find_disk) || dev=""
    spin_down "$dev"
    if [ -n "$FAILED" ]; then
      setstate error "O HDD já estava desmontado, mas não consegui parar: $FAILED."
    else
      setstate unmounted "O HDD já estava desmontado. $(spin_msg)"
    fi
    return
  fi

  dev=$(find_disk) || dev=""        # descobrir ANTES de desmontar (depois o mount some)
  setstate busy "Parando serviços que usam o HDD..."
  for c in $DEPENDENTS; do is_running "$c" && stop_dependent "$c"; done

  setstate busy "Desmontando o HDD..."
  sync
  for _ in 1 2 3 4 5 6; do
    if systemctl stop "$UNIT" 2>/dev/null && ! mountpoint -q "$MP"; then
      setstate busy "Parando o motor do HDD..."
      spin_down "$dev"
      if [ -n "$FAILED" ]; then
        setstate error "HDD desmontado, mas não consegui parar: $FAILED. $(spin_msg)"
      else
        setstate unmounted "HDD desmontado. $(spin_msg)"
      fi
      return
    fi
    sleep 3
  done
  # Falhou: devolve os serviços ao normal; a gravação segue pausada.
  holder=$(who_holds_disk)
  FAILED=""
  start_stopped_dependents
  setstate error "Não foi possível desmontar: o disco está em uso${holder:+ por: $holder}. A gravação segue pausada.${FAILED:+ Também não consegui religar: $FAILED.}"
}

do_on() {
  local marker="${REC_DIR:-$MP/camera}/.nvr-ok" msg
  setstate busy "Montando o HDD..."
  clean_dead_mount
  if ! mountpoint -q "$MP"; then
    if ! timeout 90 systemctl start "$UNIT" 2>/dev/null; then
      setstate error "Falha ao montar. Confira se o HDD está conectado e alimentado; veja: journalctl -u $UNIT"
      return
    fi
  fi
  sleep 2   # reconfere: montagem que "some" logo depois não conta como sucesso
  if ! mountpoint -q "$MP"; then
    setstate error "O HDD montou mas não permaneceu montado. Veja: journalctl -u $UNIT"
    return
  fi
  find_disk >/dev/null 2>&1 || true   # guarda o dispositivo (o coletor de SMART e o spin-down usam)

  # Os dependentes sobem assim que o disco está montado, com ou sem marcador: o marcador só condiciona a gravação.
  setstate busy "Religando os serviços que usam o HDD..."
  FAILED=""; RESTARTED=""
  start_stopped_dependents
  restart_stale_dependents
  msg="${RESTARTED:+ Reiniciados por estarem com a visão antiga do disco: $RESTARTED.}"

  if [ ! -f "$marker" ]; then
    setstate error "Marcador .nvr-ok não encontrado em ${REC_DIR:-$MP/camera}. A gravação continua pausada.${msg}${FAILED:+ Também não consegui iniciar: $FAILED.}"
    return
  fi
  rm -f "$CONTROL/paused"          # a gravação não depende dos dependentes
  if [ -n "$FAILED" ]; then
    setstate error "HDD montado e gravação retomada, mas não consegui iniciar: $FAILED.${msg}"
  else
    setstate ok "HDD montado. Gravação retomada.${msg}"
  fi
}

[ -f "$REQ" ] || exit 0
if [ -z "$APP" ] || [ -z "$MP" ]; then
  rm -f "$REQ"
  setstate error "Sem MOUNT_POINT configurado (.env + install-host.sh): este modo não monta/desmonta disco."
  exit 0
fi

# Pedido: linha 1 = ação (on|off); linha 2 (opcional) = boot_id de quem pediu. Um pedido esquecido de
# antes de um reinício é descartado (boot_id diferente); sem a linha 2 (formato antigo) ele é aceito.
action=$(sed -n 1p "$REQ" 2>/dev/null | head -c 16 | tr -d '[:space:]')
req_boot=$(sed -n 2p "$REQ" 2>/dev/null | head -c 64 | tr -d '[:space:]')
cur_boot=$(head -c 64 "$BOOT_ID_FILE" 2>/dev/null | tr -d '[:space:]')
if [ -n "$req_boot" ] && [ -n "$cur_boot" ] && [ "$req_boot" != "$cur_boot" ]; then
  rm -f "$REQ"
  echo "camera-nvr-hd-ctl: pedido '$action' de antes do reinício descartado" >&2
  exit 0
fi
setstate busy "Pedido recebido..."   # ANTES de remover o pedido: a página nunca vê "livre" no meio
rm -f "$REQ"

case "$action" in
  off) do_off ;;
  on)  do_on ;;
  *)   setstate error "Pedido inválido ignorado." ;;
esac
