#!/usr/bin/env python3
"""Vivo Y93 副屏：生成 status.js 并经无线 ADB 推送到手机本地文件；同时保留本地 HTTP 调试端点。"""
import copy
import datetime
import json
from zoneinfo import ZoneInfo
import os
import queue
import re
import socket
import subprocess
import threading
import time
import urllib.parse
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
CONFIG_FILE = ROOT / "config.json"
CONNECT_SCRIPT = ROOT / "connect.sh"
BEIJING_TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_SLEEP_START = "23:00"
DEFAULT_SLEEP_END = "07:00"

DEFAULT_CONFIG = {
    "services": [
        {"name": "Engram", "host": "127.0.0.1", "port": 7437},
        {"name": "Immich", "host": "127.0.0.1", "port": 2283},
        {"name": "Gitea", "host": "127.0.0.1", "port": 8080},
        {"name": "AgentsView", "host": "100.64.223.123", "port": 8787},
        {"name": "Syncthing", "host": "127.0.0.1", "port": 8384},
        {"name": "Ninja 代理", "check": "ninja"},
    ],
    "thresholds": {
        "mem_pct": 85,
        "disk_pct": 90,
        "battery_pct": 20,
        "balance": 1.0,
        "load_factor": 1.0,
    },
    "event_ttl": {"info": 10, "warn": 20, "critical": 60},
    "publish_interval": 5,
    "phone_poll_interval": 2,
}

LEVELS = ("info", "warn", "critical")
LEVEL_RANK = {"info": 1, "warn": 2, "critical": 3}
TITLE_MAX = 60
BODY_MAX = 200
TTL_MIN = 1
TTL_MAX = 3600

_config_lock = threading.Lock()
_config_state = {"loaded": False, "mtime": None, "config": None}

_connect_queue = queue.Queue()
_connect_worker_lock = threading.Lock()
_connect_worker_started = False

_scene_lock = threading.Lock()
_scene = {
    "type": "dashboard",
    "level": None,
    "title": None,
    "body": None,
    "ts": None,
    "expires_at": None,
}
_wake_event = threading.Event()


def _now():
    """当前 epoch 秒；测试可替换以注入时钟。"""
    return time.time()


def _local_now():
    return datetime.datetime.fromtimestamp(_now())


def in_sleep_window(now=None):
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
        sh, sm, eh, em = 23, 0,7, 0
    dt = _local_now() if now is None else datetime.datetime.fromtimestamp(now)
    cur = dt.hour * 60 + dt.minute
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
    now = datetime.datetime.fromtimestamp(_now(), BEIJING_TZ)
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


def _normalize_config(raw):
    """把用户配置合并到内置默认；类型不对的字段回退默认。"""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if not isinstance(raw, dict):
        return cfg
    services = raw.get("services")
    if isinstance(services, list) and services:
        clean = []
        ok = True
        for item in services:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                ok = False
                break
            if item.get("check") == "ninja":
                clean.append({"name": item["name"], "check": "ninja"})
            elif isinstance(item.get("host"), str) and isinstance(item.get("port"), int) and not isinstance(item.get("port"), bool):
                clean.append({"name": item["name"], "host": item["host"], "port": item["port"]})
            else:
                ok = False
                break
        if ok:
            cfg["services"] = clean
    thresholds = raw.get("thresholds")
    if isinstance(thresholds, dict):
        for key in cfg["thresholds"]:
            val = thresholds.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                cfg["thresholds"][key] = val
    ttl = raw.get("event_ttl")
    if isinstance(ttl, dict):
        for key in LEVELS:
            val = ttl.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val == val:
                cfg["event_ttl"][key] = max(TTL_MIN, min(TTL_MAX, val))
    for key in ("publish_interval", "phone_poll_interval"):
        val = raw.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
            cfg[key] = val
    return cfg


def get_config():
    """按 mtime 热重载 config.json；坏 JSON 记一次日志并沿用上一份有效配置。"""
    with _config_lock:
        try:
            mtime = CONFIG_FILE.stat().st_mtime_ns
        except OSError:
            mtime = None
        if _config_state["loaded"] and mtime == _config_state["mtime"]:
            return _config_state["config"]
        if mtime is None:
            if _config_state["config"] is None:
                _config_state["config"] = copy.deepcopy(DEFAULT_CONFIG)
            _config_state["loaded"] = True
            _config_state["mtime"] = None
            return _config_state["config"]
        try:
            raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            cfg = _normalize_config(raw)
        except Exception as e:
            print(f"config.json 读取失败（沿用上一份有效配置）：{e}", flush=True)
            if _config_state["config"] is None:
                _config_state["config"] = copy.deepcopy(DEFAULT_CONFIG)
            cfg = _config_state["config"]
        _config_state["loaded"] = True
        _config_state["mtime"] = mtime
        _config_state["config"] = cfg
        return cfg


