"""설정 동기화 테스트 — 서버 재시작 복구 + '더 최신 설정이 이긴다'. 네트워크·텔레그램 호출 없음.

실행: python3 -m unittest discover -s tests -v
"""
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
import contextlib
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ServerSettingsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        env = {"DISABLE_MONITOR": "1", "SETTINGS_SNAPSHOT_URL": "",
               "SETTINGS_FILE": os.path.join(cls.tmp.name, "settings.json"),
               "BOT_TOKEN": "", "CHAT_ID": ""}
        cls.env = mock.patch.dict(os.environ, env)
        cls.env.start()
        cwd = os.getcwd()
        os.chdir(ROOT)                      # server.py가 static/ 폴더를 찾음
        sys.path.insert(0, ROOT)
        try:
            import server
            cls.server = importlib.reload(server)
        finally:
            os.chdir(cwd)
        from starlette.testclient import TestClient
        cls.client = TestClient(cls.server.app)   # with 없이 → 모니터/시작 로직 안 돎

    @classmethod
    def tearDownClass(cls):
        cls.env.stop()
        cls.tmp.cleanup()

    def setUp(self):
        s = self.server
        s._settings.clear()
        s._settings.update(s.DEFAULTS)
        for k in s._flags:
            s._flags[k] = False
            s._last[k] = 0.0

    def post(self, body):
        return self.client.post("/api/settings", json=body).json()

    def test_newer_wins_and_older_is_ignored(self):
        self.assertEqual(self.post({"kimp_low": 0.5, "rate_high": 1370, "updated_at": 200})["kimp_low"], 0.5)
        # 예전 기기(더 오래된 시각)가 보낸 1% / 1350원 → 무시, 최신값을 돌려줌
        r = self.post({"kimp_low": 1, "rate_high": 1350, "updated_at": 100})
        self.assertEqual((r["kimp_low"], r["rate_high"], r["updated_at"]), (0.5, 1370, 200))
        # 시각 없는(예전 버전 페이지) 값도 무시
        self.assertEqual(self.post({"kimp_low": 1})["kimp_low"], 0.5)
        self.assertEqual(self.server._settings["kimp_low"], 0.5)
        # 더 최신 수정은 반영
        self.assertEqual(self.post({"kimp_low": 0.7, "updated_at": 300})["kimp_low"], 0.7)

    def test_untimestamped_push_still_works_when_server_has_no_timestamp(self):
        self.assertEqual(self.post({"kimp_low": 0.5})["kimp_low"], 0.5)

    def test_alert_state_resets_only_when_values_change(self):
        s = self.server
        self.post({"kimp_low": 0.5, "updated_at": 100})
        s._flags["prem"] = True
        s._last["prem"] = 123.0
        self.post({"kimp_low": 0.5, "updated_at": 200})      # 같은 값, 시각만 갱신
        self.assertEqual((s._flags["prem"], s._last["prem"]), (True, 123.0))
        self.post({"kimp_low": 0.3, "updated_at": 300})      # 값이 바뀜 → 재평가
        self.assertEqual((s._flags["prem"], s._last["prem"]), (False, 0.0))

    def test_restart_loads_newest_snapshot_not_stale_deploy_copy(self):
        s = self.server
        files = {"alert_config.json": {"kimp_low": 1, "rate_high": 1350},           # 배포 당시(오래됨)
                 s.SETTINGS_FILE: {"kimp_low": 9, "updated_at": 50}}                 # 더 오래된 저장 파일
        snapshot = {"kimp_low": 0.5, "rate_high": 1370, "updated_at": 100}         # GitHub의 최신본
        with mock.patch.object(s, "_read_json", side_effect=lambda p: files.get(p)), \
                mock.patch.object(s, "_fetch_snapshot", return_value=snapshot):
            s.load_settings()
        self.assertEqual((s._settings["kimp_low"], s._settings["rate_high"]), (0.5, 1370))

    def test_restart_falls_back_to_deploy_copy_if_snapshot_unreachable(self):
        s = self.server
        with mock.patch.object(s, "_read_json",
                               side_effect=lambda p: {"kimp_low": 1, "enabled": True} if p == "alert_config.json" else None), \
                mock.patch.object(s, "_fetch_snapshot", return_value=None):
            s.load_settings()
        self.assertEqual((s._settings["kimp_low"], s._settings["enabled"]), (1, True))

    def test_snapshot_fetch(self):
        s = self.server
        resp = mock.Mock(**{"json.return_value": {"kimp_low": 0.5}, "raise_for_status.return_value": None})
        with mock.patch.object(s, "SETTINGS_SNAPSHOT_URL", "https://example.invalid/x.json"), \
                mock.patch.object(s.requests, "get", return_value=resp) as g:
            self.assertEqual(s._fetch_snapshot(), {"kimp_low": 0.5})
            g.assert_called_once()
        with mock.patch.object(s, "SETTINGS_SNAPSHOT_URL", "https://example.invalid/x.json"), \
                mock.patch.object(s.requests, "get", side_effect=OSError("down")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(s._fetch_snapshot())


class ActionSyncTest(unittest.TestCase):
    """GitHub Actions가 서버 설정 스냅샷을 계속 갱신하는지 (텔레그램 시크릿과 무관하게)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, self.cwd)
        with mock.patch.dict(os.environ, {"DRY_RUN": "0", "BOT_TOKEN": "", "CHAT_ID": ""}):
            spec = importlib.util.spec_from_file_location("ca_sync", os.path.join(ROOT, "scripts", "check_alerts.py"))
            self.mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.mod)
        self.mod.server_is_warm = lambda: True
        for name, obj in (("data.json", {}), ("alert_state.json", {"flags": {}, "last": {}}),
                          ("alert_config.json", {"enabled": True, "kimp_low": 1, "rate_high": 1350, "updated_at": 0})):
            with open(name, "w") as f:
                json.dump(obj, f)

    def run_main(self, fetched):
        self.mod.fetch_render_settings = lambda: fetched
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("network")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.mod.main()
        with open("alert_config.json") as f:
            return json.load(f)

    def test_snapshot_synced_even_without_telegram_secrets(self):
        cfg = self.run_main({"enabled": True, "kimp_low": 0.5, "rate_high": 1370, "updated_at": 100})
        self.assertEqual((cfg["kimp_low"], cfg["rate_high"], cfg["updated_at"]), (0.5, 1370, 100))

    def test_older_server_settings_do_not_overwrite_snapshot(self):
        self.run_main({"enabled": True, "kimp_low": 0.5, "updated_at": 200})
        cfg = self.run_main({"enabled": True, "kimp_low": 1, "updated_at": 100})
        self.assertEqual((cfg["kimp_low"], cfg["updated_at"]), (0.5, 200))


if __name__ == "__main__":
    unittest.main()
