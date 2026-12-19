#!/usr/bin/env python3
"""Controller: API usada pela página web + autenticação.

Sem privilégio nenhum: lê estado e escreve arquivos de pedido numa pasta compartilhada
(/control). Quem monta/desmonta o HDD é um serviço systemd no host, que só aceita as
ações fixas "on" e "off".

Autenticação: usuário/senha (hash scrypt em /auth/users.json) -> cookie de sessão
aleatório (HttpOnly, SameSite=Strict). Sessões ficam só na memória (reiniciar o
controller desloga todo mundo). O nginx usa /api/auth (auth_request) para proteger
página, gravações e ao vivo; a própria API também confere a sessão (defesa em camadas).
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

REC_DIR = os.environ.get("REC_DIR", "/storage/camera")
MOUNT_POINT = os.environ.get("MOUNT_POINT", "")       # vazio = pasta comum, sem disco dedicado
CONTROL = os.environ.get("CONTROL_DIR", "/control")
HOST_STATE = os.environ.get("HOST_STATE", "/hoststate/state.json")
HDD_STATE = os.environ.get("HDD_STATE", "/hoststate/hdd.json")
USERS_FILE = os.environ.get("USERS_FILE", "/auth/users.json")
CONFIG_FILE = os.path.join(CONTROL, "config.json")      # escolhas do assistente (modo de armazenamento)

MODES = ("hdd", "flash", "folder")
USER_RE = re.compile(r"^[A-Za-z0-9._@-]{3,32}$")
MIN_PW, MAX_PW = 10, 200

COOKIE = "nvr_session"
SESSION_TTL = 12 * 3600          # sem "Manter conectado": cookie de sessão (some ao fechar o navegador) + 12 h no servidor
REMEMBER_TTL = 30 * 86400        # com "Manter conectado": cookie persistente de 30 dias
SESSIONS_FILE = os.environ.get("SESSIONS_FILE", "/auth/sessions.json")   # sobrevive a reinício/deploy (só guarda o hash do token)
MAX_SESSIONS = 20
FAIL_LIMIT, FAIL_WINDOW, LOCK_SECONDS = 5, 600, 600   # 5 erros em 10 min -> bloqueia 10 min

sessions = {}      # sha256(token) -> (usuário, expira)
fails = {}         # ip -> [contagem, início da janela, bloqueado até]
state_lock = threading.Lock()
hash_lock = threading.Lock()   # scrypt usa ~16 MB: um por vez


# ---------- utilidades ----------
def read(path, default=""):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return default


def age(path):
    try:
        return time.time() - os.path.getmtime(path)
    except OSError:
        return None


def is_mounted():
    if not MOUNT_POINT:          # sem ponto de montagem configurado: nada a verificar
        return True
    try:
        with open("/proc/self/mountinfo", encoding="utf-8") as f:
            return any(f" {MOUNT_POINT} " in line for line in f)
    except OSError:
        return False


def atomic_write(path, content):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp, path)


def status():
    disk = is_mounted() and os.path.isfile(os.path.join(REC_DIR, ".nvr-ok"))
    rec_file = os.path.join(CONTROL, "recorder-state")
    rec = read(rec_file, "offline")
    a = age(rec_file)
    if a is None or a > 30:
        rec = "offline"
    try:
        host = json.loads(read(HOST_STATE, "{}"))
    except ValueError:
        host = {}
    mode = storage_mode()
    out = {
        "tz_offset_s": time.localtime().tm_gmtoff,   # fuso dos nomes dos arquivos (timeline)
        "mode": mode,
        "disk": disk,
        "recorder": rec,
        "paused": os.path.exists(os.path.join(CONTROL, "paused")),
        "pending": os.path.exists(os.path.join(CONTROL, "request")),
        "host": host,
    }
    if mode == "hdd" and not MOUNT_POINT:  # sem MOUNT_POINT não há proteção contra gravar no SD
        out["config_error"] = "Modo HDD exige MOUNT_POINT no .env (sem ele não há proteção contra gravar no cartão SD)."
        out["disk"] = False
    if mode == "hdd":                      # SMART, temperatura e espaço vêm do serviço do host
        try:
            hdd = json.loads(read(HDD_STATE, "{}"))
        except ValueError:
            hdd = {}
        ha = age(HDD_STATE)
        hdd["stale"] = ha is None or ha > 180
        out["hdd"] = hdd
    else:                                  # cartão/pendrive/pasta: o próprio controller mede
        out["storage"] = local_storage()
    return out


# ---------- configuração (modo de armazenamento) ----------
def write_json_private(path, obj):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def load_config():
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            c = json.load(f)
        return c if isinstance(c, dict) and c.get("mode") in MODES else None
    except (OSError, ValueError):
        return None


def storage_mode():
    c = load_config()
    return c["mode"] if c else "hdd"       # instalações antigas (sem config.json) eram todas HDD


# ---------- armazenamento local (modos flash e folder) ----------
_storage_cache = {"t": 0.0, "v": None}


def _mount_for(path):
    """(ponto, major:minor, fstype) da montagem que contém `path` (a de ponto mais específico)."""
    best = None
    try:
        with open("/proc/self/mountinfo", encoding="utf-8") as f:
            for line in f:
                left, _, right = line.partition(" - ")
                p, r = left.split(), right.split()
                mp = p[4].replace("\\040", " ")
                if path == mp or path.startswith(mp.rstrip("/") + "/"):
                    if best is None or len(mp) >= len(best[0]):
                        best = (mp, p[2], r[0] if r else "")
    except (OSError, IndexError):
        return None
    return best


def _sys_read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return None


def device_info(path):
    """Descreve o dispositivo físico onde `path` está (lendo só o /sys, sem privilégio)."""
    m = _mount_for(path)
    if not m:
        return None
    _, majmin, fstype = m
    real = os.path.realpath(f"/sys/dev/block/{majmin}")
    if not os.path.isdir(real):
        return {"fstype": fstype}
    diskpath = os.path.dirname(real) if os.path.exists(real + "/partition") else real
    disk = os.path.basename(diskpath)
    info = {"dev": disk, "fstype": fstype, "bus": None, "model": None, "life_used": None}
    sectors = _sys_read(diskpath + "/size")
    if sectors and sectors.isdigit():
        info["size"] = int(sectors) * 512
    if disk.startswith("mmcblk"):
        t = _sys_read(diskpath + "/device/type")           # "SD" ou "MMC" (eMMC)
        info["bus"] = "SD" if t == "SD" else "eMMC" if t == "MMC" else "SD/eMMC"
        info["model"] = _sys_read(diskpath + "/device/name")
        life = _sys_read(diskpath + "/device/life_time")   # só eMMC 5.0+: "0x01 0x01" (faixas de 10%)
        if life:
            try:
                v = max(int(x, 16) for x in life.split())
                if 1 <= v <= 10:
                    info["life_used"] = [(v - 1) * 10, v * 10]
                elif v == 11:
                    info["life_used"] = [100, 100]
            except ValueError:
                pass
    elif disk.startswith("nvme"):
        info["bus"] = "NVMe"
        info["model"] = _sys_read(diskpath + "/device/model")
    elif disk.startswith("sd"):
        info["bus"] = "USB/SATA"
        vendor, model = _sys_read(diskpath + "/device/vendor"), _sys_read(diskpath + "/device/model")
        info["model"] = " ".join(x for x in (vendor, model) if x) or None
        info["removable"] = _sys_read(diskpath + "/removable") == "1"
    return info


def _compute_storage():
    try:
        st = os.statvfs(REC_DIR)
    except OSError:
        return {"present": False, "space": {"mounted": False}}
    total = st.f_blocks * st.f_frsize
    used = (st.f_blocks - st.f_bfree) * st.f_frsize
    free = st.f_bavail * st.f_frsize
    videos = count = day = 0
    cutoff = time.time() - 86400
    try:
        with os.scandir(REC_DIR) as it:
            for e in it:
                if e.name.endswith(".mp4") and e.is_file():
                    es = e.stat()
                    videos += es.st_size
                    count += 1
                    if es.st_mtime >= cutoff:
                        day += es.st_size
    except OSError:
        pass
    out = {"present": True,
           "space": {"mounted": True, "total": total, "used": used, "free": free,
                     "videos": videos, "video_files": count},
           "device": device_info(REC_DIR)}
    # O cleaner regrava cada trecho fechado uma vez (faststart): no flash a escrita real é ~2x o vídeo.
    wbytes = day * 2
    out["write_bytes_day"] = wbytes
    out["cycles_year"] = round(wbytes * 365 / total, 1) if total else None
    return out


def local_storage():
    now = time.time()
    if _storage_cache["v"] is None or now - _storage_cache["t"] > 20:
        _storage_cache["v"], _storage_cache["t"] = _compute_storage(), now
    return _storage_cache["v"]


# ---------- autenticação ----------
def load_users():
    try:
        with open(USERS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def verify_password(user, password):
    """Sempre faz um scrypt (mesmo para usuário inexistente) para igualar o tempo de resposta."""
    rec = load_users().get(user) if isinstance(user, str) else None
    if rec:
        salt, n, r, p = bytes.fromhex(rec["salt"]), rec["n"], rec["r"], rec["p"]
    else:
        salt, n, r, p = b"\0" * 16, 2**14, 8, 1
    with hash_lock:
        h = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=32,
                           maxmem=64 * 1024 * 1024)
    return bool(rec) and hmac.compare_digest(h.hex(), rec["hash"])


def skey(token):
    """Chave da sessão = hash do token: o arquivo em disco nunca guarda o token que vale como senha."""
    return hashlib.sha256(token.encode()).hexdigest()


def save_sessions():
    """Chamar com state_lock. Falha de gravação não derruba o login (a sessão só não sobrevive a reinício)."""
    try:
        write_json_private(SESSIONS_FILE, {k: [u, e] for k, (u, e) in sessions.items()})
    except OSError as e:
        print(f"sessões: não consegui gravar {SESSIONS_FILE}: {e}", flush=True)


def load_sessions():
    try:
        with open(SESSIONS_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return
    now = time.time()
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, list) and len(v) == 2 and isinstance(v[0], str) and isinstance(v[1], (int, float)) and v[1] > now:
                sessions[k] = (v[0], v[1])


def new_session(user, remember=True):
    now = time.time()
    with state_lock:
        for t in [t for t, (_, exp) in sessions.items() if exp < now]:
            del sessions[t]
        while len(sessions) >= MAX_SESSIONS:
            del sessions[min(sessions, key=lambda k: sessions[k][1])]
        token = secrets.token_urlsafe(32)
        sessions[skey(token)] = (user, now + (REMEMBER_TTL if remember else SESSION_TTL))
        save_sessions()
    return token


def session_user(headers):
    raw = headers.get("Cookie")
    if not raw:
        return None
    try:
        c = SimpleCookie(raw)
    except Exception:
        return None
    m = c.get(COOKIE)
    if not m:
        return None
    k = skey(m.value)
    with state_lock:
        s = sessions.get(k)
        if s and s[1] > time.time():
            return s[0]
        sessions.pop(k, None)
    return None


def lock_remaining(ip):
    with state_lock:
        f = fails.get(ip)
        return max(0, int(f[2] - time.time())) if f else 0


def register_fail(ip):
    now = time.time()
    with state_lock:
        f = fails.get(ip)
        if not f or now - f[1] > FAIL_WINDOW:
            f = fails[ip] = [0, now, 0]
        f[0] += 1
        if f[0] >= FAIL_LIMIT:
            f[2] = now + LOCK_SECONDS
        if len(fails) > 500:
            for k in [k for k, v in fails.items() if now - v[1] > FAIL_WINDOW and v[2] < now]:
                del fails[k]


def clear_fails(ip):
    with state_lock:
        fails.pop(ip, None)


def hash_password(password):
    salt = secrets.token_bytes(16)
    with hash_lock:
        h = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32,
                           maxmem=64 * 1024 * 1024)
    return {"salt": salt.hex(), "hash": h.hex(), "n": 2**14, "r": 8, "p": 1}


# ---------- primeiro acesso (assistente) ----------
# Sem usuários cadastrados o app fica em "modo de configuração". Para impedir que a primeira
# pessoa que alcançar a porta assuma o app, o cadastro exige um código impresso nos logs do
# container (quem tem acesso ao servidor consegue ler; quem só chega pela rede não).
setup_lock = threading.Lock()
setup = {"code": None, "printed": 0.0}
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # sem 0/O/1/I


def norm_code(s):
    return re.sub(r"[^A-Z0-9]", "", s.upper())


def boot_id():
    """boot_id do kernel (o mesmo no host e dentro do container); vazio se ilegível."""
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="ascii") as f:
            return f.read().strip()[:64]
    except OSError:
        return ""


def need_setup():
    return not load_users()


def announce_setup_code(force=False):
    """Gera (uma vez por execução) e imprime o código; reimprime no máximo a cada 5 min."""
    now = time.time()
    with setup_lock:
        if setup["code"] is None:
            raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
            setup["code"] = raw[:4] + "-" + raw[4:]
            force = True
        if force or now - setup["printed"] > 300:
            setup["printed"] = now
            print("\n" + "=" * 60 + "\n  PRIMEIRO ACESSO: abra a página e use o código\n\n"
                  f"      {setup['code']}\n\n  (aparece de novo se o controller reiniciar)\n" + "=" * 60 + "\n",
                  flush=True)


def validate_credentials(user, password):
    if not isinstance(user, str) or not USER_RE.match(user):
        return "Usuário inválido: use de 3 a 32 caracteres (letras, números, . _ @ -)."
    if not isinstance(password, str) or len(password) < MIN_PW:
        return f"A senha precisa ter pelo menos {MIN_PW} caracteres."
    if len(password) > MAX_PW:
        return "Senha longa demais."
    return None


def create_users_file(user, record):
    """Cria users.json só se ainda não existir (os.link falha se existir): sem corrida entre dois cadastros."""
    tmp = USERS_FILE + ".new"
    write_json_private(tmp, {user: record})
    try:
        os.link(tmp, USERS_FILE)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def update_account(token, old_user, new_user, record):
    """Troca usuário/senha e derruba as outras sessões (a atual continua, já com o novo nome)."""
    users = load_users()
    users.pop(old_user, None)
    users[new_user] = record
    write_json_private(USERS_FILE, users)
    with state_lock:
        k = skey(token) if token else None
        exp = sessions[k][1] if k in sessions else time.time() + SESSION_TTL
        sessions.clear()
        if k:
            sessions[k] = (new_user, exp)
        save_sessions()


# ---------- HTTP ----------
class Handler(BaseHTTPRequestHandler):
    server_version = "nvr"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, obj=None, headers=None):
        if code == 403:
            print(f"403 em {self.command} {self.path}: Origin={self.headers.get('Origin')!r} "
                  f"Host={self.headers.get('Host')!r} X-NVR={self.headers.get('X-NVR')!r}", flush=True)
        body = json.dumps(obj).encode() if obj is not None else b""
        self.send_response(code)
        if obj is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _ip(self):
        return self.headers.get("X-Real-IP") or self.client_address[0]

    def _csrf_ok(self):
        # Header customizado força preflight CORS; Origin de outro site é recusado.
        if self.headers.get("X-NVR") != "1":
            return False
        origin = self.headers.get("Origin")
        return not (origin and urlparse(origin).netloc != self.headers.get("Host"))

    def _cookie(self, value, max_age):
        """max_age=None -> cookie de sessão (sem Max-Age): o navegador apaga ao fechar."""
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
        age = "" if max_age is None else f"; Max-Age={max_age}"
        return f"{COOKIE}={value}; HttpOnly; SameSite=Strict; Path=/{age}{secure}"

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/health":                        # healthcheck do container (a rede ctl é interna; o nginx não expõe isto)
            return self._send(200, {"ok": True})
        if path == "/api/auth":                    # usado pelo auth_request do nginx
            return self._send(204 if session_user(self.headers) else 401)
        if path == "/api/setup-info":                # público: a tela de login decide entre "entrar" e "primeiro acesso"
            need = need_setup()
            if need:
                announce_setup_code()
            return self._send(200, {"setup": need, "hdd_ok": bool(MOUNT_POINT)})
        if path == "/api/status":
            if not session_user(self.headers):
                return self._send(401, {"error": "unauthorized"})
            return self._send(200, status())
        if path == "/api/account":
            user = session_user(self.headers)
            if not user:
                return self._send(401, {"error": "unauthorized"})
            return self._send(200, {"user": user})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        if not self._csrf_ok():
            return self._send(403, {"error": "forbidden"})
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n > 2048:
                raise ValueError
            data = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            return self._send(400, {"error": "bad request"})

        if path == "/api/login":
            return self._login(data)
        if path == "/api/setup":
            return self._setup(data)
        if path == "/api/logout":
            raw = self.headers.get("Cookie", "")
            try:
                m = SimpleCookie(raw).get(COOKIE)
            except Exception:
                m = None
            if m:
                with state_lock:
                    sessions.pop(skey(m.value), None)
                    save_sessions()
            return self._send(200, {"ok": True}, {"Set-Cookie": self._cookie("", 0)})

        if not session_user(self.headers):
            return self._send(401, {"error": "unauthorized"})
        if path == "/api/hd":
            return self._hd(data)
        if path == "/api/account":
            return self._account(data)
        self._send(404, {"error": "not found"})

    def _cookie_token(self):
        try:
            m = SimpleCookie(self.headers.get("Cookie", "")).get(COOKIE)
        except Exception:
            m = None
        return m.value if m else None

    def _setup(self, data):
        ip = self._ip()
        wait = lock_remaining(ip)
        if wait:
            return self._send(429, {"error": "muitas tentativas", "retry_after": wait},
                              {"Retry-After": str(wait)})
        if not need_setup():
            return self._send(409, {"error": "O app já foi configurado."})
        code, user, pw, mode = data.get("code"), data.get("user"), data.get("password"), data.get("mode")
        if not isinstance(code, str) or len(code) > 40 or mode not in MODES:
            return self._send(400, {"error": "Dados incompletos."})
        if mode == "hdd" and not MOUNT_POINT:
            return self._send(400, {"error": "O modo HDD exige MOUNT_POINT no .env (ponto de montagem do disco). "
                                             "Preencha-o e rode 'docker compose up -d', ou escolha outro modo.", "field": "mode"})
        announce_setup_code()
        if not hmac.compare_digest(norm_code(code), norm_code(setup["code"] or "")):
            print(f"setup: código ERRADO ip={ip}", flush=True)
            register_fail(ip)
            time.sleep(1)
            return self._send(401, {"error": "Código inválido. Ele aparece nos logs: docker compose logs controller", "field": "code"})
        bad = validate_credentials(user, pw)
        if bad:
            return self._send(400, {"error": bad, "field": "user"})
        try:
            record = hash_password(pw)
            # config e pedido de preparo do armazenamento ANTES do usuário: users.json é o marcador de "configurado"
            write_json_private(CONFIG_FILE, {"mode": mode, "created": int(time.time())})
            atomic_write(os.path.join(CONTROL, "init-storage"), "1\n")
            create_users_file(user, record)
        except FileExistsError:
            return self._send(409, {"error": "O app já foi configurado."})
        except OSError as e:
            print(f"setup: falha ao gravar: {e}", flush=True)
            return self._send(500, {"error": "Sem permissão para gravar a configuração. Confira PUID/PGID no .env."})
        clear_fails(ip)
        with setup_lock:
            setup["code"] = None
        print(f"setup concluído: usuário={user!r} modo={mode} ip={ip}", flush=True)
        token = new_session(user)
        self._send(200, {"ok": True}, {"Set-Cookie": self._cookie(token, REMEMBER_TTL)})

    def _account(self, data):
        ip, old = self._ip(), session_user(self.headers)
        wait = lock_remaining(ip)
        if wait:
            return self._send(429, {"error": "muitas tentativas", "retry_after": wait},
                              {"Retry-After": str(wait)})
        cur = data.get("current_password")
        if not isinstance(cur, str) or not cur or len(cur) > MAX_PW:
            return self._send(400, {"error": "Informe a senha atual."})
        if not verify_password(old, cur):
            register_fail(ip)
            time.sleep(1)
            print(f"conta: senha atual ERRADA user={old!r} ip={ip}", flush=True)
            return self._send(400, {"error": "Senha atual incorreta.", "field": "current"})  # 400 (não 401): 401 faz a página ir para o login
        new_user = data.get("new_user") or old
        new_pw = data.get("new_password") or None
        if new_user == old and not new_pw:
            return self._send(400, {"error": "Nada para alterar."})
        if not isinstance(new_user, str) or not USER_RE.match(new_user):
            return self._send(400, {"error": "Usuário inválido: use de 3 a 32 caracteres (letras, números, . _ @ -).", "field": "user"})
        if new_pw is not None and (not isinstance(new_pw, str) or len(new_pw) < MIN_PW or len(new_pw) > MAX_PW):
            return self._send(400, {"error": f"A nova senha precisa ter pelo menos {MIN_PW} caracteres.", "field": "password"})
        users = load_users()
        if new_user != old and new_user in users:
            return self._send(409, {"error": "Esse usuário já existe.", "field": "user"})
        record = hash_password(new_pw) if new_pw else users.get(old) or hash_password(cur)
        try:
            update_account(self._cookie_token(), old, new_user, record)
        except OSError as e:
            print(f"conta: falha ao gravar: {e}", flush=True)
            return self._send(500, {"error": "Sem permissão para gravar o usuário. Confira PUID/PGID no .env."})
        clear_fails(ip)
        print(f"conta alterada: {old!r} -> {new_user!r} (senha {'trocada' if new_pw else 'mantida'}) ip={ip}", flush=True)
        self._send(200, {"ok": True, "user": new_user})

    def _login(self, data):
        ip = self._ip()
        wait = lock_remaining(ip)
        if wait:
            print(f"login BLOQUEADO ip={ip} ({wait}s restantes)", flush=True)
            return self._send(429, {"error": "muitas tentativas", "retry_after": wait},
                              {"Retry-After": str(wait)})
        user, pw = data.get("user"), data.get("password")
        if not isinstance(user, str) or not isinstance(pw, str) or not pw or len(pw) > 200:
            return self._send(400, {"error": "bad request"})
        if verify_password(user, pw):
            clear_fails(ip)
            remember = data.get("remember") is True
            token = new_session(user, remember)
            print(f"login ok user={user[:64]!r} ip={ip} manter={'sim' if remember else 'não'}", flush=True)
            return self._send(200, {"ok": True},
                              {"Set-Cookie": self._cookie(token, REMEMBER_TTL if remember else None)})
        print(f"login FALHOU user={user[:64]!r} ip={ip}", flush=True)
        register_fail(ip)
        time.sleep(1)   # freia ataques de força bruta
        self._send(401, {"error": "usuário ou senha inválidos"})

    def _hd(self, data):
        if storage_mode() != "hdd":
            return self._send(400, {"error": "este modo de armazenamento não tem montar/desmontar"})
        action = data.get("action")
        if action not in ("on", "off"):
            return self._send(400, {"error": "bad action"})
        if os.path.exists(os.path.join(CONTROL, "request")):
            return self._send(409, {"error": "já existe um pedido em andamento"})
        if action == "off":
            atomic_write(os.path.join(CONTROL, "paused"), "1\n")   # o gravador solta o disco
        # linha 2 = boot_id: o host descarta um pedido esquecido de antes de um reinício
        atomic_write(os.path.join(CONTROL, "request"), action + "\n" + boot_id() + "\n")
        self._send(202, {"accepted": action})


def startup():
    if need_setup():
        announce_setup_code(force=True)
    elif load_config() is None:
        # Instalação anterior ao assistente (criada com o antigo set-password.sh, hoje ./setup.sh senha): era sempre HDD.
        try:
            write_json_private(CONFIG_FILE, {"mode": "hdd", "created": int(time.time()), "legacy": True})
            print("config.json criado (modo hdd) para uma instalação anterior ao assistente", flush=True)
        except OSError as e:
            print(f"aviso: não consegui criar config.json: {e}", flush=True)


if __name__ == "__main__":
    startup()
    load_sessions()
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", "9000"))), Handler).serve_forever()
