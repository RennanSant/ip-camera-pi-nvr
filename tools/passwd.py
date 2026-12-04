#!/usr/bin/env python3
"""Cria/atualiza um usuário em auth/users.json (hash scrypt + salt aleatório).

Uso: printf '%s' "$SENHA" | python3 passwd.py USUARIO ARQUIVO.json
A senha vem pela entrada padrão (não pela linha de comando, que aparece no `ps`).
"""
import hashlib
import json
import os
import secrets
import sys

N, R, P = 2**14, 8, 1


def main():
    if len(sys.argv) != 3:
        sys.exit("uso: passwd.py USUARIO ARQUIVO.json (senha pela stdin)")
    user, path = sys.argv[1], sys.argv[2]
    pw = sys.stdin.read().rstrip("\n")
    if not user or len(user) > 64 or not user.isprintable():
        sys.exit("usuário inválido")
    if len(pw) < 10:
        sys.exit("a senha precisa ter pelo menos 10 caracteres")
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=N, r=R, p=P, dklen=32, maxmem=64 * 1024 * 1024)
    try:
        with open(path, encoding="utf-8") as f:
            users = json.load(f)
    except (OSError, ValueError):
        users = {}
    users[user] = {"salt": salt.hex(), "hash": h.hex(), "n": N, "r": R, "p": P}
    fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(users, f)
    os.replace(path + ".tmp", path)
    os.chmod(path, 0o600)
    print(f"usuário '{user}' gravado em {path}")


if __name__ == "__main__":
    main()
