#!/usr/bin/env python3
"""Vivo Y93 副屏：生成 status.js 并经无线 ADB 推送到手机本地文件；同时保留本地 HTTP 调试端点。"""
import datetime
import json
from zoneinfo import ZoneInfo
import os
import re
import socket
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"
PORT = int(os.environ.get("DASH_PORT", "8090"))
ADB = str(Path.home() / ".local/bin/adb")
PHONE_FILE = ROOT / "phone.device"
STATUS_LOCAL = ROOT / "status.js"
REMOTE_DIR = "/sdcard/Android/data/mark.via/files/y93"
REMOTE_STATUS = REMOTE_DIR + "/status.js"
PUBLISH_INTERVAL = 5.0
SLEEP_CONF = ROOT / "sleep.conf"
HOLIDAYS_FILE = ROOT / "holidays.txt"
BEIJING_TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_SLEEP_START = "23:00"
DEFAULT_SLEEP_END = "07:00"


def in_sleep_window():
    start, end = DEFAULT_SLEEP_START, DEFAULT_SLEEP_END
    try:
        for line in SLEEP_CONF.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("Y93_SLEEP_START="):
                start = line.split("=", 1)[1].strip().strip("\"'")
            elif line.startswith("Y93_SLEEP_END="):
                end = line.split("=", 1)[1].strip().strip("\"'")
    except OSError:
        pass
    try:
        sh, sm = (int(x) for x in start.split(":"))
        eh, em = (int(x) for x in end.split(":"))
    except ValueError:
        sh, sm, eh, em = 23, 0, 7, 0
    cur = datetime.datetime.now().hour * 60 + datetime.datetime.now().minute
    s, e = sh * 60 + sm, eh * 60 + em
    if s <= e:
        return s <= cur < e
    return cur >= s or cur < e
def load_holidays():
    try:
        return {line.strip() for line in HOLIDAYS_FILE.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.strip().startswith("#")}
    except OSError:
        return set()


def deepseek_peak_now():
    """DeepSeek 峰谷：北京时间工作日（周一至周五，非中国法定节假日）09:00-12:00、14:00-18:00 高峰，其余空闲。"""
    now = datetime.datetime.now(BEIJING_TZ)
    is_holiday = now.date().isoformat() in load_holidays()
    weekday = now.weekday() < 5
    minutes = now.hour * 60 + now.minute
    in_window = (9 * 60 <= minutes < 12 * 60) or (14 * 60 <= minutes < 18 * 60)
    is_peak = weekday and not is_holiday and in_window
    return {
        "is_peak": is_peak,
        "label": "高峰" if is_peak else "空闲",
        "beijing_time": now.strftime("%Y-%m-%d %H:%M"),
        "holiday": is_holiday,
    }

AUTH_FILE = Path.home() / ".pi/agent/auth.json"
SESSIONS_DIR = Path.home() / ".pi/agent/sessions"
BALANCE_TTL = 300.0
USAGE_TTL = 30.0
_lock = threading.Lock()
_cache = {"ts": 0.0, "data": None}
_balance_lock = threading.Lock()
_balance_cache = {"ts": 0.0, "data": None}
_usage_lock = threading.Lock()
_usage_cache = {"ts": 0.0, "data": None}

SERVICES = [
    ("Engram", "127.0.0.1", 7437),
    ("Immich", "127.0.0.1", 2283),
    ("Gitea", "127.0.0.1", 8080),
    ("AgentsView", "100.64.223.123", 8787),
    ("Syncthing", "127.0.0.1", 8384),
    ("Ninja 代理", "ninja", 0),
]


def fmt_duration(sec):
    sec = int(sec)
    days, sec = divmod(sec, 86400)
    hours, sec = divmod(sec, 3600)
    mins = sec // 60
    parts = []
    if days:
        parts.append(f"{days}天")
    if hours or days:
        parts.append(f"{hours}小时")
    parts.append(f"{mins}分")
    return " ".join(parts)


def read_mem():
    info = {}
    with open("/proc/meminfo", "r", encoding="utf-8") as f:
        for line in f:
            parts = line.split()
            if len(parts) >= 2:
                info[parts[0].rstrip(":")] = int(parts[1]) * 1024
    total = info.get("MemTotal", 0)
    avail = info.get("MemAvailable", info.get("MemFree", 0))
    used = max(0, total - avail)
    return {
        "pct": round(used * 100 / total) if total else 0,
        "used_gb": round(used / 1024**3, 1),
        "total_gb": round(total / 1024**3, 1),
    }


def read_disk():
    st = os.statvfs("/")
    total = st.f_frsize * st.f_blocks
    free = st.f_frsize * st.f_bavail
    return {
        "pct": round((total - free) * 100 / total) if total else 0,
        "free_gb": round(free / 1024**3, 0),
        "total_gb": round(total / 1024**3, 0),
    }


