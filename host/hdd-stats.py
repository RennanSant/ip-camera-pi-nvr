#!/usr/bin/env python3
"""Coleta temperatura/saúde (SMART) e espaço do HDD e grava /run/camera-nvr/hdd.json.

Roda como root, acionado por camera-nvr-hdd-stats.timer (a cada 60 s). O container
controller lê o JSON em modo somente leitura. O SMART funciona mesmo com o HDD
desmontado (o dispositivo continua presente), então a temperatura aparece sempre.
"""
import json
import os
import shlex
import subprocess
import time

CONF = "/etc/camera-nvr.conf"        # gerado pelo install-host.sh a partir do .env
OUT = "/run/camera-nvr/hdd.json"
SMARTCTL = "/usr/sbin/smartctl"
SAVED_SRC = "/var/lib/camera-nvr/hdd-source"   # último dispositivo visto montado (SMART com o disco desmontado)


def load_conf():
    """Lê o KEY=VALUE do arquivo de configuração (sem executar nada)."""
    conf = {}
    try:
        with open(CONF, encoding="utf-8") as f:
            for line in f:
                k, sep, v = line.rstrip("\n").partition("=")
                if sep and k.isidentifier():
                    conf[k] = shlex.split(v)[0] if v else ""
    except (OSError, ValueError):
        pass
    return conf


CFG = load_conf()
UUID = CFG.get("HDD_UUID", "")
MP = CFG.get("MOUNT_POINT", "")
REC = CFG.get("REC_DIR", "")
APP = CFG.get("APP", "")


def run(cmd, timeout=25):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def parent_disk(part):
    pk = run(["lsblk", "-no", "PKNAME", part]).strip().splitlines()
    return "/dev/" + pk[0].strip() if pk and pk[0].strip() else None


SMART_FIELDS = ("temp_c", "health", "health_detail", "power_on_hours", "reallocated", "pending", "model")


def in_standby(j):
    """smartctl -n standby não toca num disco parado: avisa nas mensagens (e sai com status 2)."""
    msgs = (j.get("smartctl") or {}).get("messages") or []
    return any("STANDBY" in str(m.get("string", "")).upper() for m in msgs if isinstance(m, dict))


def last_reading():
    """Última leitura gravada (para reaproveitar quando o disco está parado)."""
    try:
        with open(OUT, encoding="utf-8") as f:
            prev = json.load(f)
        return {k: prev[k] for k in SMART_FIELDS if k in prev}
    except (OSError, ValueError, TypeError):
        return {}


def smart(dev):
    info = {"temp_c": None, "health": "unknown", "health_detail": "", "power_on_hours": None,
            "reallocated": None, "pending": None, "model": None, "standby": False}
    # -n standby: NÃO acorda o disco parado (sem isso, cada coleta religava o motor e anulava o spin-down)
    raw = run([SMARTCTL, "-j", "-n", "standby", "-H", "-A", "-i", "-d", "sat", dev])
    try:
        j = json.loads(raw)
    except ValueError:
        info["health_detail"] = "SMART indisponível (ponte USB não repassa?)"
        return info
    if in_standby(j):
        info.update(last_reading())          # mantém temperatura/saúde da última leitura
        info["standby"] = True
        if not info.get("health_detail"):
            info["health_detail"] = "Disco em repouso (motor parado); ainda sem leitura anterior"
        return info
    info["model"] = j.get("model_name")
    info["power_on_hours"] = (j.get("power_on_time") or {}).get("hours")
    info["temp_c"] = (j.get("temperature") or {}).get("current")
    attrs = {a["id"]: a for a in (j.get("ata_smart_attributes") or {}).get("table", [])}
    if info["temp_c"] is None and 194 in attrs:
        info["temp_c"] = attrs[194]["raw"]["value"] & 0xFF
    if 5 in attrs:
        info["reallocated"] = attrs[5]["raw"]["value"]
    if 197 in attrs:
        info["pending"] = attrs[197]["raw"]["value"]

    passed = (j.get("smart_status") or {}).get("passed")
    failing_attr = any(a.get("thresh", 0) > 0 and a.get("value", 255) <= a["thresh"] for a in attrs.values())
    bad_sectors = (info["reallocated"] or 0) > 0 or (info["pending"] or 0) > 0
    if passed is False or failing_attr:
        info["health"], info["health_detail"] = "failing", "SMART reporta falha: faça backup e troque o disco"
    elif bad_sectors:
        info["health"] = "warning"
        info["health_detail"] = f"Setores ruins: realocados={info['reallocated']}, pendentes={info['pending']}"
    else:
        info["health"], info["health_detail"] = "ok", "Sem setores ruins"
    return info


def space():
    try:
        if not os.path.ismount(MP):
            return {"mounted": False}
        st = os.statvfs(MP)
        total = st.f_blocks * st.f_frsize
        used = (st.f_blocks - st.f_bfree) * st.f_frsize
        free = st.f_bavail * st.f_frsize
        videos, count = 0, 0
        try:
            with os.scandir(REC) as it:
                for e in it:
                    if e.name.endswith(".mp4") and e.is_file():
                        videos += e.stat().st_size
                        count += 1
        except OSError:
            pass
        return {"mounted": True, "total": total, "used": used, "free": free,
                "videos": videos, "video_files": count}
    except OSError:
        return {"mounted": False}


def find_partition():
    """Partição do disco: pelo UUID do .env; senão pelo que está montado agora; senão pelo último visto."""
    if UUID:
        part = os.path.realpath(f"/dev/disk/by-uuid/{UUID}")
        if os.path.exists(part):
            return part
    if MP and os.path.ismount(MP):
        src = run(["findmnt", "-no", "SOURCE", MP]).strip()
        if src.startswith("/dev/") and os.path.exists(src):
            try:
                os.makedirs(os.path.dirname(SAVED_SRC), exist_ok=True)
                with open(SAVED_SRC, "w", encoding="utf-8") as f:
                    f.write(src)
            except OSError:
                pass
            return src
    try:
        with open(SAVED_SRC, encoding="utf-8") as f:
            src = f.read().strip()
        if src.startswith("/dev/") and os.path.exists(src):
            return src
    except OSError:
        pass
    return None


def storage_mode():
    try:
        with open(os.path.join(APP, "control", "config.json"), encoding="utf-8") as f:
            return json.load(f).get("mode", "hdd")
    except (OSError, ValueError):
        return "hdd"


def main():
    if not MP or not REC or storage_mode() != "hdd":
        return          # modos flash/folder: o próprio controller mede o espaço; nada de SMART
    out = {"ts": int(time.time()), "present": False}
    part = find_partition()
    if part:
        dev = parent_disk(part)
        if dev:
            out["present"] = True
            out["device"] = dev
            out.update(smart(dev))
    out["space"] = space()
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f)
    os.replace(tmp, OUT)


if __name__ == "__main__":
    main()
