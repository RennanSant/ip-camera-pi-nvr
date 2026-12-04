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
import hashlib
import json
import os
import re
import secrets
import signal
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
            if n > 1024:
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
        self._send(404, {"error": "not found"})

    def _ptz(self, d):
        action = d.get("action")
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
    ThreadingHTTPServer(("0.0.0.0", 9100), Handler).serve_forever()
