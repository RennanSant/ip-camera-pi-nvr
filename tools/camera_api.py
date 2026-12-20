#!/usr/bin/env python3
"""camera-api: movimento da câmera (ONVIF PTZ) e transmissão ao vivo sob demanda (HLS).

- PTZ: setas (segurar para mover), zoom e posições salvas. Trava de segurança: se o
  navegador parar de renovar o comando, a câmera é parada sozinha em ~1,2 s.
- Ao vivo: o ffmpeg só roda enquanto alguém assiste (heartbeat do navegador). Dois modos:
    h265 -> copia o stream principal (sem recodificar, custo baixo)
    h264 -> converte o substream (800x448) para H.264, compatível com qualquer navegador
- Autenticação: toda chamada precisa de sessão válida (confirmada no controller).
"""
import base64
import calendar
import copy
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse
from xml.sax.saxutils import escape

RTSP_URL = os.environ["RTSP_URL"]
_u = urlparse(RTSP_URL)
USER = unquote(_u.username or "")
PW = unquote(_u.password or "")
HOST = _u.hostname
RTSP_PORT = _u.port or 554
# Substream no formato do firmware XM: credenciais no caminho (senha com & ? # quebraria a URL)
SUB_URL = f"rtsp://{HOST}:{RTSP_PORT}/user={USER}&password={PW}&channel=1&stream=1.sdp?real_stream"
PTZ_URL = f"http://{HOST}:{os.environ.get('ONVIF_PORT', '8899')}/onvif/ptz_service"
DEV_URL = f"http://{HOST}:{os.environ.get('ONVIF_PORT', '8899')}/onvif/device_service"
PROFILE = os.environ.get("PTZ_PROFILE", "000")
LIVE_DIR = "/live"
AUDIO_MODE = os.environ.get("AUDIO_MODE", "aac").split("#")[0].strip()
CONTROLLER_AUTH = "http://controller:9000/api/auth"
LIVE_IDLE_SECONDS = 25      # sem heartbeat do navegador por esse tempo -> desliga o ffmpeg
PTZ_DEADMAN_SECONDS = 1.2   # sem renovação de movimento por esse tempo -> Stop


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


# ---------------------------------------------------------------- autenticação
_auth_cache = {}
_auth_lock = threading.Lock()


def authed(headers):
    """Confirma a sessão no controller (cache curto para não martelar durante o movimento)."""
    cookie = headers.get("Cookie")
    if not cookie:
        return False
    now = time.time()
    with _auth_lock:
        if _auth_cache.get(cookie, 0) > now:
            return True
    try:
        r = urllib.request.urlopen(
            urllib.request.Request(CONTROLLER_AUTH, headers={"Cookie": cookie}), timeout=3)
        ok = r.status == 204
    except Exception:
        ok = False
    with _auth_lock:
        if ok:
            _auth_cache[cookie] = now + 5
        if len(_auth_cache) > 50:
            for k in [k for k, v in _auth_cache.items() if v < now]:
                del _auth_cache[k]
    return ok


# ---------------------------------------------------------------- câmera ligada?
PROBE_TTL = 6          # s: várias abas/aparelhos abertos não geram uma conexão por pedido
_probe = {"at": 0.0, "online": None}
_probe_lock = threading.Lock()


def camera_online():
    """A câmera aceita conexão TCP (RTSP ou ONVIF)? Teste rápido, com cache curto."""
    with _probe_lock:
        if time.time() - _probe["at"] < PROBE_TTL and _probe["online"] is not None:
            return _probe["online"]
    ok = False
    for port in dict.fromkeys((RTSP_PORT, int(os.environ.get("ONVIF_PORT", "8899")))):
        try:
            with socket.create_connection((HOST, port), timeout=1.5):
                ok = True
                break
        except OSError:
            pass
    with _probe_lock:
        _probe.update(at=time.time(), online=ok)
    return ok


# ---------------------------------------------------------------- ONVIF / PTZ
class CameraError(Exception):
    pass