def port_open(host, port, timeout=0.3):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def ninja_ok():
    for port in (9190, 19190):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/kernel/status", timeout=0.4) as resp:
                body = resp.read(4096)
            return b'"running":true' in body or b'"running": true' in body
        except Exception:
            continue
    return port_open("127.0.0.1", 7897, timeout=0.3)


def service_ok(name, host, port):
    if host == "ninja":
        return ninja_ok()
    return port_open(host, port)


def get_serial():
    try:
        s = PHONE_FILE.read_text(encoding="utf-8").strip()
        if s:
            return s
    except OSError:
        pass
    return ""


def adb_devices():
    try:
        out = subprocess.run([ADB, "devices"], capture_output=True, text=True, timeout=3).stdout
    except Exception:
        return []
    devs = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            devs.append(parts[0])
    return devs


def read_phone(serial):
    if not serial:
        return None
    try:
        out = subprocess.run(
            [ADB, "-s", serial, "shell", "dumpsys battery"],
            capture_output=True, text=True, timeout=3,
        ).stdout
    except Exception:
        return None
    if "level:" not in out:
        return None
    vals = {}
    for line in out.splitlines():
        m = re.match(r"\s*(\w[\w ]*?):\s*(.+?)\s*$", line)
        if m:
            vals[m.group(1).strip()] = m.group(2)
    status_map = {"1": "未知", "2": "充电中", "3": "放电中", "4": "未充电", "5": "已充满"}
    try:
        temp = int(vals.get("temperature", "0")) / 10.0
    except ValueError:
        temp = 0.0
    try:
        level = int(vals.get("level", "0"))
    except ValueError:
        level = 0
    return {
        "level": level,
        "temp_c": round(temp, 1),
        "status_text": status_map.get(vals.get("status", ""), ""),
        "usb": vals.get("USB powered", "") == "true",
        "ac": vals.get("AC powered", "") == "true",
    }


def read_deepseek_key():
    try:
        auth = json.loads(AUTH_FILE.read_text(encoding="utf-8"))
        ds = auth.get("deepseek") or {}
        key = ds.get("key") or ""
        return key if isinstance(key, str) else ""
    except Exception:
        return ""


def deepseek_balance():
    now = time.time()
    with _balance_lock:
        cached = _balance_cache["data"]
        if cached is not None and now - _balance_cache["ts"] < (BALANCE_TTL if cached.get("ok") else 60.0):
            return cached
    key = read_deepseek_key()
    data = {"ok": False}
    if key:
        try:
            req = urllib.request.Request(
                "https://api.deepseek.com/user/balance",
                headers={"Authorization": "Bearer " + key},
            )
            with urllib.request.urlopen(req, timeout=6) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            infos = payload.get("balance_infos") or []
            info = next((x for x in infos if x.get("currency") == "CNY"), infos[0] if infos else {})
            data = {
                "ok": True,
                "available": bool(payload.get("is_available")),
                "currency": info.get("currency", ""),
                "total": float(info.get("total_balance", 0) or 0),
                "granted": float(info.get("granted_balance", 0) or 0),
                "topped_up": float(info.get("topped_up_balance", 0) or 0),
            }
        except Exception as e:
            data = {"ok": False, "error": str(e)[:120]}
    with _balance_lock:
        _balance_cache["ts"] = time.time()
        _balance_cache["data"] = data
    return data


def deepseek_usage():
    now = time.time()
    with _usage_lock:
        cached = _usage_cache["data"]
        if cached is not None and now - _usage_cache["ts"] < USAGE_TTL:
            return cached
    tz = datetime.datetime.now().astimezone().tzinfo
    today = datetime.datetime.now(tz).date()
    day_start = datetime.datetime.combine(today, datetime.time.min, tzinfo=tz).timestamp()
    calls = inp = out = cache_read = total_tokens = 0
    cost = 0.0
    seen = set()
    if SESSIONS_DIR.exists():
        for f in SESSIONS_DIR.rglob("session.jsonl"):
            try:
                if f.stat().st_mtime < day_start:
                    continue
                fh = f.open("r", encoding="utf-8", errors="ignore")
            except OSError:
                continue
            with fh:
                for line in fh:
                    if '"usage"' not in line:
                        continue
                    try:
                        o = json.loads(line)
                    except Exception:
                        continue
                    m = o.get("message") or {}
                    u = m.get("usage")
                    if not isinstance(u, dict):
                        continue
                    prov = m.get("provider") or ""
                    model = str(m.get("model") or "")
                    if prov != "deepseek" and not (not prov and model.startswith("deepseek")):
                        continue
                    ts = o.get("timestamp")
                    try:
                        dt = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(tz)
                    except Exception:
                        mt = m.get("timestamp")
                        if not mt:
                            continue
                        try:
                            dt = datetime.datetime.fromtimestamp(mt / 1000, tz)
                        except Exception:
                            continue
                    if dt.date() != today:
                        continue
                    rid = o.get("id")
                    if rid:
                        if rid in seen:
                            continue
                        seen.add(rid)
                    calls += 1
                    inp += int(u.get("input") or 0)
                    out += int(u.get("output") or 0)
                    cache_read += int(u.get("cacheRead") or 0)
                    total_tokens += int(u.get("totalTokens") or 0)
                    cost += float((u.get("cost") or {}).get("total") or 0)
    data = {
        "ok": True,
        "date": today.isoformat(),
        "calls": calls,
        "input": inp,
        "output": out,
        "cache_read": cache_read,
        "total_tokens": total_tokens,
        "cost": round(cost, 4),
    }
    with _usage_lock:
        _usage_cache["ts"] = time.time()
        _usage_cache["data"] = data
    return data


