"""Mac 端 Orca 群反馈自动整理建单驱动单测（全桩，不连真实服务器和真实 Orca）。"""

import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import orca_intake


class FakeDaemon:
    REPO = "TixXin/Fuyu"
    DRY = False

    def __init__(self, api_handler, run_handler):
        self._api = api_handler
        self._run = run_handler
        self.api_calls = []
        self.run_calls = []
        self.logs = []

    def api(self, method, path, body=None, **_kw):
        self.api_calls.append((method, path, body))
        return self._api(method, path, body)

    def run(self, argv, **_kw):
        self.run_calls.append(argv)
        return self._run(argv)

    def render(self, name, **kw):
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompts", name)
        with open(p, encoding="utf-8") as f:
            return f.read().format(**kw)

    def log(self, msg):
        self.logs.append(msg)


SAMPLE_REPLY = """\
已完成核对与建单。

```json
{
  "summary": "新建 #1832 并更新 #1788",
  "created": ["#1832 微信二次消息不提醒"],
  "updated": ["#1788 补充录屏拆解"],
  "done": [],
  "processed_fb_ids": [100],
  "notifications": [
    {"fb_id": 100, "issue": 1832, "title": "微信二次消息不再触发岛通知", "url": "https://github.com/TixXin/Fuyu/issues/1832"}
  ]
}
```
"""


USAGE = """Gemini Models\tWeekly Limit Remaining\t{weekly}%\t2026-12-13T03:17:54Z
Gemini Models\tFive Hour Limit Remaining\t{five}%\t2026-12-10T16:58:59Z
Claude and GPT models\tWeekly Limit Remaining\t100%\t
Claude and GPT models\tFive Hour Limit Remaining\t100%
"""