class Ptz:
    def __init__(self):
        self.lock = threading.Lock()
        self.skew = 0.0
        self.skew_at = 0.0
        self.moving = False
        self.last_move = 0.0
        self.seq = 0

    # --- transporte
    def _sync_clock(self):
        body = ('<?xml version="1.0"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body>'
                '<GetSystemDateAndTime xmlns="http://www.onvif.org/ver10/device/wsdl"/></s:Body></s:Envelope>')
        req = urllib.request.Request(DEV_URL, body.encode(), {"Content-Type": "application/soap+xml"})
        try:
            t = urllib.request.urlopen(req, timeout=5).read().decode("utf-8", "replace")
            t = t.split("UTCDateTime")[1]
            g = lambda n: int(re.search(rf"<(?:\w+:)?{n}>(\d+)</", t).group(1))
            cam = calendar.timegm((g("Year"), g("Month"), g("Day"), g("Hour"), g("Minute"), g("Second")))
            self.skew = cam - time.time()
        except Exception:
            self.skew = 0.0
        self.skew_at = time.time()

    def _call(self, body, timeout=6):
        if time.time() - self.skew_at > 600:
            self._sync_clock()
        nonce = secrets.token_bytes(16)
        created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + self.skew))
        digest = base64.b64encode(hashlib.sha1(nonce + created.encode() + PW.encode()).digest()).decode()
        env = (
            '<?xml version="1.0"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Header>'
            '<Security xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">'
            f"<UsernameToken><Username>{escape(USER)}</Username>"
            '<Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">'
            f"{digest}</Password><Nonce>{base64.b64encode(nonce).decode()}</Nonce>"
            '<Created xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">'
            f"{created}</Created></UsernameToken></Security></s:Header><s:Body>{body}</s:Body></s:Envelope>"
        )
        req = urllib.request.Request(PTZ_URL, env.encode(), {"Content-Type": "application/soap+xml"})
        try:
            text = urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", "replace")
        except Exception as e:
            raise CameraError(f"câmera inacessível ({type(e).__name__})")
        if "Fault" in text:
            m = re.search(r"<(?:\w+:)?Text[^>]*>([^<]*)<", text)
            raise CameraError(m.group(1) if m else "a câmera recusou o comando")
        return text

    # --- comandos
    def move(self, pan, tilt, zoom, seq):
        clamp = lambda v: max(-1.0, min(1.0, float(v)))
        pan, tilt, zoom = clamp(pan), clamp(tilt), clamp(zoom)
        with self.lock:
            if seq < self.seq:
                return          # chegou fora de ordem (depois de um Stop mais novo): ignora
            self.seq = seq
            self._call(
                '<ContinuousMove xmlns="http://www.onvif.org/ver20/ptz/wsdl">'
                f"<ProfileToken>{PROFILE}</ProfileToken><Velocity>"
                f'<PanTilt xmlns="http://www.onvif.org/ver10/schema" x="{pan:.3f}" y="{tilt:.3f}"/>'
                f'<Zoom xmlns="http://www.onvif.org/ver10/schema" x="{zoom:.3f}"/>'
                "</Velocity><Timeout>PT2S</Timeout></ContinuousMove>")
            self.moving = True
            self.last_move = time.time()

    def stop(self, seq=None):
        with self.lock:
            if seq is not None:
                if seq < self.seq:
                    return
                self.seq = seq
            self._call(
                '<Stop xmlns="http://www.onvif.org/ver20/ptz/wsdl">'
                f"<ProfileToken>{PROFILE}</ProfileToken><PanTilt>true</PanTilt><Zoom>true</Zoom></Stop>")
            self.moving = False

    def presets(self):
        with self.lock:
            text = self._call(
                f'<GetPresets xmlns="http://www.onvif.org/ver20/ptz/wsdl"><ProfileToken>{PROFILE}</ProfileToken></GetPresets>')
        out = []
        for m in re.finditer(r"<(?:\w+:)?Preset\b([^>]*)>(.*?)</(?:\w+:)?Preset>", text, re.S):
            tok = re.search(r'token="([^"]+)"', m.group(1))
            name = re.search(r"<(?:\w+:)?Name[^>]*>([^<]*)<", m.group(2))
            if tok and name and name.group(1).strip():
                out.append({"token": tok.group(1), "name": name.group(1).strip()})
        return out

    def set_preset(self, name):
        with self.lock:
            text = self._call(
                '<SetPreset xmlns="http://www.onvif.org/ver20/ptz/wsdl">'
                f"<ProfileToken>{PROFILE}</ProfileToken><PresetName>{escape(name)}</PresetName></SetPreset>")
        m = re.search(r"<(?:\w+:)?PresetToken[^>]*>([^<]+)<", text)
        return m.group(1) if m else None

    def goto_preset(self, token):
        with self.lock:
            self._call(
                '<GotoPreset xmlns="http://www.onvif.org/ver20/ptz/wsdl">'
                f"<ProfileToken>{PROFILE}</ProfileToken><PresetToken>{escape(token)}</PresetToken></GotoPreset>")

    def remove_preset(self, token):
        with self.lock:
            self._call(
                '<RemovePreset xmlns="http://www.onvif.org/ver20/ptz/wsdl">'
                f"<ProfileToken>{PROFILE}</ProfileToken><PresetToken>{escape(token)}</PresetToken></RemovePreset>")

    def deadman(self):
        """Trava de segurança: movimento sem renovação recente é interrompido."""
        while True:
            time.sleep(0.4)
            if self.moving and time.time() - self.last_move > PTZ_DEADMAN_SECONDS:
                try:
                    self.stop()
                    log("ptz: deadman acionou Stop (sem renovação do navegador)")
                except CameraError as e:
                    log(f"ptz: falha no Stop do deadman: {e}")
                    self.moving = False


