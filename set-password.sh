#!/usr/bin/env bash
# Cria ou troca a senha de um usuário da página web (rodar NO Pi). A senha é digitada
# aqui e nunca aparece na tela, no histórico ou na linha de comando.
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p auth && chmod 700 auth

read -rp "Usuário: " user
read -rsp "Senha (mínimo 10 caracteres): " pw; echo
read -rsp "Repita a senha: " pw2; echo
[ "$pw" = "$pw2" ] || { echo "As senhas não conferem." >&2; exit 1; }

printf '%s' "$pw" | python3 tools/passwd.py "$user" auth/users.json
echo "Pronto. O controller lê o arquivo a cada login; não precisa reiniciar nada."
