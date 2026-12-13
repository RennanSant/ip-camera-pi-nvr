#!/usr/bin/env bash
# Sincroniza este repositório com o Raspberry Pi e (re)sobe os containers.
# Uso (a partir do PC):  ./deploy.sh
# O .env NÃO é enviado: ele vive só no Pi.
set -euo pipefail

cd "$(dirname "$0")"
# Dados do seu servidor ficam em .deploy.env (não vai para o git): veja .deploy.env.example
[ -f .deploy.env ] && . ./.deploy.env
PI_HOST="${PI_HOST:?defina PI_HOST (ex.: pi@192.168.0.10) em .deploy.env ou no ambiente}"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/id_ed25519}"
REMOTE_DIR="${REMOTE_DIR:-camera-nvr}"   # relativo ao home do usuário no servidor
SSH=(ssh -i "$SSH_KEY" -o BatchMode=yes "$PI_HOST")

echo ">> Enviando arquivos..."
tar --exclude=.git --exclude=.env --exclude=.deploy.env --exclude=control --exclude=auth --exclude=ptzauto --exclude='*.mp4' -czf - . \
  | "${SSH[@]}" "mkdir -p $REMOTE_DIR/control && install -d -m 700 $REMOTE_DIR/auth $REMOTE_DIR/ptzauto && tar -xzf - -C $REMOTE_DIR && chmod +x $REMOTE_DIR/*.sh $REMOTE_DIR/host/*.sh"

echo ">> Instalando/atualizando a parte do host (systemd)..."
"${SSH[@]}" "cd $REMOTE_DIR && sudo ./host/install-host.sh"

if ! "${SSH[@]}" "test -f $REMOTE_DIR/.env"; then
  echo ">> Código enviado, containers NÃO iniciados: falta o .env no Pi (veja README.md)." >&2
  exit 0
fi

echo ">> Construindo e subindo containers..."
"${SSH[@]}" "cd $REMOTE_DIR && sudo docker compose up -d --build --remove-orphans"
# nginx.conf/index.html/login.html são montados por bind: o container só os relê ao reiniciar
"${SSH[@]}" "cd $REMOTE_DIR && sudo docker compose restart web"
"${SSH[@]}" "cd $REMOTE_DIR && sudo docker compose ps"