ptz = Ptz()


# ---------------------------------------------------------------- movimentação automática (agenda / loop)
# Estado em pasta PRÓPRIA (./ptzauto), não em ./control: o host reage a arquivos de control/ (ex.: pedido de
# desmontar o HDD, como root), e este container fala com a LAN (ffmpeg/câmera) e não deve poder escrever lá.
AUTO_FILE = os.environ.get("PTZ_AUTO_FILE", "/ptzauto/ptz-auto.json")
AUTO_MODES = ("off", "sched", "loop")
MANUAL_PAUSE = 10            # s: depois de um comando manual (joystick/posição), o automático espera
RETRY_WINDOW = 300           # s: horário agendado com a câmera fora do ar -> tenta de novo por 5 min
RETRY_EVERY = 20
LOOP_MIN, LOOP_MAX = 10, 86400   # piso de 10 s: trocar mais rápido que isso castiga o motor da câmera
MAX_SCHEDULES, MAX_HISTORY, MAX_LOOP_POS = 30, 30, 12
HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,16}$")
NAME_RE = re.compile(r"^[\w .\-]{0,40}$")


def _default_auto():
    return {"mode": "off", "schedules": [], "fired": {},
            "loop": {"seconds": 30, "positions": [], "running": False, "win_on": False, "win_from": "22:00", "win_to": "06:00"},
            "history": []}


def _clean_schedule(d, sid=None):
    """Valida uma programação vinda do navegador ou do arquivo. Devolve (dict, None) ou (None, erro)."""
    if not isinstance(d, dict):
        return None, "programação inválida"
    time_s, tok, days, name = d.get("time"), d.get("token"), d.get("days"), d.get("name", "")
    if not isinstance(time_s, str) or not HHMM.match(time_s):
        return None, "horário inválido"
    if not isinstance(tok, str) or not TOKEN_RE.match(tok):
        return None, "escolha uma posição"
    if not isinstance(days, list) or not days or not all(isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= 6 for x in days):
        return None, "escolha pelo menos um dia"
    if not isinstance(name, str) or not NAME_RE.match(name.strip()):
        return None, "nome inválido (até 40 letras, números, espaço, . - _)"
    return {"id": sid or secrets.token_hex(4), "time": time_s, "token": tok, "days": sorted(set(days)),
            "on": d.get("on", True) is not False, "name": name.strip()}, None


