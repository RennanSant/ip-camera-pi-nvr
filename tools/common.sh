#!/bin/sh
# Funções compartilhadas por recorder.sh e cleaner.sh.

# Definidos no .env (o compose exige REC_DIR). MOUNT_POINT vazio = gravar numa pasta comum,
# sem disco dedicado (cartão SD do próprio Pi, por exemplo): então não há checagem de montagem.
REC_DIR="${REC_DIR:?REC_DIR não definido (.env)}"
MOUNT_POINT="${MOUNT_POINT:-}"
MARKER="$REC_DIR/.nvr-ok"

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') [$1] $2"; }

# O local de gravação está montado (quando há um ponto de montagem configurado)?
storage_mounted() {
  [ -z "$MOUNT_POINT" ] || grep -q " $MOUNT_POINT " /proc/self/mountinfo 2>/dev/null
}

# Retorna 0 só se o armazenamento está realmente montado E acessível.
# Três verificações, da mais barata à mais "pesada":
#  1. o ponto de montagem aparece na tabela de montagens do container
#     (com propagação rslave, desmontar no host remove daqui também);
#  2. o arquivo-marcador existe (uma pasta vazia no SD não tem o marcador);
#  3. um teste de escrita funciona, com timeout (disco morto pode travar I/O).
disk_ok() {
  storage_mounted || return 1
  timeout 5 test -f "$MARKER" || return 1
  timeout 5 touch "$REC_DIR/.heartbeat" 2>/dev/null || return 1
  return 0
}

# Primeira preparação do local de gravação, pedida pelo assistente da página
# (arquivo /control/init-storage). Só cria a pasta e o marcador se o local estiver montado:
# assim nunca "inicializa" a pasta vazia do cartão SD no lugar de um disco que não montou.
init_storage() {
  storage_mounted || return 1
  mkdir -p "$REC_DIR" 2>/dev/null || { log storage "não consegui criar $REC_DIR (permissão? veja PUID/PGID no .env)"; return 1; }
  touch "$MARKER" 2>/dev/null || { log storage "não consegui criar o marcador em $REC_DIR"; return 1; }
  log storage "local de gravação preparado em $REC_DIR"
}