def public_config():
    cfg = get_config()
    return {
        "thresholds": copy.deepcopy(cfg["thresholds"]),
        "phone_poll_interval": cfg["phone_poll_interval"],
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


def probe_service(svc):
    if svc.get("check") == "ninja":
        return ninja_ok()
    return port_open(svc.get("host", "127.0.0.1"), int(svc.get("port", 0)))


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
    now = _now()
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
        _balance_cache["ts"] = _now()
        _balance_cache["data"] = data
    return data


def deepseek_usage():
    now = _now()
    with _usage_lock:
        cached = _usage_cache["data"]
        if cached is not None and now - _usage_cache["ts"] < USAGE_TTL:
            return cached
    tz = datetime.datetime.now().astimezone().tzinfo
    today = datetime.datetime.fromtimestamp(now, tz).date()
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
        _usage_cache["ts"] = _now()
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
    cfg = get_config()
    return {
        "ts": int(_now()),
        "time": _now(),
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
            {"name": svc.get("name", ""), "ok": probe_service(svc)}
            for svc in cfg["services"]
        ],
    }


def status(fresh=False):
    now = _now()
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
    tmp.parent.mkdir(parents=True, exist_ok=True)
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


def call_connect(action):
    """调用 connect.sh 的 --wake / --sleep；失败只记日志。"""
    try:
        r = subprocess.run(
            [str(CONNECT_SCRIPT), action],
            capture_output=True, text=True, timeout=10,
        )
        if r.returncode != 0:
            print(f"connect.sh {action} 失败（退出码 {r.returncode}）：{(r.stderr or '').strip()[:200]}", flush=True)
    except Exception as e:
        print(f"connect.sh {action} 调用失败：{e}", flush=True)


def _connect_worker():
    while True:
        action = _connect_queue.get()
        try:
            call_connect(action)
        finally:
            _connect_queue.task_done()


def _spawn_connect(action):
    """串行排队执行 connect.sh，保证 --sleep / --wake 按事件顺序生效。"""
    global _connect_worker_started
    _connect_queue.put(action)
    with _connect_worker_lock:
        if not _connect_worker_started:
            _connect_worker_started = True
            threading.Thread(target=_connect_worker, daemon=True).start()


def _dashboard_scene():
    return {
        "type": "dashboard",
        "level": None,
        "title": None,
        "body": None,
        "ts": None,
        "expires_at": None,
    }


def _scene_copy(scene):
    return {k: scene.get(k) for k in ("type", "level", "title", "body", "ts", "expires_at")}


def _sleep_if_critical(scene, now=None):
    if scene.get("type") == "notice" and scene.get("level") == "critical" and in_sleep_window(now):
        _spawn_connect("--sleep")


def reconcile_scene(now=None):
    """惰性判断过期。返回 (当前场景副本, 刚过期的旧场景或 None)。"""
    global _scene
    now = _now() if now is None else now
    ended = None
    with _scene_lock:
        if _scene["type"] == "notice" and _scene.get("expires_at") is not None and _scene["expires_at"] <= now:
            ended = _scene.copy()
            _scene = _dashboard_scene()
        scene = _scene.copy()
    if ended is not None:
        _sleep_if_critical(ended, now)
    return scene, ended


def read_scene_and_sync():
    scene, ended = reconcile_scene()
    if ended is not None:
        try:
            publish_now(fresh=False, async_push=True)
        except Exception as e:
            print("publish error:", e, flush=True)
        _wake_event.set()
    return _scene_copy(scene)


def clear_scene():
    global _scene
    with _scene_lock:
        old = _scene.copy()
        _scene = _dashboard_scene()
        scene = _scene.copy()
    _sleep_if_critical(old)
    publish_now(fresh=False, async_push=True)
    _wake_event.set()
    return _scene_copy(scene)


def parse_event_payload(payload):
    if not isinstance(payload, dict):
        raise ValueError("请求体必须是 JSON 对象")
    level = payload.get("level")
    if level not in LEVELS:
        raise ValueError("level 必须是 info、warn 或 critical")
    title = payload.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("title 必填且不能为空")
    title = title.strip()[:TITLE_MAX]
    body = payload.get("body")
    if body is None:
        body = ""
    elif not isinstance(body, str):
        raise ValueError("body 必须是字符串")
    body = body[:BODY_MAX]
    ttl = payload.get("ttl")
    if ttl is not None:
        if isinstance(ttl, bool) or not isinstance(ttl, (int, float)):
            raise ValueError("ttl 必须是数字")
        ttl = max(TTL_MIN, min(TTL_MAX, ttl))
    return level, title, body, ttl