def _parse_state(raw):
    """Converte o conteúdo do arquivo no estado interno, descartando só o que estiver inválido."""
    st = _default_auto()
    if not isinstance(raw, dict):
        raise ValueError("conteúdo não é um objeto")
    if raw.get("mode") in AUTO_MODES:
        st["mode"] = raw["mode"]
    for s in (raw.get("schedules") or [])[:MAX_SCHEDULES]:
        c, _ = _clean_schedule(s, str(s.get("id", ""))[:16] or None if isinstance(s, dict) else None)
        if c and c["id"] not in {x["id"] for x in st["schedules"]}:
            st["schedules"].append(c)
    ids = {s["id"] for s in st["schedules"]}
    st["fired"] = {k: v for k, v in (raw.get("fired") or {}).items() if k in ids and isinstance(v, str)}
    lp = raw.get("loop") if isinstance(raw.get("loop"), dict) else {}
    sec = lp.get("seconds")
    st["loop"]["seconds"] = sec if isinstance(sec, int) and not isinstance(sec, bool) and LOOP_MIN <= sec <= LOOP_MAX else 30
    st["loop"]["positions"] = [t for t in (lp.get("positions") or []) if isinstance(t, str) and TOKEN_RE.match(t)][:MAX_LOOP_POS]
    st["loop"]["running"] = lp.get("running") is True and st["mode"] == "loop" and len(st["loop"]["positions"]) >= 2
    st["loop"]["win_on"] = lp.get("win_on") is True
    for k, dflt in (("win_from", "22:00"), ("win_to", "06:00")):
        v = lp.get(k)
        st["loop"][k] = v if isinstance(v, str) and HHMM.match(v) else dflt
    st["history"] = [h for h in (raw.get("history") or [])
                     if isinstance(h, dict) and isinstance(h.get("ts"), int) and isinstance(h.get("token"), str)][:MAX_HISTORY]
    return st


