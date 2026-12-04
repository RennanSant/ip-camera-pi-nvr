#!/bin/bash
# Roda como ROOT no host (acionado pelo camera-nvr-hd.path). Só aceita "on" e "off".
# Instalado em /usr/local/sbin (root:root) pelo install-host.sh; nunca executar a
# partir de pasta gravável pelo usuário.
set -u

# Configuração gerada pelo install-host.sh a partir do .env (APP, MOUNT_POINT, REC_DIR, DEPENDENTS).
# O arquivo é de root; os valores já vêm escapados (printf %q).
[ -f /etc/camera-nvr.conf ] && . /etc/camera-nvr.conf
APP="${APP:-}"
MP="${MOUNT_POINT:-}"
CONTROL="$APP/control"
REQ="$CONTROL/request"
STATE_DIR=/run/camera-nvr
STATE="$STATE_DIR/state.json"
PERSIST=/var/lib/camera-nvr
# Containers de outros projetos que usam o HDD e precisam ser parados antes de desmontar
# (eles montam o disco com rprivate e ficariam vendo o disco antigo). Separados por espaço.
DEPENDENTS="${DEPENDENTS:-}"
# Montar/desmontar SEMPRE pela unidade do systemd (gerada do fstab) e não com mount/umount:
# o NTFS usa um daemon FUSE (ntfs-3g) que, se iniciado daqui, morreria junto com este
# serviço oneshot (o systemd mata o cgroup ao terminar) e o disco "desmontaria" sozinho.
UNIT=""
[ -n "$MP" ] && UNIT="$(systemd-escape -p --suffix=mount "$MP")"

mkdir -p "$STATE_DIR" "$PERSIST"

setstate() {  # $1=estado (busy|ok|unmounted|error)  $2=mensagem (sem aspas)
  printf '{"state":"%s","message":"%s","ts":%s}\n' "$1" "$2" "$(date +%s)" > "$STATE.tmp" \
    && mv -f "$STATE.tmp" "$STATE"
}

recorder_paused() {
  [ "$(head -c 32 "$CONTROL/recorder-state" 2>/dev/null)" = paused ] \
    && [ -n "$(find "$CONTROL/recorder-state" -mmin -1 2>/dev/null)" ]
}

# Ponto de montagem "morto" (FUSE sem daemon: aparece em mountinfo mas stat falha com
# "Transport endpoint is not connected"). Se ficar para trás, contamina novas montagens.
clean_dead_mount() {
  if grep -q " $MP " /proc/self/mountinfo && ! timeout 5 stat "$MP" >/dev/null 2>&1; then
    umount -l "$MP" 2>/dev/null
  fi
}

do_off() {
  clean_dead_mount
  setstate busy "Pausando a gravação..."
  for _ in $(seq 1 20); do recorder_paused && break; sleep 2; done

  if ! mountpoint -q "$MP"; then
    setstate unmounted "O HDD já estava desmontado. Pode remover."
    return
  fi

  setstate busy "Parando serviços que usam o HDD..."
  for c in $DEPENDENTS; do
    if [ "$(docker inspect -f '{{.State.Running}}' "$c" 2>/dev/null)" = true ]; then
      docker stop -t 10 "$c" >/dev/null 2>&1 && touch "$PERSIST/stopped-$c"
    fi
  done

  setstate busy "Desmontando o HDD..."
  sync
  for _ in 1 2 3 4 5 6; do
    if systemctl stop "$UNIT" 2>/dev/null && ! mountpoint -q "$MP"; then
      setstate unmounted "HDD desmontado. Pode remover com segurança."
      return
    fi
    sleep 3
  done
  # Falhou: devolve os serviços ao normal; a gravação segue pausada.
  for c in $DEPENDENTS; do
    [ -f "$PERSIST/stopped-$c" ] && docker start "$c" >/dev/null 2>&1 && rm -f "$PERSIST/stopped-$c"
  done
  setstate error "Não foi possível desmontar: o disco está em uso. A gravação segue pausada."
}

do_on() {
  setstate busy "Montando o HDD..."
  clean_dead_mount
  if ! mountpoint -q "$MP"; then
    if ! timeout 90 systemctl start "$UNIT" 2>/dev/null; then
      setstate error "Falha ao montar. Confira se o HDD está conectado; se o NTFS ficou sujo, rode chkdsk no Windows ou ntfsfix."
      return
    fi
  fi
  sleep 2   # reconfere: montagem que "some" logo depois não conta como sucesso
  if ! mountpoint -q "$MP"; then
    setstate error "O HDD montou mas não permaneceu montado. Veja: journalctl -u $UNIT"
    return
  fi
  if [ ! -f "${REC_DIR:-$MP/camera}/.nvr-ok" ]; then
    setstate error "Marcador .nvr-ok não encontrado em ${REC_DIR:-$MP/camera}. A gravação continua pausada."
    return
  fi
  for f in "$PERSIST"/stopped-*; do
    [ -e "$f" ] || continue
    c=${f##*/stopped-}
    docker start "$c" >/dev/null 2>&1
    rm -f "$f"
  done
  rm -f "$CONTROL/paused"
  setstate ok "HDD montado. Gravação retomada."
}

[ -f "$REQ" ] || exit 0
if [ -z "$APP" ] || [ -z "$MP" ]; then
  rm -f "$REQ"
  setstate error "Sem MOUNT_POINT configurado (.env + install-host.sh): este modo não monta/desmonta disco."
  exit 0
fi
action=$(head -c 16 "$REQ" 2>/dev/null | tr -d '[:space:]')
rm -f "$REQ"

case "$action" in
  off) do_off ;;
  on)  do_on ;;
  *)   setstate error "Pedido inválido ignorado." ;;
esac
