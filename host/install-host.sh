#!/bin/bash
# Instala a parte do host (rodar NO Pi, com sudo). Idempotente.
set -euo pipefail
cd "$(dirname "$0")"

APP="$(cd .. && pwd)"

# Configuração do host a partir do .env do projeto (sem segredos: só caminhos). O arquivo é "sourced"
# por scripts que rodam como root, então os valores são escapados com printf %q e validados.
getenv() {
  [ -f "$APP/.env" ] || return 0
  grep -E "^$1=" "$APP/.env" | tail -1 | cut -d= -f2- | sed -e 's/^"//' -e 's/"$//' || true
}
{
  echo "# gerado por install-host.sh a partir de $APP/.env - não edite"
  for k in MOUNT_POINT REC_DIR HDD_UUID DEPENDENTS; do
    v="$(getenv "$k")"
    case "$v" in *[!A-Za-z0-9._/@:+\ -]*) echo "valor inválido em $k no .env" >&2; exit 1 ;; esac
    printf '%s=%q\n' "$k" "$v"
  done
  printf 'APP=%q\n' "$APP"
} > /etc/camera-nvr.conf.new
chown root:root /etc/camera-nvr.conf.new && chmod 0644 /etc/camera-nvr.conf.new && mv -f /etc/camera-nvr.conf.new /etc/camera-nvr.conf

install -o root -g root -m 0755 hd-ctl.sh /usr/local/sbin/camera-nvr-hd-ctl
install -o root -g root -m 0755 hdd-stats.py /usr/local/sbin/camera-nvr-hdd-stats
for u in camera-nvr-hd.service camera-nvr-hdd-stats.service camera-nvr-hdd-stats.timer; do
  install -o root -g root -m 0644 "$u" "/etc/systemd/system/$u"
done
sed "s|@APP@|$APP|g" camera-nvr-hd.path > /etc/systemd/system/camera-nvr-hd.path
chmod 0644 /etc/systemd/system/camera-nvr-hd.path

# Pasta de estado em /run criada no boot (o compose precisa dela antes de subir os containers)
echo 'd /run/camera-nvr 0755 root root -' > /etc/tmpfiles.d/camera-nvr.conf
systemd-tmpfiles --create /etc/tmpfiles.d/camera-nvr.conf
mkdir -p /var/lib/camera-nvr

# hdparm é OPCIONAL: sem ele o "Desmontar" não para o motor do disco (só avisa para esperar o disco silenciar).
command -v hdparm >/dev/null 2>&1 || echo "aviso: hdparm não instalado (opcional). Para o motor parar ao desmontar: sudo apt install hdparm"

systemctl daemon-reload
systemctl enable --now camera-nvr-hd.path camera-nvr-hdd-stats.timer
systemctl start camera-nvr-hdd-stats.service   # primeira coleta já agora
echo "host instalado: path=$(systemctl is-active camera-nvr-hd.path) timer=$(systemctl is-active camera-nvr-hdd-stats.timer)"