class OrcaIntakeTest(unittest.TestCase):
    def setUp(self):
        self.state_path = os.path.join(tempfile.mkdtemp(), "feedback-intake.json")
        self._orig_poll = orca_intake.POLL_LAUNCH_SEC
        self._orig_start = (orca_intake.ORCA_START_WAIT, orca_intake.ORCA_START_POLL)
        orca_intake.POLL_LAUNCH_SEC = 0.01
        orca_intake.ORCA_START_WAIT, orca_intake.ORCA_START_POLL = 0.05, 0.01
        orca_intake._ORCA_START["at"] = 0.0
        orca_intake._AGY.update(at=0.0, ok=True, why="")
        orca_intake._SKIP.update(reason="", at=0.0)
        self._orig_host = (orca_intake.ORCA_APP, orca_intake.claude_intake.available)
        orca_intake.ORCA_APP = tempfile.mkdtemp()
        orca_intake.claude_intake.available = lambda: True

    def tearDown(self):
        orca_intake.POLL_LAUNCH_SEC = self._orig_poll
        orca_intake.ORCA_APP, orca_intake.claude_intake.available = self._orig_host
        orca_intake.ORCA_START_WAIT, orca_intake.ORCA_START_POLL = self._orig_start

    def _batch(self):
        return {
            "claimed": True,
            "batch_id": "intake-1001",
            "repo": "TixXin/Fuyu",
            "cursor_ts": 1796800000.0,
            "until_ts": 1796800600.0,
            "items": [{"id": 100, "code": "FB-100", "category_zh": "问题", "status": "new",
                       "title": "微信二次消息不提醒", "detail": "未打开微信时后续消息不弹",
                       "platform": "Windows", "quotes": ["19:22 李斯文：微信二次消息不提醒"]}],
            "messages": [{"kind": "new", "time": "12-09 19:22", "name": "李斯文", "role": "",
                          "text": "收到消息未打开微信，再收到不再通知", "media": ""}],
        }

    def test_launch_then_reuse_and_rotate(self):
        def api_h(method, path, body):
            if path == "/feedback/intake":
                return {"ready": True, "item_ids": [100]}
            if path == "/feedback/intake/claim":
                return self._batch()
            if path == "/feedback/intake/finish":
                return {"ok": True}
            raise AssertionError(f"unexpected api {method} {path}")

        def run_h(argv):
            sub = argv[1:3]
            if sub == ["status", "--json"]:
                return 0, json.dumps({"ok": True, "result": {"app": {"running": True}, "runtime": {"state": "ready", "reachable": True}}})
            if sub == ["agent", "launch"]:
                self.assertIn("antigravity", argv)
                self.assertIn("chat", argv)
                self.assertIn("gemini-4-neon", argv)
                return 0, json.dumps({"ok": True, "result": {"launch": {"orcaSessionId": "sess-1"}}})
            if sub == ["chat", "rename"]:
                return 0, json.dumps({"ok": True, "result": {}})
            if sub == ["agent", "read"]:
                return 0, json.dumps({"ok": True, "result": {"state": "idle", "lastReply": SAMPLE_REPLY}})
            if sub == ["agent", "show"]:
                return 0, json.dumps({"ok": True, "result": {"state": "idle", "locations": [{"id": "1"}]}})
            if sub == ["agent", "send"]:
                return 0, json.dumps({"ok": True, "result": {"requestId": "req-9"}})
            if sub == ["agent", "wait"]:
                return 0, json.dumps({"ok": True, "result": {"status": "done"}})
            raise AssertionError(f"unexpected cmd {argv}")

        # 第 1 轮：无缓存会话 → agent launch + rename + read → finish
        d1 = FakeDaemon(api_h, run_h)
        self.assertTrue(orca_intake.tick(d1, state_path=self.state_path))
        st = orca_intake.load_local_state(self.state_path)
        self.assertEqual(st["session_id"], "orca_session_id:sess-1")
        self.assertEqual(st["turns"], 1)
        fin = [b for _, p, b in d1.api_calls if p == "/feedback/intake/finish"][0]
        self.assertEqual(fin["notifications"][0]["issue"], 1832)

        # 第 2 轮：同一天未满上限 → 复用 sess-1（agent send + wait + read）
        d2 = FakeDaemon(api_h, run_h)
        self.assertTrue(orca_intake.tick(d2, state_path=self.state_path))
        self.assertTrue(any(c[1:3] == ["agent", "send"] for c in d2.run_calls))
        self.assertFalse(any(c[1:3] == ["agent", "launch"] for c in d2.run_calls))
        self.assertEqual(orca_intake.load_local_state(self.state_path)["turns"], 2)

        # 满轮次上限 → 自动轮换新 Tab（再次 agent launch）
        st = orca_intake.load_local_state(self.state_path)
        st["turns"] = orca_intake.MAX_TURNS
        orca_intake.save_local_state(st, self.state_path)
        d3 = FakeDaemon(api_h, run_h)
        self.assertTrue(orca_intake.tick(d3, state_path=self.state_path))
        self.assertTrue(any(c[1:3] == ["agent", "launch"] for c in d3.run_calls))
        self.assertEqual(orca_intake.load_local_state(self.state_path)["turns"], 1)

    def test_busy_session_skips_without_claiming(self):
        orca_intake.save_local_state({
            "session_id": "orca_session_id:sess-busy",
            "day": orca_intake._today(),
            "turns": 1,
        }, self.state_path)

        def api_h(method, path, body):
            if path == "/feedback/intake":
                return {"ready": True}
            raise AssertionError("会话忙时不应 claim 批次")

        def run_h(argv):
            if argv[1] == "status":
                return 0, json.dumps({"ok": True, "result": {"app": {"running": True}, "runtime": {"state": "ready", "reachable": True}}})
            if argv[1:3] == ["agent", "show"]:
                return 0, json.dumps({"ok": True, "result": {"state": "working", "locations": [{"id": "1"}]}})
            raise AssertionError(argv)

        d = FakeDaemon(api_h, run_h)
        self.assertFalse(orca_intake.tick(d, state_path=self.state_path))

    def test_failure_calls_fail_api_and_clears_broken_session(self):
        orca_intake.save_local_state({
            "session_id": "orca_session_id:sess-bad",
            "day": orca_intake._today(),
            "turns": 3,
        }, self.state_path)

        def api_h(method, path, body):
            if path == "/feedback/intake":
                return {"ready": True}
            if path == "/feedback/intake/claim":
                return self._batch()
            if path == "/feedback/intake/fail":
                return {"ok": True}
            raise AssertionError(path)

        def run_h(argv):
            if argv[1] == "status":
                return 0, json.dumps({"ok": True, "result": {"runtimeReachable": True}})
            if argv[1:3] == ["agent", "show"]:
                return 0, json.dumps({"ok": True, "result": {"state": "idle", "locations": [{"id": "1"}]}})
            if argv[1:3] == ["agent", "send"]:
                return 1, json.dumps({"ok": False, "error": "session gone"})
            raise AssertionError(argv)

        d = FakeDaemon(api_h, run_h)
        self.assertFalse(orca_intake.tick(d, state_path=self.state_path))
        self.assertTrue(any(p == "/feedback/intake/fail" for _, p, _ in d.api_calls))
        self.assertNotIn("session_id", orca_intake.load_local_state(self.state_path))


    def test_legacy_status_shape_still_ready(self):
        d = FakeDaemon(lambda *a: {}, lambda argv: (0, json.dumps({"ok": True, "result": {"runtimeReachable": True}})))
        self.assertTrue(orca_intake.orca_ready(d))

    def test_new_status_shape_not_reachable(self):
        d = FakeDaemon(lambda *a: {}, lambda argv: (0, json.dumps(
            {"ok": True, "result": {"app": {"running": True}, "runtime": {"state": "starting", "reachable": False}}})))
        ok, running, why = orca_intake.orca_check(d)
        self.assertFalse(ok)
        self.assertTrue(running)
        self.assertIn("starting", why)

    def test_starts_orca_when_app_closed(self):
        started = {"v": False}

        def run_h(argv):
            if argv[0] == "open":
                started["v"] = True
                return 0, ""
            if argv[1] == "status":
                if started["v"]:
                    return 0, json.dumps({"ok": True, "result": {"app": {"running": True}, "runtime": {"reachable": True}}})
                return 0, json.dumps({"ok": True, "result": {"app": {"running": False}, "runtime": {"reachable": False}}})
            raise AssertionError(argv)

        orig = orca_intake.ORCA_APP
        orca_intake.ORCA_APP = tempfile.mkdtemp()
        try:
            d = FakeDaemon(lambda *a: {}, run_h)
            self.assertEqual(orca_intake.ensure_orca(d), (True, ""))
            self.assertTrue(started["v"])
        finally:
            orca_intake.ORCA_APP = orig

    def _down_handlers(self, claude_reply=None):
        def api_h(method, path, body):
            if path == "/feedback/intake":
                return {"ready": True}
            if path == "/feedback/intake/claim":
                return self._batch()
            if path == "/feedback/intake/finish":
                return {"ok": True}
            raise AssertionError(path)

        def run_h(argv):
            if argv[0] in ("osascript", "open"):
                return 0, ""
            if argv[0] == orca_intake.claude_intake.CLAUDE:
                self.assertIn("--allowedTools", argv)
                self.assertIn("Edit", argv[argv.index("--disallowedTools"):])
                return 0, json.dumps({"type": "result", "is_error": False, "result": claude_reply or SAMPLE_REPLY, "session_id": "cl-1"})
            if argv[1] == "status":
                return 1, json.dumps({"ok": False, "error": "runtime unavailable"})
            raise AssertionError(argv)
        return api_h, run_h

    def test_waits_before_claude_fallback(self):
        api_h, run_h = self._down_handlers()
        d = FakeDaemon(api_h, run_h)
        self.assertFalse(orca_intake.tick(d, state_path=self.state_path))
        self.assertFalse(any(p == "/feedback/intake/claim" for _, p, _ in d.api_calls))
        self.assertIn("pending_since", orca_intake.load_local_state(self.state_path))
        self.assertFalse(orca_intake.tick(d, state_path=self.state_path))
        self.assertEqual(len([m for m in d.logs if "改用 Claude" in m]), 1)
        self.assertEqual(len([c for c in d.run_calls if c[0] == "open"]), 1)

    def test_claude_fallback_after_wait(self):
        orca_intake.save_local_state({"pending_since": time.time() - orca_intake.FALLBACK_AFTER - 5}, self.state_path)
        api_h, run_h = self._down_handlers()
        d = FakeDaemon(api_h, run_h)
        orig = orca_intake.claude_intake.available
        orca_intake.claude_intake.available = lambda: True
        try:
            self.assertTrue(orca_intake.tick(d, state_path=self.state_path))
        finally:
            orca_intake.claude_intake.available = orig
        fin = [b for _, p, b in d.api_calls if p == "/feedback/intake/finish"][0]
        self.assertEqual(fin["notifications"][0]["issue"], 1832)
        st = orca_intake.load_local_state(self.state_path)
        self.assertNotIn("pending_since", st)
        self.assertEqual(st["claude_runs"][orca_intake._today()], 1)
        self.assertEqual(st["last_route"], "claude")

    def test_claude_daily_cap(self):
        orca_intake.save_local_state({
            "pending_since": time.time() - orca_intake.FALLBACK_AFTER - 5,
            "claude_runs": {orca_intake._today(): orca_intake.CLAUDE_DAILY},
        }, self.state_path)
        api_h, run_h = self._down_handlers()
        d = FakeDaemon(api_h, run_h)
        orig = orca_intake.claude_intake.available
        orca_intake.claude_intake.available = lambda: True
        try:
            self.assertFalse(orca_intake.tick(d, state_path=self.state_path))
        finally:
            orca_intake.claude_intake.available = orig
        self.assertFalse(any(p == "/feedback/intake/claim" for _, p, _ in d.api_calls))

    def test_agy_out_of_quota_skips_orca(self):
        orca_intake.save_local_state({"pending_since": time.time()}, self.state_path)
        api_h, run_h = self._down_handlers()
        d = FakeDaemon(api_h, run_h)
        d.as_auto = lambda argv, **kw: (0, USAGE.format(weekly=3, five=99))
        self.assertFalse(orca_intake.tick(d, state_path=self.state_path))
        self.assertFalse(any(len(c) > 1 and c[1] == "status" for c in d.run_calls))
        self.assertTrue(any("周额度只剩 3%" in m for m in d.logs))

    def test_agy_weekly_threshold_ignores_five_hour(self):
        d = FakeDaemon(lambda *a: {}, lambda argv: (0, ""))
        d.as_auto = lambda argv, **kw: (0, USAGE.format(weekly=10, five=2))
        self.assertEqual(orca_intake.agy_ok(d), (True, ""))
        orca_intake._AGY["at"] = 0.0
        d.as_auto = lambda argv, **kw: (0, USAGE.format(weekly=9, five=100))
        self.assertFalse(orca_intake.agy_ok(d)[0])


if __name__ == "__main__":
    unittest.main()
