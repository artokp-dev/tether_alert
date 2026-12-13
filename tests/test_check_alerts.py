"""scripts/check_alerts.py 테스트 — 실제 텔레그램·네트워크 호출 없음.

모든 HTTP는 urllib.request.urlopen 모킹으로 가로채고, 텔레그램이 아닌 주소로 나가려 하면 실패시킨다.
실행: python3 -m unittest discover -s tests -v
"""
import contextlib
import importlib.util
import io
import json
import os
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "check_alerts.py")
DUMMY_TOKEN = "123456:TEST_ONLY_NOT_A_REAL_TOKEN"

CONFIG = {"enabled": True, "spread": 3, "kimp_high": 3, "kimp_low": 1,
          "rate_enabled": True, "rate_high": 1350, "rate_low": 1310,
          "gold_enabled": True, "gold_high": 2, "gold_low": -1.0}


def data(spread=1.0, up_prem=2.0, bi_prem=2.0, rate=1330.0, **extra):
    d = {"upbit": 1400.0, "bithumb": 1400.0 - spread, "spread": spread,
         "upbit_premium": up_prem, "bithumb_premium": bi_prem,
         "usd_krw": rate, "rate_src": "test", "gold_premium": 0.0,
         "gold_domestic": 200000.0, "gold_intl_krw_g": 200000.0, "gold_market_open": False}
    d.update(extra)
    return d


