#!/usr/bin/env bash
# Biblioteca do guardrail (usada por pre-commit, commit-msg e pre-push).
# Objetivo: impedir que segredos, dados pessoais e rastros de IA entrem no repositório público.
#
# Listas LOCAIS (ficam em .git/, nunca vão para o GitHub):
#   .git/guardrail-denylist  textos proibidos (um por linha, texto literal, sem diferenciar maiúsculas)
#   .git/guardrail-allow     caminhos liberados (um por linha) para arquivos normalmente bloqueados
# Também entram na denylist, automaticamente, os valores sensíveis de .env e .deploy.env.
#
# Para liberar UMA linha que é um falso positivo, escreva  guardrail:allow  nela (comentário).

GR_TOP="$(git rev-parse --show-toplevel)"
GR_GIT="$(git rev-parse --absolute-git-dir)"
GR_DENY_FILE="$GR_GIT/guardrail-denylist"
GR_ALLOW_FILE="$GR_GIT/guardrail-allow"
GR_TMP="$(mktemp -d)"
trap 'rm -rf "$GR_TMP"' EXIT

# Identidade única permitida em commits publicados (lida do git local, não fixada aqui).
gr_identity() { printf '%s <%s>' "$(git config user.name)" "$(git config user.email)"; }

# ---------------------------------------------------------------- denylist dinâmica
gr_build_denylist() {
  local out="$GR_TMP/deny" f line val tok
  : > "$out"
  [ -f "$GR_DENY_FILE" ] && grep -vE '^\s*(#|$)' "$GR_DENY_FILE" >> "$out"
  for f in "$GR_TOP/.env" "$GR_TOP/.deploy.env"; do
    [ -f "$f" ] || continue
    while IFS= read -r line; do
      case "$line" in ''|\#*) continue;; esac
      key="${line%%=*}"; val="${line#*=}"
      val="${val%\"}"; val="${val#\"}"; val="${val%\'}"; val="${val#\'}"
      # só chaves que tendem a conter algo pessoal/secreto
      echo "$key" | grep -qiE 'PASS|SECRET|TOKEN|KEY|URL|HOST|USER|UUID|MAC|SSH|MAIL|ID' || continue
      # quebra em pedaços (user:senha@host/caminho) e guarda os que não são exemplo
      for tok in $(printf '%s' "$val" | tr '@:/ =,;' '\n\n\n\n\n\n\n\n'); do
        [ "${#tok}" -ge 4 ] || continue
        case "$tok" in rtsp|http|https|tcp|udp|true|false) continue;; esac
        grep -qFi -- "$tok" "$GR_TOP/.env.example" "$GR_TOP/.deploy.env.example" 2>/dev/null && continue
        printf '%s\n' "$tok" >> "$out"
      done
    done < "$f"
  done
  grep -vE '^\s*$' "$out" | sort -u > "$out.2"; mv "$out.2" "$out"
  GR_DENY="$out"
}