class Auto:
    """Agenda de posições e loop. Roda aqui (no servidor), então vale com a página fechada.
    Estado em AUTO_FILE (fsync + rename atômico + cópia .bak); se nada for legível, assume 'desligado'."""

    def __init__(self):
        self.lock = threading.Lock()
        self.st = _default_auto()
        self.last_manual = 0.0
        self.loop_idx = 0
        self.loop_next = 0.0
        self.loop_cur = None
        self.loop_err = ""       # só em memória: câmera sem resposta no loop (evita inundar histórico/SD)
        self.attempts = {}       # id -> {"date", "last"}
        self.load()

    # --- persistência
    def load(self):
        for path in (AUTO_FILE, AUTO_FILE + ".bak"):
            try:
                with open(path, encoding="utf-8") as f:
                    st = _parse_state(json.load(f))
            except FileNotFoundError:
                continue
            except (OSError, ValueError, TypeError, AttributeError) as e:
                log(f"auto: {os.path.basename(path)} ilegível ({e})")
                continue
            self.st = st
            if st["loop"]["running"]:
                self.loop_next = time.time() + 5     # dá um respiro após reiniciar
            log(f"auto: carregado de {os.path.basename(path)}: modo={st['mode']} programações={len(st['schedules'])} "
                f"loop={'ligado' if st['loop']['running'] else 'parado'}")
            return
        if os.path.exists(AUTO_FILE) or os.path.exists(AUTO_FILE + ".bak"):
            log("auto: nenhum arquivo legível; começando DESLIGADO")

    def _save(self):
        """Chamar com self.lock. Escreve em arquivo temporário, fsync, guarda o anterior em .bak e troca (rename)."""
        tmp = AUTO_FILE + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.st, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            if os.path.exists(AUTO_FILE):
                try:
                    os.replace(AUTO_FILE, AUTO_FILE + ".bak")
                except OSError:
                    pass
            os.replace(tmp, AUTO_FILE)
            return True
        except OSError as e:
            log(f"auto: não consegui gravar {AUTO_FILE}: {e}")
            return False

    # --- utilidades
    def touch_manual(self):
        self.last_manual = time.time()

    def _paused(self):
        return time.time() - self.last_manual < MANUAL_PAUSE

    def _history(self, token, name, src, ok, err=""):
        self.st["history"].insert(0, {"ts": int(time.time()), "token": token, "name": name, "src": src, "ok": ok, "err": err})
        del self.st["history"][MAX_HISTORY:]

    def _goto(self, token, src):
        """Vai para a posição. Devolve (ok, erro, nome). O nome só é consultado fora do loop (poupa a câmera)."""
        name = token
        try:
            if src != "loop":
                name = next((p["name"] for p in ptz.presets() if p["token"] == token), None) or token
            ptz.goto_preset(token)
            return True, "", name
        except CameraError as e:
            return False, str(e), name

    def _win_ok(self, now):
        lp = self.st["loop"]
        if not lp["win_on"]:
            return True
        cur = now.hour * 60 + now.minute
        f = int(lp["win_from"][:2]) * 60 + int(lp["win_from"][3:])
        t = int(lp["win_to"][:2]) * 60 + int(lp["win_to"][3:])
        return f <= cur < t if f <= t else (cur >= f or cur < t)

    def _mark_passed(self, only=None):
        """Marca como já executado o que passou hoje: criar/editar/ativar uma programação (ou ligar o modo
        agendado) não pode disparar um horário antigo na hora; só vale o que ainda está por vir."""
        now = dt.datetime.now()
        today, dow = now.date().isoformat(), (now.weekday() + 1) % 7
        for s in self.st["schedules"]:
            if only and s["id"] != only:
                continue
            h, m = int(s["time"][:2]), int(s["time"][3:])
            if dow in s["days"] and now >= now.replace(hour=h, minute=m, second=0, microsecond=0):
                self.st["fired"][s["id"]] = today

    # --- estado para a página
    def snapshot(self):
        now = time.time()
        with self.lock:
            lp = dict(self.st["loop"])
            lp["current"] = self.loop_cur
            lp["error"] = self.loop_err
            lp["next_in"] = max(0, int(self.loop_next - now)) if lp["running"] else None
            lp["in_window"] = self._win_ok(dt.datetime.now())
            return {"ok": True, "mode": self.st["mode"], "schedules": [dict(s) for s in self.st["schedules"]],
                    "loop": lp, "history": list(self.st["history"]), "next": self._next_run(), "paused_manual": self._paused(),
                    "now": int(now), "tz": time.localtime().tm_gmtoff}

    def _next_run(self):
        now = dt.datetime.now()
        best = None
        for s in self.st["schedules"]:
            if not s["on"]:
                continue
            h, m = int(s["time"][:2]), int(s["time"][3:])
            for add in range(8):
                d = (now + dt.timedelta(days=add)).replace(hour=h, minute=m, second=0, microsecond=0)
                if d > now and ((d.weekday() + 1) % 7) in s["days"]:
                    if best is None or d < best[0]:
                        best = (d, s)
                    break
        return {"id": best[1]["id"], "token": best[1]["token"], "time": best[1]["time"],
                "in": int((best[0] - now).total_seconds())} if best else None

    # --- comandos (vindos da página)
    def command(self, d):
        """Aplica um comando de forma transacional: se não der para gravar em disco, o estado volta ao que era."""
        a = d.get("action")
        if a == "test":
            tok = d.get("token")
            if not isinstance(tok, str) or not TOKEN_RE.match(tok):
                return 400, "posição inválida"
            self.touch_manual()
            ok, err, name = self._goto(tok, "manual")
            with self.lock:
                self._history(tok, name, "manual", ok, err)
                self._save()
            return (200, None) if ok else (502, err)
        with self.lock:
            backup = copy.deepcopy(self.st)
            rt = (self.loop_idx, self.loop_next, self.loop_cur, self.loop_err)
            code, err = self._apply(a, d)
            if code != 200:
                self.st = backup
                return code, err
            if not self._save():
                self.st = backup
                self.loop_idx, self.loop_next, self.loop_cur, self.loop_err = rt
                return 500, "não consegui gravar no disco; nada foi alterado"
        return 200, None

    def _apply(self, a, d):
        """Muda self.st (chamar com o lock; quem chama desfaz tudo se algo falhar)."""
        if a == "set_mode":
            if d.get("mode") not in AUTO_MODES:
                return 400, "modo inválido"
            self.st["mode"] = d["mode"]
            if d["mode"] != "loop":
                self.st["loop"]["running"] = False
                self.loop_cur, self.loop_err = None, ""
            if d["mode"] == "sched":
                self._mark_passed()
        elif a in ("save_schedule", "toggle_schedule", "delete_schedule"):
            err = self._schedule_cmd(a, d)
            if err:
                return 400, err
        elif a == "loop_config":
            sec, pos = d.get("seconds"), d.get("positions")
            if not isinstance(sec, int) or isinstance(sec, bool) or not LOOP_MIN <= sec <= LOOP_MAX:
                return 400, f"intervalo de {LOOP_MIN} a {LOOP_MAX} segundos"
            if not isinstance(pos, list) or len(pos) > MAX_LOOP_POS or not all(isinstance(t, str) and TOKEN_RE.match(t) for t in pos):
                return 400, "posições inválidas"
            wf, wt = d.get("win_from", "22:00"), d.get("win_to", "06:00")
            if not (isinstance(wf, str) and HHMM.match(wf) and isinstance(wt, str) and HHMM.match(wt)):
                return 400, "período inválido"
            lp = self.st["loop"]
            lp.update(seconds=sec, positions=list(dict.fromkeys(pos)), win_on=d.get("win_on") is True, win_from=wf, win_to=wt)
            if lp["running"] and len(lp["positions"]) < 2:
                lp["running"] = False
            self.loop_idx = 0
        elif a == "loop_toggle":
            lp = self.st["loop"]
            if d.get("running") is True:
                if self.st["mode"] != "loop":
                    return 400, "escolha o modo loop primeiro"
                if len(lp["positions"]) < 2:
                    return 400, "escolha pelo menos 2 posições"
                lp["running"], self.loop_idx, self.loop_next, self.loop_err = True, 0, time.time(), ""
            else:
                lp["running"], self.loop_cur, self.loop_err = False, None, ""
        else:
            return 400, "ação inválida"
        return 200, None

    def _schedule_cmd(self, a, d):
        sch = self.st["schedules"]
        if a == "save_schedule":
            sid = d.get("id")
            if sid is not None and not (isinstance(sid, str) and sid in {s["id"] for s in sch}):
                return "programação não encontrada"
            if sid is None and len(sch) >= MAX_SCHEDULES:
                return f"limite de {MAX_SCHEDULES} programações"
            c, err = _clean_schedule(d, sid)
            if err:
                return err
            if sid is None:
                sch.append(c)
            else:
                old = next(s for s in sch if s["id"] == sid)
                if "on" not in d:
                    c["on"] = old["on"]
                sch[sch.index(old)] = c
                self.st["fired"].pop(sid, None)
            self._mark_passed(c["id"])
            return None
        sid = d.get("id")
        s = next((x for x in sch if x["id"] == sid), None) if isinstance(sid, str) else None
        if not s:
            return "programação não encontrada"
        if a == "toggle_schedule":
            s["on"] = d.get("on") is True
            self.st["fired"].pop(sid, None)
            if s["on"]:
                self._mark_passed(sid)
        else:
            sch.remove(s)
            self.st["fired"].pop(sid, None)
        return None

    # --- laço do servidor
    def run(self):
        while True:
            time.sleep(1)
            try:
                self._tick()
            except Exception as e:
                log(f"auto: erro no laço: {type(e).__name__}: {e}")

    def _tick(self):
        now = dt.datetime.now()
        loop_tok = due = None
        with self.lock:
            mode = self.st["mode"]
            if mode == "sched":
                due = self._due(now)
            elif mode == "loop" and self.st["loop"]["running"]:
                lp = self.st["loop"]
                if not self._win_ok(now):
                    self.loop_next = time.time()          # entrou na janela -> troca na hora
                    self.loop_cur = None
                elif time.time() >= self.loop_next:
                    if self._paused():
                        self.loop_next = self.last_manual + MANUAL_PAUSE
                    else:
                        loop_tok = lp["positions"][self.loop_idx % len(lp["positions"])]
                        self.loop_idx += 1
                        self.loop_next = time.time() + lp["seconds"]
        if due:                                            # fora do lock: fala com a câmera
            self._run_schedule(*due)
        if loop_tok:
            ok, err, name = self._goto(loop_tok, "loop")
            with self.lock:
                if ok:
                    self.loop_cur, self.loop_err = loop_tok, ""      # só em memória: gravar a cada troca desgastaria o SD
                else:
                    first = not self.loop_err                        # só a PRIMEIRA falha da sequência vai ao histórico/disco
                    self.loop_err = err
                    if first:
                        self._history(loop_tok, name, "loop", False, err + " (o loop segue tentando)")
                        self._save()

    def _due(self, now):
        """Próxima execução pendente: (programação, data da ocorrência, horário dela). Olha hoje e ontem,
        para o retry de uma programação das 23:58 continuar depois da meia-noite."""
        for back in (0, 1):
            base = now - dt.timedelta(days=back)
            day, dow = base.date().isoformat(), (base.weekday() + 1) % 7
            for s in self.st["schedules"]:
                if not s["on"] or dow not in s["days"] or self.st["fired"].get(s["id"]) == day:
                    continue
                at_ = base.replace(hour=int(s["time"][:2]), minute=int(s["time"][3:]), second=0, microsecond=0)
                if not 0 <= (now - at_).total_seconds() <= RETRY_WINDOW or self._paused():
                    continue
                at = self.attempts.get(s["id"])
                if at and at["date"] == day and time.time() - at["last"] < RETRY_EVERY:
                    continue
                return dict(s), day, at_
        return None

    def _run_schedule(self, s, day, at_):
        ok, err, name = self._goto(s["token"], "sched")
        with self.lock:
            cur = next((x for x in self.st["schedules"] if x["id"] == s["id"]), None)
            if cur is None:                                  # apagada enquanto falávamos com a câmera
                return
            self.attempts[s["id"]] = {"date": day, "last": time.time()}
            expired = (dt.datetime.now() - at_).total_seconds() + RETRY_EVERY > RETRY_WINDOW
            if ok:
                self.st["fired"][s["id"]] = day
                self.loop_cur = None
                self._history(s["token"], name, "sched", True)
                self._save()
                self.attempts.pop(s["id"], None)
            elif expired:
                self.st["fired"][s["id"]] = day
                self._history(s["token"], name, "sched", False, f"{err} (tentou por {RETRY_WINDOW // 60} min)")
                self._save()
                self.attempts.pop(s["id"], None)
                log(f"auto: agenda {s['time']} falhou: {err}")