class FakeResp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class CheckAlertsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, self.cwd)
        self.sent = []          # 가로챈 텔레그램 요청 (url, body)

    def load(self, dry_run, token="", chat_id=""):
        env = {"DRY_RUN": "1" if dry_run else "0", "BOT_TOKEN": token, "CHAT_ID": chat_id}
        with mock.patch.dict(os.environ, env):
            spec = importlib.util.spec_from_file_location("check_alerts_under_test", SCRIPT)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        # 서버는 '잠든' 상태로 가정 → Action이 직접 판정·발송하는 경로를 시험
        mod.server_is_warm = lambda: False
        mod.fetch_render_settings = lambda: None
        return mod

    def write(self, d, state=None, config=CONFIG):
        for name, obj in (("data.json", d), ("alert_config.json", config),
                          ("alert_state.json", state or {"flags": {}, "last": {}})):
            with open(name, "w", encoding="utf-8") as f:
                json.dump(obj, f)

    def read(self, name):
        with open(name, encoding="utf-8") as f:
            return f.read()

    def fake_urlopen(self, req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else req
        if not url.startswith("https://api.telegram.org/"):
            raise AssertionError("예상 못 한 네트워크 호출: " + url)
        self.sent.append((url, (req.data or b"").decode()))
        return FakeResp()

    def run_main(self, mod):
        out = io.StringIO()
        with mock.patch("urllib.request.urlopen", self.fake_urlopen), contextlib.redirect_stdout(out):
            mod.main()
        return out.getvalue()

    # ---- 1. 시크릿 처리 ----
    def test_real_mode_without_secrets_aborts_without_touching_anything(self):
        self.write(data(spread=5.0))
        before = {n: self.read(n) for n in ("alert_state.json", "alert_config.json")}
        out = self.run_main(self.load(dry_run=False))
        self.assertIn("::warning", out)
        self.assertEqual(self.sent, [])
        for n, text in before.items():
            self.assertEqual(self.read(n), text, n + " 가 바뀌면 안 됨")

    def test_dry_run_works_without_secrets_and_does_not_persist_state(self):
        self.write(data(spread=5.0))
        before = self.read("alert_state.json")
        out = self.run_main(self.load(dry_run=True))
        self.assertIn("[DRY_RUN] would send", out)
        self.assertIn("USDT 거래소 차익 5.0원", out)
        self.assertEqual(self.sent, [], "드라이런은 텔레그램 호출 0")
        self.assertEqual(self.read("alert_state.json"), before, "드라이런은 중복방지 상태를 저장하지 않음")

    def test_real_send_uses_env_secrets_and_never_prints_token(self):
        self.write(data(spread=5.0))
        out = self.run_main(self.load(dry_run=False, token=DUMMY_TOKEN, chat_id="42"))
        self.assertEqual(len(self.sent), 1)
        url, body = self.sent[0]
        self.assertEqual(url, "https://api.telegram.org/bot%s/sendMessage" % DUMMY_TOKEN)
        self.assertIn("chat_id=42", body)
        self.assertNotIn(DUMMY_TOKEN, out)
        self.assertIn("spread", json.loads(self.read("alert_state.json"))["last"])

    def test_send_error_text_is_scrubbed(self):
        self.write(data(spread=5.0))
        mod = self.load(dry_run=False, token=DUMMY_TOKEN, chat_id="42")

        def boom(req, timeout=None):
            raise OSError("failed for https://api.telegram.org/bot%s/sendMessage" % DUMMY_TOKEN)
        out = io.StringIO()
        with mock.patch("urllib.request.urlopen", boom), contextlib.redirect_stdout(out):
            mod.main()
        self.assertIn("telegram failed", out.getvalue())
        self.assertNotIn(DUMMY_TOKEN, out.getvalue())

    def test_no_hardcoded_credentials_left(self):
        with open(SCRIPT, encoding="utf-8") as f:
            src = f.read()
        import re
        self.assertIsNone(re.search(r"\d{8,10}:AA[A-Za-z0-9_-]{30,}", src), "하드코딩된 봇 토큰")
        self.assertIsNone(re.search(r"CHAT_ID\s*=\s*os\.environ\.get\(\s*[\"']CHAT_ID[\"']\s*,\s*[\"']\d", src),
                          "하드코딩된 chat id 기본값")

    # ---- 2. 기존 동작 유지 ----
    def test_spread_threshold_boundary(self):
        self.write(data(spread=2.9))
        self.run_main(self.load(dry_run=False, token=DUMMY_TOKEN, chat_id="42"))
        self.assertEqual(self.sent, [], "3원 미만이면 안 보냄")
        self.write(data(spread=3.0))
        self.run_main(self.load(dry_run=False, token=DUMMY_TOKEN, chat_id="42"))
        self.assertEqual(len(self.sent), 1, "3원 이상이면 보냄")

    def test_dedupe_and_30_minute_repeat(self):
        mod = self.load(dry_run=False, token=DUMMY_TOKEN, chat_id="42")
        self.write(data(spread=5.0))
        self.run_main(mod)                                   # 진입 → 발송
        self.run_main(mod)                                   # 유지(30분 안 됨) → 안 보냄
        self.assertEqual(len(self.sent), 1)
        st = json.loads(self.read("alert_state.json"))
        st["last"]["spread"] -= 31 * 60                      # 31분 경과
        with open("alert_state.json", "w") as f:
            json.dump(st, f)
        self.run_main(mod)                                   # 유지 30분 경과 → 재알림
        self.assertEqual(len(self.sent), 2)
        with open("data.json", "w") as f:
            json.dump(data(spread=1.0), f)
        self.run_main(mod)                                   # 해소 → 플래그 해제
        with open("data.json", "w") as f:
            json.dump(data(spread=6.0), f)
        self.run_main(mod)                                   # 재진입 → 즉시 발송
        self.assertEqual(len(self.sent), 3)

    def test_warm_server_skips_sending(self):
        self.write(data(spread=5.0))
        mod = self.load(dry_run=False, token=DUMMY_TOKEN, chat_id="42")
        mod.server_is_warm = lambda: True
        mod.sync_config = lambda: CONFIG
        self.run_main(mod)
        self.assertEqual(self.sent, [], "서버가 깨어 있으면 Action은 보내지 않음(중복 방지)")


if __name__ == "__main__":
    unittest.main()
