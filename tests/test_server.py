import copy
import datetime
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import importlib.util
_spec = importlib.util.spec_from_file_location("y93_server", ROOT / "server.py")
server = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(server)

DAY_NOON = datetime.datetime(2026, 1, 5, 12, 0, 0).timestamp()
SLEEP_TIME = datetime.datetime(2026, 1, 5, 23, 30, 0).timestamp()
ORIGINAL_NOW = server._now


class ServerContract(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.saved = {}
        attrs = [
            "STATUS_LOCAL", "CONFIG_FILE", "SLEEP_CONF", "HOLIDAYS_FILE",
            "CONNECT_SCRIPT", "PHONE_FILE", "get_serial", "port_open",
            "ninja_ok", "read_mem", "read_disk", "deepseek_balance",
            "deepseek_usage", "pi_sessions", "read_phone", "adb_devices",
            "_now",
        ]
        for attr in attrs:
            self.saved[attr] = getattr(server, attr)

        server.STATUS_LOCAL = self.tmp / "status.js"
        server.CONFIG_FILE = self.tmp / "config.json"
        server.SLEEP_CONF = self.tmp / "sleep.conf"
        server.HOLIDAYS_FILE = self.tmp / "holidays.txt"
        server.PHONE_FILE = self.tmp / "phone.device"
        server.SLEEP_CONF.write_text("Y93_SLEEP_START=23:00\nY93_SLEEP_END=07:00\n", encoding="utf-8")
        server.HOLIDAYS_FILE.write_text("", encoding="utf-8")

        self.connect_log = self.tmp / "connect.log"
        self.connect_script = self.tmp / "connect.sh"
        self.connect_script.write_text(
            f'#!/usr/bin/env bash\nprintf "%s\\n" "$1" >> "{self.connect_log}"\n',
            encoding="utf-8",
        )
        self.connect_script.chmod(0o755)
        server.CONNECT_SCRIPT = self.connect_script

        self.clock = DAY_NOON
        server._now = lambda: self.clock
        server._reset_for_tests()
        server._now = lambda: self.clock

        self.port_calls = []
        def fake_port_open(host, port, timeout=0.3):
            self.port_calls.append((host, port))
            return True
        self.ninja_result = True
        server.get_serial = lambda: ""
        server.port_open = fake_port_open
        server.ninja_ok = lambda: self.ninja_result
        server.read_mem = lambda: {"pct": 10, "used_gb": 1.0, "total_gb": 8.0}
        server.read_disk = lambda: {"pct": 20, "free_gb": 100.0, "total_gb": 200.0}
        server.deepseek_balance = lambda: {"ok": True, "currency": "CNY", "total": 5.0}
        server.deepseek_usage = lambda: {"ok": True, "date": "2026-01-05", "calls": 0}
        server.pi_sessions = lambda: {"interactive": 1, "feishu": 0, "total": 1}
        server.read_phone = lambda serial: None
        server.adb_devices = lambda: []
        self._mtime = 1_700_000_000_000_000_000

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        for attr, val in self.saved.items():
            setattr(server, attr, val)
        server._reset_for_tests()
        server._now = ORIGINAL_NOW
        self.tmpdir.cleanup()

    def http_json(self, method, path, body=None, raw=None):
        data = raw if raw is not None else (json.dumps(body).encode("utf-8") if body is not None else None)
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=3) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def status_js(self):
        text = server.STATUS_LOCAL.read_text(encoding="utf-8")
        first = text.splitlines()[0]
        prefix = "window.DASH_STATUS = "
        self.assertTrue(first.startswith(prefix), first)
        return json.loads(first[len(prefix):].rstrip(";"))

    def write_config(self, cfg, raw=None):
        text = raw if raw is not None else json.dumps(cfg, ensure_ascii=False)
        server.CONFIG_FILE.write_text(text, encoding="utf-8")
        self._mtime += 1_000_000_000
        os.utime(server.CONFIG_FILE, ns=(self._mtime, self._mtime))

    def wait_connect(self, expected, timeout=2.0):
        deadline = time.time() + timeout
        lines = []
        while time.time() < deadline:
            if self.connect_log.exists():
                lines = self.connect_log.read_text(encoding="utf-8").splitlines()
                if expected in lines:
                    return lines
            time.sleep(0.02)
        self.fail(f"connect 脚本未收到 {expected}，实际 {lines}")

    def set_clock(self, epoch):
        self.clock = epoch
        # 刷新缓存时间戳，避免旧缓存跨测试时钟干扰
        with server._lock:
            server._cache["ts"] = epoch
            server._cache["data"] = None

    def test_event_creates_scene_and_writes_status_js(self):
        code, scene = self.http_json("POST", "/api/event", {"level": "warn", "title": "磁盘告警", "body": "剩余 2G"})
        self.assertEqual(code, 200)
        self.assertEqual(scene["type"], "notice")
        self.assertEqual(scene["level"], "warn")
        self.assertEqual(scene["title"], "磁盘告警")
        self.assertEqual(scene["body"], "剩余 2G")
        self.assertEqual(scene["ts"], int(DAY_NOON))
        self.assertEqual(scene["expires_at"], DAY_NOON + 20)
        data = self.status_js()
        self.assertEqual(data["scene"], scene)
        self.assertIn("config", data)
        self.assertEqual(data["config"]["thresholds"]["mem_pct"], 85)
        self.assertEqual(data["config"]["phone_poll_interval"], 2)

    def test_validation_returns_400_with_readable_error(self):
        cases = [
            (None, "{bad json"),
            (None, json.dumps({"level": "bogus", "title": "x"})),
            (None, json.dumps({"level": "info", "title": "   "})),
            (None, json.dumps({"level": "info"})),
            (None, json.dumps({"level": "info", "title": "x", "ttl": "abc"})),
        ]
        for _, raw in cases:
            code, body = self.http_json("POST", "/api/event", raw=raw.encode("utf-8"))
            self.assertEqual(code, 400, raw)
            self.assertTrue(body.get("error"), body)

    def test_truncation_and_ttl_clamping(self):
        long_title = "题" * 100
        long_body = "文" * 300
        code, scene = self.http_json("POST", "/api/event", {"level": "info", "title": long_title, "body": long_body, "ttl": 0})
        self.assertEqual(code, 200)
        self.assertEqual(len(scene["title"]), 60)
        self.assertEqual(len(scene["body"]), 200)
        self.assertEqual(scene["expires_at"], scene["ts"] + 1)
        code, scene = self.http_json("POST", "/api/event", {"level": "info", "title": "t", "ttl": 99999})
        self.assertEqual(code, 200)
        self.assertEqual(scene["expires_at"], scene["ts"] + 3600)

    def test_priority_same_level_overwrite_and_lower_ignored(self):
        self.http_json("POST", "/api/event", {"level": "info", "title": "info1"})
        code, scene = self.http_json("POST", "/api/event", {"level": "warn", "title": "warn1"})
        self.assertEqual(scene["level"], "warn")
        code, scene2 = self.http_json("POST", "/api/event", {"level": "info", "title": "info2"})
        self.assertEqual(code, 200)
        self.assertEqual(scene2["title"], "warn1")
        self.assertEqual(scene2["level"], "warn")
        self.set_clock(self.clock + 5)
        code, scene3 = self.http_json("POST", "/api/event", {"level": "warn", "title": "warn2"})
        self.assertEqual(code, 200)
        self.assertEqual(scene3["title"], "warn2")
        self.assertEqual(scene3["expires_at"], scene3["ts"] + 20)

    def test_expiry_falls_back_to_dashboard_and_updates_status_js(self):
        self.http_json("POST", "/api/event", {"level": "info", "title": "short", "ttl": 2})
        self.set_clock(self.clock + 3)
        code, scene = self.http_json("GET", "/api/scene")
        self.assertEqual(code, 200)
        self.assertEqual(scene["type"], "dashboard")
        self.assertIsNone(scene["title"])
        self.assertEqual(self.status_js()["scene"]["type"], "dashboard")

    def test_sleep_window_suppresses_info_warn_allows_critical_and_wakes(self):
        self.set_clock(SLEEP_TIME)
        code, scene = self.http_json("POST", "/api/event", {"level": "info", "title": "夜间提示"})
        self.assertEqual(code, 200)
        self.assertEqual(scene["type"], "dashboard")
        code, scene = self.http_json("POST", "/api/event", {"level": "warn", "title": "夜间警告"})
        self.assertEqual(code, 200)
        self.assertEqual(scene["type"], "dashboard")
        self.assertFalse(self.connect_log.exists() and "--wake" in self.connect_log.read_text())
        code, scene = self.http_json("POST", "/api/event", {"level": "critical", "title": "备份失败", "ttl": 5})
        self.assertEqual(code, 200)
        self.assertEqual(scene["type"], "notice")
        self.assertEqual(scene["level"], "critical")
        self.assertEqual(self.status_js()["scene"]["level"], "critical")
        self.wait_connect("--wake")
        self.set_clock(self.clock + 6)
        code, scene = self.http_json("GET", "/api/scene")
        self.assertEqual(scene["type"], "dashboard")
        self.wait_connect("--sleep")

    def test_clear_returns_dashboard_and_publishes(self):
        self.http_json("POST", "/api/event", {"level": "critical", "title": "x"})
        code, scene = self.http_json("POST", "/api/clear", {})
        self.assertEqual(code, 200)
        self.assertEqual(scene["type"], "dashboard")
        self.assertEqual(self.status_js()["scene"]["type"], "dashboard")
        # 睡觉时段清除 critical 也要触发熄屏
        self.set_clock(SLEEP_TIME)
        self.http_json("POST", "/api/event", {"level": "critical", "title": "y"})
        self.wait_connect("--wake")
        self.http_json("POST", "/api/clear", {})
        self.wait_connect("--sleep")

    def test_config_defaults_hot_reload_and_bad_json_fallback(self):
        code, data = self.http_json("GET", "/api/status")
        self.assertEqual(code, 200)
        self.assertEqual(data["config"]["thresholds"]["mem_pct"], 85)
        self.assertEqual(data["config"]["phone_poll_interval"], 2)

        self.write_config({"thresholds": {"mem_pct": 50, "disk_pct": 70}, "phone_poll_interval": 7})
        code, data = self.http_json("GET", "/api/status")
        self.assertEqual(data["config"]["thresholds"]["mem_pct"], 50)
        self.assertEqual(data["config"]["thresholds"]["disk_pct"], 70)
        self.assertEqual(data["config"]["phone_poll_interval"], 7)

        self.write_config(None, raw="{not json")
        code, data = self.http_json("GET", "/api/status")
        self.assertEqual(data["config"]["thresholds"]["mem_pct"], 50)
        self.assertEqual(data["config"]["phone_poll_interval"], 7)

        # 无有效配置时回退内置默认
        server._config_state.update({"loaded": False, "mtime": None, "config": None})
        code, data = self.http_json("GET", "/api/status")
        self.assertEqual(data["config"]["thresholds"]["mem_pct"], 85)
        self.assertEqual(data["config"]["phone_poll_interval"], 2)

    def test_config_services_and_ninja_check(self):
        self.write_config({
            "services": [
                {"name": "FakeSvc", "host": "127.0.0.1", "port": 12345},
                {"name": "Ninja 代理", "check": "ninja"},
            ]
        })
        code, data = self.http_json("GET", "/api/status")
        self.assertEqual(code, 200)
        self.assertEqual(data["services"], [
            {"name": "FakeSvc", "ok": True},
            {"name": "Ninja 代理", "ok": True},
        ])
        self.assertIn(("127.0.0.1", 12345), self.port_calls)
        self.ninja_result = False
        server._reset_for_tests()
        server._now = lambda: self.clock
        # 配置仍从文件重载，结果反映 ninja 探针状态
        code, data = self.http_json("GET", "/api/status")
        self.assertEqual(data["services"][1], {"name": "Ninja 代理", "ok": False})

    def test_config_event_ttl_is_clamped(self):
        self.write_config({"event_ttl": {"critical": 999999, "info": 0}})
        code, scene = self.http_json("POST", "/api/event", {"level": "critical", "title": "long"})
        self.assertEqual(code, 200)
        self.assertEqual(scene["expires_at"] - scene["ts"], 3600)
        self.http_json("POST", "/api/clear", {})
        code, scene = self.http_json("POST", "/api/event", {"level": "info", "title": "short"})
        self.assertEqual(code, 200)
        self.assertEqual(scene["expires_at"] - scene["ts"], 1)

    def test_published_config_reflects_hot_reloaded_thresholds(self):
        self.write_config({"thresholds": {"battery_pct": 33}, "phone_poll_interval": 4})
        self.http_json("POST", "/api/event", {"level": "info", "title": "cfg"})
        data = self.status_js()
        self.assertEqual(data["config"]["thresholds"]["battery_pct"], 33)
        self.assertEqual(data["config"]["phone_poll_interval"], 4)

    def test_cli_event_clear_and_error_paths(self):
        cli = str(ROOT / "y93-notify")
        env = dict(os.environ, Y93_NOTIFY_URL=self.base)
        r = subprocess.run([cli, "--level", "warn", "--ttl", "5", "CLI 标题", "CLI 正文"],
                           env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(r.returncode, 0, r.stderr)
        code, scene = self.http_json("GET", "/api/scene")
        self.assertEqual(scene["level"], "warn")
        self.assertEqual(scene["title"], "CLI 标题")
        self.assertEqual(scene["body"], "CLI 正文")
        self.assertEqual(scene["expires_at"] - scene["ts"], 5)

        r = subprocess.run([cli, "--clear"], env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(r.returncode, 0, r.stderr)
        code, scene = self.http_json("GET", "/api/scene")
        self.assertEqual(scene["type"], "dashboard")

        dead_env = dict(os.environ, Y93_NOTIFY_URL="http://127.0.0.1:1")
        r = subprocess.run([cli, "标题"], env=dead_env, capture_output=True, text=True, timeout=5)
        self.assertNotEqual(r.returncode, 0)
        self.assertTrue(r.stderr.strip())

        r = subprocess.run([cli, "--level", "bogus", "标题"], env=env, capture_output=True, text=True, timeout=5)
        self.assertNotEqual(r.returncode, 0)
        self.assertTrue(r.stderr.strip())


if __name__ == "__main__":
    unittest.main()