# ---------------------------------------------------------------- caminhos bloqueados
gr_path_blocked() {  # $1=caminho; devolve 0 se bloqueado
  local p="$1"
  [ -f "$GR_ALLOW_FILE" ] && grep -qxF -- "$p" "$GR_ALLOW_FILE" && return 1
  case "$p" in
    .env.example|*.env.example|*.example|*.template|.githooks/*) return 1;;
  esac
  printf '%s' "$p" | grep -qiE '(^|/)\.env(\..*)?$|(^|/)\.deploy\.env$|\.(pem|key|p12|pfx|jks|kdbx|ovpn|crt|cer|csr|gpg|asc)$|(^|/)id_(rsa|ed25519|ecdsa|dsa)|(^|/)(\.netrc|\.npmrc|\.pypirc|\.git-credentials|\.htpasswd)$|(^|/)(auth|control|secrets?|private)/|users\.json$|(^|/)\.claude(/|$)|(^|/)CLAUDE\.md$|\.(mp4|mkv|avi|mov|ts|h264|h265|jpg|jpeg|png|gif|webp|heic|db|sqlite3?|sql|log|bak|bak[0-9a-z-]*|orig|rej|swp|tmp|zip|tar|gz|tgz|7z|rar|pcap|har|tfstate)$|(^|/)(node_modules|__pycache__)/'
}

# ---------------------------------------------------------------- varredura de conteúdo
# gr_scan_file LABEL ARQUIVO  -> imprime achados (sem o valor secreto) e devolve nº de achados
gr_scan_file() {
  local label="$1" f="$2" skip_pii=0
  local hitfile="$GR_TMP/hits.$$"; : > "$hitfile"
  case "$label" in web/hls.min.js) skip_pii=1;; esac
  local self=0; case "$label" in .githooks/*) self=1;; esac

  report() { # $1=categoria  stdin = "linha:texto"  (roda em subshell: conta via arquivo)
    local l
    while IFS= read -r l; do
      printf '  %s:%s  [%s]\n' "$label" "${l%%:*}" "$1" >&2; echo x >> "$hitfile"
    done
  }
  find_re() { # $1=regex PCRE ; ignora linhas com guardrail:allow
    grep -nIP -- "$1" "$f" 2>/dev/null | grep -v 'guardrail:allow'
  }

  # binário: só passa se estiver liberado (já tratado em gr_path_blocked) ou vazio
  if [ -s "$f" ] && ! grep -qI . "$f" 2>/dev/null; then
    printf '  %s  [arquivo binário não liberado]\n' "$label" >&2; return 1   # (falha)
  fi

  # --- segredos (valem para todo arquivo, inclusive o vendorizado)
  find_re '-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----' | report 'chave privada'
  find_re '\b(gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16}|tskey-[A-Za-z0-9-]{10,}|xox[abprs]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{35}|glpat-[A-Za-z0-9_-]{20,}|sk-[A-Za-z0-9_-]{24,}|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.)' | report 'token/chave de API'
  find_re '[a-zA-Z][a-zA-Z0-9+.-]*://[^/\s:@'"'"'"<>]+:[^/\s@'"'"'"<>]+@' | grep -vE 'USUARIO:SENHA|USER:PASS' | report 'URL com usuário:senha'

  if [ "$skip_pii" = 0 ]; then
    find_re '(?i)(pass(word|wd)?|senha|secret|token|api[_-]?key|authkey)\w*["'"'"']?\s*[:=]\s*["'"'"'][^"'"'"'\s$<{][^"'"'"'\s]{3,}["'"'"']' | report 'senha/segredo literal'
    find_re '(?i)\b(password|passwd|senha)=[^&\s{$<"'"'"')]{3,}' | report 'senha em URL/argumento'
    find_re '^\s*(export\s+)?[A-Z0-9_]*(PASS|SECRET|TOKEN|AUTHKEY|API_?KEY)[A-Z0-9_]*=[^\s$"'"'"'<{]+' | report 'variável de segredo preenchida'

    # IPv4: só 0.0.0.0, loopback e os exemplos 192.168.0.10/.50 são aceitos
    find_re '(?<![\d.])(?!(?:0\.0\.0\.0|127\.0\.0\.\d+|192\.168\.0\.(?:10|50)|255\.255\.255\.\d+)(?![\d.]))(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\d.])' | report 'endereço IP não permitido'

    find_re '[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}' | grep -viE '@example\.(com|org|net)|noreply@users\.noreply\.github\.com' | report 'e-mail'
    find_re '\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b' | report 'endereço MAC'
    find_re '(?i)\.ts\.net\b|\btail[0-9a-f]{5,}\.' | report 'nome de tailnet'
    find_re '(?i)(/home/(?!pi/|user/|usuario/)[a-z0-9_.-]+|/Users/[A-Za-z0-9_.-]+|[A-Z]:\\Users\\[A-Za-z0-9_. -]+)' | report 'caminho com nome de usuário'
  fi

  # rastros de IA como coautor / assinatura
  if [ "$self" = 0 ]; then
    find_re '(?i)co-authored-by|noreply@anthropic\.com|generated with \[?claude|🤖 generated' | report 'assinatura/coautoria de IA'
  fi

  # --- denylist local + derivada de .env/.deploy.env
  if [ -s "$GR_DENY" ] && [ "$self" = 0 ]; then
    grep -nIiF -f "$GR_DENY" "$f" 2>/dev/null | grep -v 'guardrail:allow' | report 'valor da denylist (dado pessoal/segredo)'
  fi
  local n; n="$(wc -l < "$hitfile" | tr -d ' ')"
  [ "$n" -eq 0 ]   # 0 achados = sucesso
}

# ---------------------------------------------------------------- mensagem/identidade
gr_check_message() {  # $1=arquivo com a mensagem completa ; devolve 1 se reprovar
  if grep -qiE 'co-authored-by|claude|anthropic|generated with|noreply@anthropic|🤖' "$1"; then
    echo "  mensagem de commit cita IA/coautor (Co-Authored-By, Claude, Anthropic, 'Generated with')" >&2
    return 1
  fi
  return 0
}

gr_check_ident() {  # $1=nome <email> do autor/committer ; devolve 1 se diferente do configurado
  [ "$1" = "$(gr_identity)" ] && return 0
  echo "  identidade '$1' difere da configurada '$(gr_identity)'" >&2
  return 1
}

gr_fail_banner() {
  {
    echo
    echo "GUARDRAIL: bloqueado. Corrija os itens acima."
    echo "  - falso positivo numa linha: acrescente o comentário  guardrail:allow  nela"
    echo "  - arquivo legítimo bloqueado: liste o caminho em .git/guardrail-allow"
    echo "  - NUNCA use --no-verify: ele desliga estas travas."
  } >&2
}
