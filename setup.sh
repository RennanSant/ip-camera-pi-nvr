#!/usr/bin/env bash
# setup.sh: ponto único de instalação e operação do ip-camera-pi-nvr.
# Rode sem argumentos para ver os comandos.
set -euo pipefail
cd "$(dirname "$0")"

say()  { printf '>> %s\n' "$*"; }
warn() { printf '!! %s\n' "$*" >&2; }
die()  { printf 'ERRO: %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'EOF'
Uso: ./setup.sh <comando> [opções]

No seu PC:
  deploy [--dry-run] [--no-icons] [--no-host] [serviço ...]
        Gera os ícones, confere tudo, faz backup no Pi, envia o código, valida no Pi
        e só então sobe os containers. Com nomes de serviço (ex.: camera web) mexe só
        neles e a gravação não para. --dry-run mostra o que faria sem enviar nada.
  rollback [--yes] [arquivo]
        Volta o Pi para o último backup feito pelo deploy (ou para o arquivo indicado).
  icons Gera os ícones (PNG/ICO) em web/assets/. Precisa de Python 3 e Pillow.
  hooks Ativa o guardrail do git neste clone.

No Pi:
  host  Instala a parte do host (SMART, montar/desmontar). Idempotente. Pede sudo.
  senha Cria ou troca a senha de um usuário do login da página.

Configuração do deploy: copie .deploy.env.example para .deploy.env e ajuste.
EOF
}

# ----------------------------------------------------------------- utilidades
find_python() {
  local c
  for c in python3 python; do
    command -v "$c" >/dev/null 2>&1 || continue
    "$c" -c 'import sys; sys.exit(sys.version_info < (3, 8))' >/dev/null 2>&1 && { echo "$c"; return 0; }
  done
  if command -v py >/dev/null 2>&1 && py -3 -c 'import sys' >/dev/null 2>&1; then echo "py -3"; return 0; fi
  return 1
}

ICON_FILES=(favicon.ico favicon-32.png apple-touch-icon.png icon-192.png icon-512.png icon-maskable-512.png)
icons_ok() { local f; for f in "${ICON_FILES[@]}"; do [ -f "web/assets/$f" ] || return 1; done; }

# ----------------------------------------------------------------- icons
cmd_icons() {
  local py
  py="$(find_python)" || die "Python 3.8+ não encontrado."
  # shellcheck disable=SC2086
  $py -c 'import PIL' 2>/dev/null || die "falta o Pillow: $py -m pip install pillow"
  # shellcheck disable=SC2086
  $py tools/make-icons.py
  icons_ok || die "o gerador terminou, mas faltam arquivos em web/assets/"
  say "ícones gerados em web/assets/"
}

# ----------------------------------------------------------------- hooks
cmd_hooks() {
  git rev-parse --show-toplevel >/dev/null 2>&1 || die "isto não é um clone git."
  cd "$(git rev-parse --show-toplevel)"
  git config core.hooksPath .githooks
  chmod +x .githooks/pre-commit .githooks/commit-msg .githooks/pre-push
  local gitdir
  gitdir="$(git rev-parse --absolute-git-dir)"
  if [ ! -f "$gitdir/guardrail-denylist" ]; then
    cat > "$gitdir/guardrail-denylist" <<'EOF'
# Textos que NUNCA podem aparecer nos arquivos do repositório (um por linha, literal, sem diferenciar
# maiúsculas). Este arquivo fica em .git/ e não é enviado ao GitHub. Ex.: seu e-mail, hostnames,
# IPs reais, nomes de dispositivos, domínios, senha da câmera.
EOF
    say "criado $gitdir/guardrail-denylist (preencha com seus dados pessoais)"
  fi
  say "guardrail ativo (core.hooksPath=.githooks)"
}

# ----------------------------------------------------------------- host (no Pi)
cmd_host() {
  if [ "$(id -u)" -ne 0 ]; then exec sudo "$PWD/setup.sh" host; fi
  ./host/install-host.sh
}