def post_event(payload):
    global _scene
    level, title, body, ttl = parse_event_payload(payload)
    now = _now()
    reconcile_scene(now)
    sleeping = in_sleep_window(now)
    if sleeping and level != "critical":
        return _scene_copy(reconcile_scene(now)[0])
    cfg = get_config()
    if ttl is None:
        ttl = cfg["event_ttl"].get(level, DEFAULT_CONFIG["event_ttl"][level])
    with _scene_lock:
        cur = _scene
        if cur["type"] == "notice" and LEVEL_RANK[level] < LEVEL_RANK.get(str(cur.get("level") or ""), 0):
            return _scene_copy(cur)
        _scene = {
            "type": "notice",
            "level": level,
            "title": title,
            "body": body,
            "ts": int(now),
            "expires_at": now + ttl,
        }
        scene = _scene.copy()
    if level == "critical" and sleeping:
        _spawn_connect("--wake")
    publish_now(fresh=False, async_push=True)
    _wake_event.set()
    return _scene_copy(scene)


def publish_now(fresh=False, async_push=False):
    scene, _ended = reconcile_scene()
    data = dict(status(fresh=fresh))
    data["scene"] = _scene_copy(scene)
    data["config"] = public_config()
    write_status_js(data)
    serial = get_serial()
    if serial:
        if async_push:
            threading.Thread(target=push_status, args=(serial,), daemon=True).start()
        else:
            push_status(serial)


def full_status(fresh=False):
    scene, _ended = reconcile_scene()
    data = dict(status(fresh=fresh))
    data["scene"] = _scene_copy(scene)
    data["config"] = public_config()
    return data


def publish_loop():
    while True:
        changed = False
        try:
            scene, ended = reconcile_scene()
            changed = ended is not None
            sleeping = in_sleep_window()
            active = scene["type"] == "notice"
            if not sleeping or active or changed:
                publish_now(fresh=not sleeping, async_push=False)
        except Exception as e:
            print("publish error:", e, flush=True)
        cfg = get_config()
        timeout = float(cfg.get("publish_interval", PUBLISH_INTERVAL))
        with _scene_lock:
            scene_now = _scene.copy()
        if scene_now["type"] == "notice" and scene_now.get("expires_at") is not None:
            remaining = scene_now["expires_at"] - _now()
            timeout = min(timeout, max(0.05, remaining))
        _wake_event.wait(max(0.05, timeout))
        _wake_event.clear()


class Handler(BaseHTTPRequestHandler):
    def _send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("Content-Length 非法")
        raw = self.rfile.read(length) if length > 0 else b""
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            raise ValueError("请求体不是合法 JSON")

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path in ("/", "/index.html"):
            body = (ROOT / "index.html").read_bytes()
            ctype = "text/html; charset=utf-8"
        elif path.startswith("/api/status"):
            body = json.dumps(full_status(), ensure_ascii=False).encode("utf-8")
            ctype = "application/json; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        elif path == "/api/scene":
            self._send_json(200, read_scene_and_sync())
            return
        elif path.startswith("/status.js"):
            body = STATUS_LOCAL.read_bytes() if STATUS_LOCAL.exists() else b""
            ctype = "application/javascript; charset=utf-8"
        elif path == "/favicon.ico":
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

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/api/event":
            try:
                payload = self._read_json_body()
                scene = post_event(payload)
            except ValueError as e:
                self._send_json(400, {"error": str(e)})
                return
            except Exception as e:
                print("event error:", e, flush=True)
                self._send_json(500, {"error": "服务内部错误"})
                return
            self._send_json(200, scene)
            return
        if path == "/api/clear":
            try:
                scene = clear_scene()
            except Exception as e:
                print("clear error:", e, flush=True)
                self._send_json(500, {"error": "服务内部错误"})
                return
            self._send_json(200, scene)
            return
        self._send_json(404, {"error": "not found"})

    def log_message(self, format, *args):
        pass


def _reset_for_tests(now=None):
    """仅供测试：重置内存状态与时钟注入。"""
    global _scene
    with _scene_lock:
        _scene = _dashboard_scene()
    with _config_lock:
        _config_state["loaded"] = False
        _config_state["mtime"] = None
        _config_state["config"] = None
    with _lock:
        _cache["ts"] = 0.0
        _cache["data"] = None
    _wake_event.clear()
    while True:
        try:
            _connect_queue.get_nowait()
            _connect_queue.task_done()
        except queue.Empty:
            break
    if now is not None:
        globals()["_now"] = lambda: now


if __name__ == "__main__":
    threading.Thread(target=publish_loop, daemon=True).start()
    ThreadingHTTPServer.allow_reuse_address = True
    print(f"vivo-y93 dashboard publisher on http://{HOST}:{PORT}", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