def pi_sessions():
    interactive = 0
    feishu = 0
    for d in Path("/proc").iterdir():
        if not d.name.isdigit():
            continue
        try:
            if (d / "comm").read_text(encoding="utf-8").strip() != "pi":
                continue
            env = (d / "environ").read_bytes().split(b"\0")
            if any(e.startswith(b"PI_FEISHU_DAEMON=") for e in env):
                feishu += 1
            else:
                interactive += 1
        except OSError:
            continue
    return {"interactive": interactive, "feishu": feishu, "total": interactive + feishu}


def build_status():
    uptime = 0.0
    try:
        uptime = float(Path("/proc/uptime").read_text().split()[0])
    except OSError:
        pass
    try:
        load = list(os.getloadavg())
    except OSError:
        load = [0.0, 0.0, 0.0]
    serial = get_serial()
    if not serial:
        devs = adb_devices()
        serial = devs[0] if devs else ""
    return {
        "ts": int(time.time()),
        "time": time.time(),
        "host": socket.gethostname(),
        "load": [round(x, 2) for x in load],
        "uptime_text": fmt_duration(uptime),
        "mem": read_mem(),
        "disk": read_disk(),
        "phone": read_phone(serial),
        "deepseek": {"balance": deepseek_balance(), "usage": deepseek_usage()},
        "deepseek_peak": deepseek_peak_now(),
        "cpu_count": os.cpu_count() or 1,
        "pi_sessions": pi_sessions(),
        "services": [
            {"name": name, "ok": service_ok(name, host, port)}
            for name, host, port in SERVICES
        ],
    }


def status(fresh=False):
    now = time.time()
    with _lock:
        if not fresh and _cache["data"] is not None and now - _cache["ts"] < 2.0:
            return _cache["data"]
        data = build_status()
        _cache["ts"] = now
        _cache["data"] = data
        return data


def write_status_js(data):
    js = "window.DASH_STATUS = " + json.dumps(data, ensure_ascii=False) + ";\n"
    js += "if (window.onDashStatus) { window.onDashStatus(window.DASH_STATUS); }\n"
    tmp = STATUS_LOCAL.with_suffix(".js.tmp")
    tmp.write_text(js, encoding="utf-8")
    os.replace(tmp, STATUS_LOCAL)


def push_status(serial):
    if not serial:
        return False
    try:
        r = subprocess.run(
            [ADB, "-s", serial, "push", str(STATUS_LOCAL), REMOTE_STATUS],
            capture_output=True, text=True, timeout=8,
        )
        if r.returncode == 0:
            return True
        subprocess.run(
            [ADB, "-s", serial, "shell", "mkdir", "-p", REMOTE_DIR],
            capture_output=True, text=True, timeout=4,
        )
        r = subprocess.run(
            [ADB, "-s", serial, "push", str(STATUS_LOCAL), REMOTE_STATUS],
            capture_output=True, text=True, timeout=8,
        )
        return r.returncode == 0
    except Exception:
        return False


def publish_loop():
    while True:
        started = time.time()
        if in_sleep_window():
            elapsed = time.time() - started
            time.sleep(max(1.0, PUBLISH_INTERVAL - elapsed))
            continue
        try:
            data = status(fresh=True)
            write_status_js(data)
            serial = get_serial()
            if serial:
                push_status(serial)
        except Exception as e:
            print("publish error:", e, flush=True)
        elapsed = time.time() - started
        time.sleep(max(1.0, PUBLISH_INTERVAL - elapsed))


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in ("/", "/index.html"):
            body = (ROOT / "index.html").read_bytes()
            ctype = "text/html; charset=utf-8"
        elif self.path.startswith("/api/status"):
            body = json.dumps(status(), ensure_ascii=False).encode("utf-8")
            ctype = "application/json; charset=utf-8"
        elif self.path.startswith("/status.js"):
            body = STATUS_LOCAL.read_bytes() if STATUS_LOCAL.exists() else b""
            ctype = "application/javascript; charset=utf-8"
        elif self.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    threading.Thread(target=publish_loop, daemon=True).start()
    ThreadingHTTPServer.allow_reuse_address = True
    print(f"vivo-y93 dashboard publisher on http://{HOST}:{PORT}", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