auto = Auto()


# ---------------------------------------------------------------- ao vivo sob demanda
HLS_OUT = [
    "-f", "hls", "-hls_time", "2", "-hls_list_size", "6",
    "-hls_flags", "delete_segments+independent_segments",
    "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4",
    "-hls_segment_filename", f"{LIVE_DIR}/seg%05d.m4s", f"{LIVE_DIR}/index.m3u8",
]


class Live:
    def __init__(self):
        self.lock = threading.Lock()
        self.proc = None
        self.mode = None
        self.last_ping = 0.0
        self.started = 0.0

    def _audio(self):
        return ["-map", "0:a:0?", "-c:a", "aac", "-b:a", "24k", "-ac", "1"] if AUDIO_MODE == "aac" else ["-an"]

    def _cmd(self, mode):
        base = ["nice", "-n", "5", "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                "-rtsp_transport", "tcp", "-timeout", "15000000"]
        if mode == "h265":
            return base + ["-i", RTSP_URL, "-map", "0:v:0", "-c:v", "copy", "-tag:v", "hvc1"] + self._audio() + HLS_OUT
        return base + [
            "-i", SUB_URL, "-map", "0:v:0",
            "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency", "-profile:v", "main",
            "-pix_fmt", "yuv420p", "-r", "12", "-g", "24", "-keyint_min", "24", "-sc_threshold", "0",
            "-b:v", "500k", "-maxrate", "600k", "-bufsize", "1000k", "-threads", "2",
        ] + self._audio() + HLS_OUT

    @staticmethod
    def _clean():
        try:
            for f in os.listdir(LIVE_DIR):
                try:
                    os.remove(os.path.join(LIVE_DIR, f))
                except OSError:
                    pass
        except OSError:
            pass

    def _stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc = None
        self.mode = None
        self._clean()

    def request(self, mode):
        with self.lock:
            now = time.time()
            if mode == "off":
                if self.proc:
                    log("live: desligado pelo usuário")
                self._stop()
                return
            if self.proc and self.proc.poll() is None and self.mode == mode:
                self.last_ping = now
                return
            self._stop()
            log(f"live: iniciando modo {mode}")
            self.proc = subprocess.Popen(self._cmd(mode))
            self.mode, self.last_ping, self.started = mode, now, now

    def status(self):
        with self.lock:
            running = bool(self.proc and self.proc.poll() is None)
            ready = False
            if running:
                try:
                    with open(f"{LIVE_DIR}/index.m3u8", encoding="utf-8") as f:
                        ready = f.read().count(".m4s") >= 2
                except OSError:
                    pass
            return {"mode": self.mode if running else None, "running": running, "ready": ready}

    def watchdog(self):
        while True:
            time.sleep(2)
            with self.lock:
                if self.proc and self.proc.poll() is None and time.time() - self.last_ping > LIVE_IDLE_SECONDS:
                    log("live: ninguém assistindo, desligando para poupar o Pi")
                    self._stop()
                elif self.proc and self.proc.poll() is not None:
                    log(f"live: ffmpeg encerrou sozinho (código {self.proc.returncode})")
                    self.proc = None
                    self.mode = None


live = Live()


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "cam"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, obj=None):
        body = json.dumps(obj).encode() if obj is not None else b""
        self.send_response(code)
        if obj is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _csrf_ok(self):
        if self.headers.get("X-NVR") != "1":
            return False
        origin = self.headers.get("Origin")
        return not (origin and urlparse(origin).netloc != self.headers.get("Host"))

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/health":
            return self._send(200, {"ok": True})
        if not authed(self.headers):
            return self._send(401, {"error": "unauthorized"})
        if path == "/api/cam/live":
            return self._send(200, live.status())
        if path == "/api/cam/status":
            return self._send(200, {"online": camera_online()})
        if path == "/api/cam/auto":
            return self._send(200, auto.snapshot())
        if path == "/api/cam/ptz":
            try:
                return self._send(200, {"ok": True, "presets": ptz.presets()})
            except CameraError as e:
                return self._send(200, {"ok": False, "error": str(e), "presets": []})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        if not self._csrf_ok():
            return self._send(403, {"error": "forbidden"})
        if not authed(self.headers):
            return self._send(401, {"error": "unauthorized"})
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n > 4096:
                raise ValueError
            data = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            return self._send(400, {"error": "bad request"})

        if path == "/api/cam/live":
            mode = data.get("mode")
            if mode not in ("h265", "h264", "off"):
                return self._send(400, {"error": "bad mode"})
            live.request(mode)
            return self._send(200, live.status())

        if path == "/api/cam/ptz":
            return self._ptz(data)
        if path == "/api/cam/auto":
            try:
                code, err = auto.command(data)
            except Exception as e:           # nunca derrubar a conexão sem resposta (o nginx devolveria 502 mudo)
                log(f"auto: erro em {data.get('action')!r}: {type(e).__name__}: {e}")
                code, err = 500, "erro interno ao processar o pedido"
            return self._send(code, auto.snapshot() if code == 200 else {"ok": False, "error": err})
        self._send(404, {"error": "not found"})

    def _ptz(self, d):
        action = d.get("action")
        if action in ("move", "stop", "goto"):
            auto.touch_manual()          # o automático (loop/agenda) espera alguns segundos
        try:
            seq = int(d.get("seq", 0))
            if action == "move":
                ptz.move(d.get("pan", 0), d.get("tilt", 0), d.get("zoom", 0), seq)
            elif action == "stop":
                ptz.stop(seq)
            elif action in ("goto", "delpreset"):
                tok = str(d.get("token", ""))
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,16}", tok):
                    return self._send(400, {"error": "bad token"})
                (ptz.goto_preset if action == "goto" else ptz.remove_preset)(tok)
            elif action == "setpreset":
                name = str(d.get("name", "")).strip()
                if not re.fullmatch(r"[\w .\-áéíóúâêôãõçÁÉÍÓÚÂÊÔÃÕÇ]{1,32}", name):
                    return self._send(400, {"error": "nome inválido (até 32 letras, números, espaço, . - _)"})
                tok = ptz.set_preset(name)
                return self._send(200, {"ok": True, "token": tok})
            else:
                return self._send(400, {"error": "bad action"})
            self._send(200, {"ok": True})
        except (ValueError, TypeError):
            self._send(400, {"error": "bad request"})
        except CameraError as e:
            self._send(502, {"ok": False, "error": str(e)})


def shutdown(*_):
    try:
        with live.lock:
            live._stop()
        if ptz.moving:
            ptz.stop()
    finally:
        os._exit(0)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    threading.Thread(target=ptz.deadman, daemon=True).start()
    threading.Thread(target=live.watchdog, daemon=True).start()
    threading.Thread(target=auto.run, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 9100), Handler).serve_forever()
