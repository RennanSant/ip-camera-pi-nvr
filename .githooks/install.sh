#!/usr/bin/env bash
# Ativa o guardrail neste clone:  ./.githooks/install.sh
set -e
cd "$(git rev-parse --show-toplevel)"
git config core.hooksPath .githooks
chmod +x .githooks/pre-commit .githooks/commit-msg .githooks/pre-push .githooks/install.sh
gitdir="$(git rev-parse --absolute-git-dir)"
if [ ! -f "$gitdir/guardrail-denylist" ]; then
  cat > "$gitdir/guardrail-denylist" <<'EOF'
# Textos que NUNCA podem aparecer nos arquivos do repositório (um por linha, literal, sem diferenciar
# maiúsculas). Este arquivo fica em .git/ e não é enviado ao GitHub. Ex.: seu e-mail, hostnames,
# IPs reais, nomes de dispositivos, domínios, senha da câmera.
EOF
  echo "criado $gitdir/guardrail-denylist (preencha com seus dados pessoais)"
fi
echo "guardrail ativo (core.hooksPath=.githooks)"
