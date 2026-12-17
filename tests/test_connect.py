import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class ConnectContract(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.app = self.tmp / "app"
        self.app.mkdir()
        shutil.copy2(ROOT / "connect.sh", self.app / "connect.sh")
        (self.app / "index.html").write_text("<html></html>", encoding="utf-8")
        (self.app / "phone.ip").write_text("10.0.0.1\n", encoding="utf-8")

        self.adb_log = self.tmp / "adb.log"
        self.scene_file = self.tmp / "scene.json"
        fakebin = self.tmp / "bin"
        fakebin.mkdir()
        adb = fakebin / "adb"
        adb.write_text(
            "#!/usr/bin/env bash\n"
            f'printf "%s\\n" "$*" >> "{self.adb_log}"\n'
            'if [ "$1" = "devices" ]; then\n'
            "  printf 'List of devices attached\\n10.0.0.1:5555\\tdevice\\n'\n"
            "  exit 0\n"
            "fi\n"
            'if [ "$1" = "shell" ] || [ "$3" = "shell" ]; then\n'
            '  case "$*" in\n'
            '    *"Display Power"*)\n'
            '      printf "  Display Power: state=%s\\n" "${FAKE_POWER_STATE:-ON}"\n'
            '      printf "  mCurrentFocus=%s\\n" "${FAKE_FOCUS:-mark.via/.Shell}"\n'
            "      ;;\n"
            "  esac\n"
            "fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        adb.chmod(0o755)
        curl = fakebin / "curl"
        curl.write_text(
            "#!/usr/bin/env bash\n"
            'if [ -f "$FAKE_SCENE_FILE" ]; then cat "$FAKE_SCENE_FILE"; exit 0; fi\n'
            "exit 7\n",
            encoding="utf-8",
        )
        curl.chmod(0o755)
        self.env = dict(
            os.environ,
            PATH=str(fakebin) + os.pathsep + os.environ.get("PATH", ""),
            FAKE_SCENE_FILE=str(self.scene_file),
            FAKE_POWER_STATE="ON",
            FAKE_FOCUS="mark.via/.Shell",
            Y93_ADB=str(adb),
            Y93_SCENE_URL="http://127.0.0.1:8090/api/scene",
            PHONE_IP="10.0.0.1",
        )

    def tearDown(self):
        self.tmpdir.cleanup()

    def write_sleep_conf(self, start="00:00", end="23:59"):
        (self.app / "sleep.conf").write_text(
            f"Y93_SLEEP_START={start}\nY93_SLEEP_END={end}\n", encoding="utf-8"
        )

    def write_scene(self, scene):
        self.scene_file.write_text(json.dumps(scene), encoding="utf-8")

    def run_connect(self, *args, **env_overrides):
        env = dict(self.env, **env_overrides)
        return subprocess.run(
            ["bash", str(self.app / "connect.sh"), *args],
            env=env, capture_output=True, text=True, timeout=10,
        )

    def adb_calls(self):
        if not self.adb_log.exists():
            return []
        return self.adb_log.read_text(encoding="utf-8").splitlines()

    def test_sleep_action_turns_screen_off_single_action(self):
        self.write_sleep_conf()
        r = self.run_connect("--sleep")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.adb_calls()
        self.assertTrue(any("input keyevent 223" in c for c in calls), calls)
        self.assertFalse(any("am start" in c for c in calls), calls)

    def test_wake_action_ignores_sleep_window_and_launches_via(self):
        self.write_sleep_conf()
        r = self.run_connect("--wake", FAKE_POWER_STATE="OFF", FAKE_FOCUS="launcher")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.adb_calls()
        self.assertTrue(any("stay_on_while_plugged_in 7" in c for c in calls), calls)
        self.assertTrue(any("input keyevent 224" in c for c in calls), calls)
        self.assertTrue(any("am start" in c and "index.html" in c for c in calls), calls)
        self.assertFalse(any("input keyevent 223" in c for c in calls), calls)

    def test_sleep_window_unreachable_service_keeps_original_sleep(self):
        self.write_sleep_conf()
        r = self.run_connect()
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.adb_calls()
        self.assertTrue(any("stay_on_while_plugged_in 0" in c for c in calls), calls)
        self.assertTrue(any("input keyevent 223" in c for c in calls), calls)
        self.assertFalse(any("am start" in c for c in calls), calls)

    def test_sleep_window_active_critical_scene_does_not_sleep(self):
        self.write_sleep_conf()
        self.write_scene({
            "type": "notice", "level": "critical", "title": "告警",
            "body": "x", "ts": 1, "expires_at": 9999999999,
        })
        r = self.run_connect(FAKE_POWER_STATE="OFF", FAKE_FOCUS="launcher")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.adb_calls()
        self.assertFalse(any("input keyevent 223" in c for c in calls), calls)
        self.assertTrue(any("stay_on_while_plugged_in 7" in c for c in calls), calls)
        self.assertTrue(any("input keyevent 224" in c for c in calls), calls)

    def test_sleep_window_lower_level_scene_still_sleeps(self):
        self.write_sleep_conf()
        self.write_scene({
            "type": "notice", "level": "info", "title": "提示",
            "body": "x", "ts": 1, "expires_at": 9999999999,
        })
        r = self.run_connect()
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.adb_calls()
        self.assertTrue(any("input keyevent 223" in c for c in calls), calls)

    def test_outside_sleep_window_normal_awake_path(self):
        self.write_sleep_conf(start="00:00", end="00:01")
        r = self.run_connect(FAKE_POWER_STATE="OFF", FAKE_FOCUS="launcher")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.adb_calls()
        self.assertTrue(any("stay_on_while_plugged_in 7" in c for c in calls), calls)
        self.assertTrue(any("am start" in c for c in calls), calls)


if __name__ == "__main__":
    unittest.main()