# ----------------------------------------------------------------- senha (no Pi)
cmd_senha() {
  local user pw pw2
  mkdir -p auth && chmod 700 auth
  read -rp "Usuário: " user
  read -rsp "Senha (mínimo 10 caracteres): " pw; echo
  read -rsp "Repita a senha: " pw2; echo
  [ "$pw" = "$pw2" ] || die "As senhas não conferem."
  printf '%s' "$pw" | python3 tools/passwd.py "$user" auth/users.json
  say "Pronto. O controller lê o arquivo a cada login; não precisa reiniciar nada."
}

# ----------------------------------------------------------------- deploy / rollback
# Lê .deploy.env como DADOS (CHAVE=valor), sem executá-lo como script: um valor como "x;comando" não roda nada.
# Variável já definida no ambiente tem prioridade sobre o arquivo.
read_deploy_env() {
  local line k v
  [ -f .deploy.env ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    [[ "$line" =~ ^(export[[:space:]]+)?(PI_HOST|SSH_KEY|REMOTE_DIR)=(.*)$ ]] || continue
    k="${BASH_REMATCH[2]}"; v="${BASH_REMATCH[3]}"
    v="${v%%[[:space:]]#*}"                                  # comentário no fim da linha
    v="${v#"${v%%[![:space:]]*}"}"; v="${v%"${v##*[![:space:]]}"}"   # espaços nas pontas
    v="${v#\"}"; v="${v%\"}"; v="${v#\'}"; v="${v%\'}"
    v="${v/#\$HOME/$HOME}"; v="${v/#\~/$HOME}"
    [ -n "${!k:-}" ] || printf -v "$k" '%s' "$v"
  done < .deploy.env
}

load_config() {
  read_deploy_env
  PI_HOST="${PI_HOST:?defina PI_HOST (ex.: pi@192.168.0.10) em .deploy.env ou no ambiente}"
  SSH_KEY="${SSH_KEY:-$HOME/.ssh/id_ed25519}"
  REMOTE_DIR="${REMOTE_DIR:-camera-nvr}"      # relativo ao home do usuário no servidor
  # esses valores entram em comandos remotos: só caracteres inofensivos
  [[ "$PI_HOST" =~ ^[A-Za-z0-9._@:-]+$ ]] || die "PI_HOST com caracteres inválidos."
  [[ "$REMOTE_DIR" =~ ^[A-Za-z0-9._/-]+$ ]] && [[ "$REMOTE_DIR" != *..* ]] || die "REMOTE_DIR com caracteres inválidos."
  SSH=(ssh -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15)
  [ -f "$SSH_KEY" ] && SSH+=(-i "$SSH_KEY")
  SSH+=("$PI_HOST")
}
remote() { "${SSH[@]}" "$@"; }

probe_remote() {      # só leitura
  PROBE="$(remote "cd ~ && { [ -d '$REMOTE_DIR' ] && echo dir=ok || echo dir=novo; \
command -v docker >/dev/null 2>&1 && echo docker=ok || echo docker=falta; \
sudo -n true 2>/dev/null && echo sudo=ok || echo sudo=falta; \
[ -f '$REMOTE_DIR/.env' ] && echo env=ok || echo env=falta; \
[ -f '$REMOTE_DIR/docker-compose.yaml' ] && echo compose=ok || echo compose=falta; \
echo livre_kb=\$(df -Pk . | awk 'NR==2{print \$4}'); }")" || die "não consegui falar com $PI_HOST por SSH (chave, rede ou Tailscale?)."
}
pval() { printf '%s\n' "$PROBE" | sed -n "s/^$1=//p" | head -1; }

local_checks() {
  local f missing=0 py
  for f in docker-compose.yaml .env.example tools/Dockerfile tools/camera_api.py tools/server.py tools/recorder.sh \
           tools/cleaner.sh tools/common.sh tools/passwd.py web/index.html web/login.html web/nginx.conf \
           web/rec.conf.template web/hls.min.js web/assets/favicon.svg web/assets/manifest.webmanifest \
           host/install-host.sh host/hd-ctl.sh host/hdd-stats.py; do
    [ -f "$f" ] || { warn "arquivo obrigatório ausente: $f"; missing=1; }
  done
  [ "$missing" -eq 0 ] || die "o repositório está incompleto."
  for f in setup.sh hd.sh tools/*.sh host/*.sh host/*.py host/*.service host/*.path host/*.timer; do
    # CRLF num .sh/.py/.service (o shebang e o systemd não toleram \r) quebra no Pi com "$'\r': command not found" (o .gitattributes já força LF no git; aqui pegamos cópias soltas)
    if [[ "$(<"$f")" == *$'\r'* ]]; then die "$f tem fim de linha do Windows (CRLF). Converta: sed -i 's/\\r$//' $f"; fi
    case "$f" in *.sh) bash -n "$f" || die "erro de sintaxe em $f" ;; esac
  done
  if py="$(find_python)"; then
    # shellcheck disable=SC2086
    $py - tools/*.py host/*.py web/assets/manifest.webmanifest <<'EOF' || die "erro de sintaxe em Python/JSON (veja acima)."
import json, sys
for f in sys.argv[1:]:
    src = open(f, encoding="utf-8").read()
    if f.endswith(".py"):
        compile(src, f, "exec")
    else:
        json.loads(src)
EOF
  else
    warn "Python não encontrado: pulei a checagem de sintaxe dos .py e do manifest."
  fi
}

pack() {
  tar --exclude=.git --exclude=.env --exclude=.deploy.env --exclude=control --exclude=auth --exclude=ptzauto \
      --exclude=.deploy-backup --exclude=tests --exclude=__pycache__ --exclude='*.bak*' --exclude='*.tmp' --exclude='*.mp4' -czf - .
}

wait_healthy() {      # espera até 2 min; sucesso = nenhum container "starting/unhealthy/reiniciando/parado"
  local i out
  for i in $(seq 1 "${SETUP_HEALTH_TRIES:-24}"); do
    out="$(remote "cd '$REMOTE_DIR' && sudo docker compose ps --format '{{.Name}} {{.Status}}'" 2>&1)" || true
    if [ -n "$out" ] && ! printf '%s\n' "$out" | grep -qiE 'unhealthy|starting|restarting|exited|dead|created'; then
      printf '%s\n' "$out"; return 0
    fi
    sleep "${SETUP_HEALTH_SLEEP:-5}"
  done
  printf '%s\n' "$out"; return 1
}

web_probe() {         # a página de login responde 200?
  local port code
  port="$(remote "grep -E '^WEB_PORT=' '$REMOTE_DIR/.env' 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '\"' || true")"
  [[ "$port" =~ ^[0-9]{2,5}$ ]] || port=8099
  code="$(remote "curl -s -o /dev/null -w '%{http_code}' --max-time 8 http://127.0.0.1:$port/login || true")"
  [ "$code" = 200 ] || { warn "a página de login respondeu '$code' em vez de 200 (porta $port)."; return 1; }
  say "página de login: 200 OK (porta $port)"
}

restore_backup() {    # $1 = nome do arquivo em .deploy-backup/
  remote "cd '$REMOTE_DIR' && tar -xzf '.deploy-backup/$1'" && say "arquivos restaurados de $1"
}

validate_remote() {   # antes de mexer em container nenhum
  local img
  if [ "$(pval env)" != ok ]; then say "sem .env no Pi: pulei a validação do compose."; return 0; fi
  remote "cd '$REMOTE_DIR' && sudo docker compose config -q" || { warn "docker compose config falhou."; return 1; }
  img="$(remote "cd '$REMOTE_DIR' && sudo docker compose config --images 2>/dev/null | grep -m1 nginx || true")"
  if [[ "$img" =~ ^[A-Za-z0-9._/:@-]+$ ]]; then
    remote "cd '$REMOTE_DIR' && sudo docker run --rm --entrypoint sh -v \"\$PWD/web/nginx.conf:/etc/nginx/nginx.conf:ro\" '$img' -c 'touch /tmp/rec.conf; nginx -t'" \
      || { warn "nginx -t falhou."; return 1; }
  else
    warn "não achei a imagem do nginx no compose: pulei o nginx -t."
  fi
  say "compose e nginx validados no Pi."
}

cmd_deploy() {
  local dry=0 icons=1 host=1 services=() s ts have_backup=0 up_cmd restart_web=1 kb
  while [ $# -gt 0 ]; do
    case "$1" in
      --dry-run) dry=1 ;;
      --no-icons) icons=0 ;;
      --no-host) host=0 ;;
      -*) die "opção desconhecida: $1" ;;
      *) [[ "$1" =~ ^[a-z][a-z0-9_-]*$ ]] || die "nome de serviço inválido: $1"; services+=("$1") ;;
    esac
    shift
  done
  load_config

  say "1/6 Conferindo o repositório local..."
  if [ "$icons" -eq 1 ] && ! icons_ok; then
    cmd_icons || warn "sem ícones PNG/ICO: o NVR funciona, mas sem o ícone do iPhone/Android (rode './setup.sh icons' depois)."
  fi
  local_checks

  say "2/6 Conferindo o Pi ($PI_HOST)..."
  probe_remote
  [ "$(pval docker)" = ok ] || die "o Docker não está instalado no Pi."
  [ "$(pval sudo)" = ok ] || die "o usuário do Pi precisa de sudo sem senha (sudo -n) para o deploy."
  kb="$(pval livre_kb)"; [[ "$kb" =~ ^[0-9]+$ ]] || kb=0
  [ "$kb" -ge 204800 ] || die "pouco espaço livre no Pi ($((kb / 1024)) MB). Libere ao menos 200 MB (docker builder prune)."
  if [ "${#services[@]}" -gt 0 ] && [ "$(pval compose)" = ok ] && [ "$(pval env)" = ok ]; then
    local avail; avail="$(remote "cd '$REMOTE_DIR' && sudo docker compose config --services")" || die "não consegui listar os serviços no Pi."
    for s in "${services[@]}"; do printf '%s\n' "$avail" | grep -qx "$s" || die "serviço '$s' não existe (existem: $(echo $avail))."; done
  fi
  [ "$(pval env)" = ok ] || warn "o Pi não tem .env em $REMOTE_DIR: o código será enviado, mas os containers NÃO serão iniciados."

  if [ "$dry" -eq 1 ]; then
    say "[dry-run] enviaria $(pack | tar -tzf - | grep -vc '/$') arquivos ($(( $(pack | wc -c) / 1024 )) KB) para $PI_HOST:$REMOTE_DIR"
    say "[dry-run] containers: ${services[*]:-todos} | parte do host: $([ "$host" -eq 1 ] && echo sim || echo não)"
    say "[dry-run] nada foi alterado."
    return 0
  fi

  ts="$(date +%Y%m%d-%H%M%S)"
  say "3/6 Backup no Pi e envio do código..."
  if [ "$(pval compose)" = ok ]; then
    remote "cd '$REMOTE_DIR' && mkdir -p .deploy-backup && tar --exclude='*.bak*' --exclude=__pycache__ -czf '.deploy-backup/$ts.tgz' \$(ls -d tools web host docker-compose.yaml setup.sh hd.sh 2>/dev/null) \
&& ls -1t .deploy-backup/*.tgz | tail -n +6 | xargs -r rm -f" || die "não consegui fazer o backup no Pi; nada foi alterado."
    have_backup=1
  fi
  if ! pack | remote "mkdir -p '$REMOTE_DIR/control' && mkdir -p '$REMOTE_DIR/auth' '$REMOTE_DIR/ptzauto' && chmod 700 '$REMOTE_DIR/auth' '$REMOTE_DIR/ptzauto' \
&& tar -xzf - -C '$REMOTE_DIR' && cd '$REMOTE_DIR' && chmod +x setup.sh hd.sh host/*.sh tools/*.sh"; then
    warn "o envio falhou."
    [ "$have_backup" -eq 1 ] && restore_backup "$ts.tgz"
    die "deploy interrompido; nenhum container foi tocado."
  fi
  probe_remote

  say "4/6 Validando no Pi (antes de reiniciar qualquer coisa)..."
  if ! validate_remote; then
    [ "$have_backup" -eq 1 ] && restore_backup "$ts.tgz"
    die "a validação falhou; os arquivos antigos foram restaurados e nenhum container foi tocado."
  fi

  if [ "$host" -eq 1 ]; then
    say "5/6 Atualizando a parte do host (systemd)..."
    remote "cd '$REMOTE_DIR' && sudo ./host/install-host.sh" || warn "install-host falhou (o deploy continua; veja a saída acima)."
  else
    say "5/6 Parte do host: pulada (--no-host)."
  fi

  if [ "$(pval env)" != ok ]; then
    warn "código enviado, containers NÃO iniciados: falta o .env no Pi (veja o README)."
    return 0
  fi

  say "6/6 Construindo e subindo ${services[*]:-todos os containers}..."
  if [ "${#services[@]}" -eq 0 ]; then
    up_cmd="sudo docker compose up -d --build --remove-orphans"
  else
    # os serviços do projeto compartilham uma imagem que só o serviço com "build:" constrói: reconstrói antes,
    # senão "up --no-deps camera" reaproveita a imagem velha e o código novo não entra no container
    up_cmd="sudo docker compose build && sudo docker compose up -d --no-deps ${services[*]}"
    printf '%s\n' "${services[@]}" | grep -qx web || restart_web=0
  fi
  remote "cd '$REMOTE_DIR' && $up_cmd" || { warn "docker compose up falhou. Para voltar: ./setup.sh rollback"; return 1; }
  # nginx.conf/index.html/login.html são montados por bind: o container só relê ao reiniciar
  if [ "$restart_web" -eq 1 ]; then remote "cd '$REMOTE_DIR' && sudo docker compose restart web" || true; fi

  say "Aguardando os containers ficarem saudáveis..."
  if wait_healthy && web_probe; then
    remote "cd '$REMOTE_DIR' && rm -rf deploy.sh set-password.sh .githooks/install.sh tests" || true   # scripts antigos, substituídos pelo setup.sh
    say "Deploy concluído. Backup para rollback: .deploy-backup/$ts.tgz"
  else
    warn "algum container não ficou saudável. Para voltar ao estado anterior: ./setup.sh rollback"
    return 1
  fi
}

cmd_rollback() {
  local yes=0 file="" latest ans
  while [ $# -gt 0 ]; do case "$1" in --yes) yes=1 ;; -*) die "opção desconhecida: $1" ;; *) file="$1" ;; esac; shift; done
  load_config
  probe_remote
  [ "$(pval sudo)" = ok ] || die "o usuário do Pi precisa de sudo sem senha."
  if [ -z "$file" ]; then
    latest="$(remote "cd '$REMOTE_DIR' && ls -1t .deploy-backup/*.tgz 2>/dev/null | head -1 | xargs -r basename")"
    [ -n "$latest" ] || die "não há backups em $REMOTE_DIR/.deploy-backup no Pi."
    file="$latest"
  fi
  [[ "$file" =~ ^[A-Za-z0-9._-]+\.tgz$ ]] || die "nome de backup inválido: $file"
  say "Vou restaurar $file no Pi e recriar os containers."
  if [ "$yes" -ne 1 ]; then read -rp "Continuar? [s/N] " ans; [[ "$ans" =~ ^[sS]$ ]] || die "cancelado."; fi
  restore_backup "$file" || die "não consegui restaurar $file."
  remote "cd '$REMOTE_DIR' && sudo docker compose up -d --build --remove-orphans && sudo docker compose restart web"
  wait_healthy && web_probe && say "Rollback concluído."
}

# ----------------------------------------------------------------- principal
case "${1:-}" in
  deploy)   shift; cmd_deploy "$@" ;;
  rollback) shift; cmd_rollback "$@" ;;
  icons)    cmd_icons ;;
  hooks)    cmd_hooks ;;
  host)     cmd_host ;;
  senha)    cmd_senha ;;
  ""|-h|--help|help) usage ;;
  *) usage >&2; exit 1 ;;
esac
