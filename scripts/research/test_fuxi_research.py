"""Mac 联网调研守护进程测试：额度/预算错误硬停、claude/gemini 输出解析、摘要提取、取消。全部用假子进程，不花钱。"""

import importlib.util
import json
import os
import subprocess
import tempfile
import threading
import unittest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("fuxi_research", os.path.join(SCRIPT_DIR, "fuxi-research.py"))
R = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(R)


class FakeProc:
    def __init__(self, out="", err="", rc=0, hang=False):
        self.out, self.err, self.rc, self.hang = out, err, rc, hang
        self.returncode = None
        self.killed = False

    def communicate(self, timeout=None):
        if self.hang and not self.killed:
            raise subprocess.TimeoutExpired("fake", timeout)
        self.returncode = -9 if self.killed else self.rc
        return self.out, self.err

    def kill(self):
        self.killed = True


class FakePopen:
    """按顺序吐出预设的 FakeProc，记下每次调用的命令行。"""

    def __init__(self, procs):
        self.procs = list(procs)
        self.calls = []

    def __call__(self, args, **kw):
        self.calls.append(args)
        return self.procs.pop(0)


class FakeApi:
    base = "http://fake"

    def __init__(self, cancelled=False):
        self.cancelled = cancelled
        self.calls = []

    def req(self, method, path, body=None, timeout=30.0):
        self.calls.append((method, path, body))
        return {"ok": True, "cancelled": self.cancelled}


def claude_ok(text, cost=0.12):
    return json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": text,
                       "total_cost_usd": cost, "duration_ms": 61000})


def job(jid=1, engine="claude"):
    return {"id": jid, "title": "AI 助手全能方案", "payload": {"topic": "AI 助手全能方案", "scope": "出方案",
                                                         "engine": engine, "timeout_min": 30}}


class BudgetTest(unittest.TestCase):
    def test_detects_budget_and_quota_errors(self):
        for s in ("HTTP 402 Payment Required", "Error 429: RESOURCE_EXHAUSTED", "spend cap reached for project",
                  "Your credit balance is too low to access the API", "Quota exceeded for quota metric",
                  "Claude AI usage limit reached|1733400000", "billing account disabled", "credits exhausted"):
            self.assertTrue(R.detect_budget_error("some log\n" + s), s)
        for s in ("everything fine", "issue #14290 merged", "连接被重置", ""):
            self.assertEqual(R.detect_budget_error(s), "", s)

    def test_claude_budget_error_is_flagged_and_not_a_report(self):
        out = json.dumps({"type": "result", "subtype": "success", "is_error": True,
                          "result": "API Error: 402 {\"error\":\"credit balance is too low\"}"})
        res = R.parse_claude_output(out, "", 1)
        self.assertFalse(res["ok"])
        self.assertTrue(res["budget_error"])
        self.assertIn("额度/预算错误", res["error"])
        # 进程直接退出、只有 stderr
        res = R.parse_claude_output("", "Error: 429 Too Many Requests", 1)
        self.assertTrue(res["budget_error"])
        # 普通失败不算预算错误
        res = R.parse_claude_output("", "Error: network unreachable", 1)
        self.assertFalse(res["budget_error"])
        self.assertIn("退出码 1", res["error"])

    def test_successful_report_mentioning_429_is_not_budget_error(self):
        res = R.parse_claude_output(claude_ok("摘要：讲限流。\n\n## 正文\nHTTP 429 表示限流 [1]\n\n✓"), "", 0)
        self.assertTrue(res["ok"])
        self.assertFalse(res["budget_error"])
        self.assertFalse(res["report"].endswith("✓"))   # 全局 CLAUDE.md 的状态符去掉
        self.assertAlmostEqual(res["cost_usd"], 0.12)

    def test_runner_hard_stops_engine_after_budget_error(self):
        with tempfile.TemporaryDirectory() as d:
            bad = FakeProc(out=json.dumps({"type": "result", "is_error": True, "result": "spend cap exceeded"}), rc=1)
            popen = FakePopen([bad])
            r = R.Runner(FakeApi(), d, run=popen)
            body = r.run_job(job(1))
            self.assertFalse(body["ok"])
            self.assertTrue(body["budget_error"])
            self.assertEqual(len(popen.calls), 1)
            # 下一个同引擎任务：不再调 claude，直接判失败
            body2 = r.run_job(job(2))
            self.assertFalse(body2["ok"])
            self.assertTrue(body2["budget_error"])
            self.assertIn("不再调用", body2["error"])
            self.assertEqual(len(popen.calls), 1)

    def test_gemini_budget_error_on_submit_stops(self):
        with tempfile.TemporaryDirectory() as d:
            popen = FakePopen([FakeProc(err="Error: HTTP 429 RESOURCE_EXHAUSTED: spend cap", rc=1)])
            r = R.Runner(FakeApi(), d, run=popen)
            body = r.run_job(job(3, engine="gemini"))
            self.assertTrue(body["budget_error"])
            self.assertEqual(len(popen.calls), 1)   # 没有轮询、没有重试
            self.assertIn("gemini", r.blocked)


class ParseTest(unittest.TestCase):
    def test_summary_from_marker_or_first_paragraph(self):
        rep = "# 报告\n\n**摘要：** 结论是 **可以做** [1]，分三步走。\n\n## 背景\n..."
        self.assertEqual(R.split_summary(rep), "结论是 可以做，分三步走。")
        rep2 = "# 标题\n\n第一段正文，讲了[关键点](https://x.y)。\n第二行。\n\n## 后面"
        self.assertEqual(R.split_summary(rep2), "第一段正文，讲了关键点。 第二行。")
        self.assertLessEqual(len(R.split_summary("摘要：" + "长" * 1000)), R.SUMMARY_MAX)

    def test_gemini_start_and_status(self):
        self.assertEqual(R.parse_gemini_start('{"id":"v1_abc","status":"in_progress"}'), "v1_abc")
        self.assertEqual(R.parse_gemini_start("oops"), "")
        self.assertEqual(R.parse_gemini_status('{"status":"in_progress"}')["state"], "running")
        done = R.parse_gemini_status(json.dumps({"status": "completed", "outputs": [
            {"type": "thought", "text": "想法"}, {"type": "text", "text": "摘要：好。\n\n正文"}]}))
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["report"], "摘要：好。\n\n正文")
        failed = R.parse_gemini_status(json.dumps({"status": "failed", "error": {"code": 429, "message": "quota exceeded"}}))
        self.assertEqual(failed["state"], "failed")
        self.assertTrue(failed["budget_error"])

    def test_gemini_run_polls_until_done(self):
        old = R.GEMINI_POLL_SEC
        R.GEMINI_POLL_SEC = 0.01
        try:
            with tempfile.TemporaryDirectory() as d:
                popen = FakePopen([
                    FakeProc(out='{"id":"v1_x","status":"in_progress"}'),
                    FakeProc(out='{"status":"in_progress"}'),
                    FakeProc(out=json.dumps({"status": "completed", "outputs": [{"type": "text", "text": "摘要：成了。\n\n正文"}]})),
                ])
                body = R.Runner(FakeApi(), d, run=popen).run_job(job(4, engine="gemini"))
                self.assertTrue(body["ok"], body)
                self.assertEqual(body["summary"], "成了。")
                self.assertIn("--background", popen.calls[0])
                self.assertIn("deep-research-preview-04-2026", popen.calls[0])
                self.assertEqual(popen.calls[1][:3], ["gemini-api", "agent", "status"])
                self.assertTrue(os.path.exists(os.path.join(d, "research", "4", "report.md")))
        finally:
            R.GEMINI_POLL_SEC = old

    def test_claude_run_success_and_cancel(self):
        old_t, old_hb = R.WAIT_TICK, R.HEARTBEAT_SEC
        R.WAIT_TICK, R.HEARTBEAT_SEC = 0.01, 0.02
        try:
            with tempfile.TemporaryDirectory() as d:
                popen = FakePopen([FakeProc(out=claude_ok("摘要：可行。\n\n## 正文\n内容 [1]\n\n## 来源\n[1] x"))])
                body = R.Runner(FakeApi(), d, run=popen).run_job(job(5))
                self.assertTrue(body["ok"])
                self.assertEqual(body["summary"], "可行。")
                self.assertIn("WebSearch,WebFetch", popen.calls[0])
                self.assertEqual(body["meta"]["engine"], "claude")
                # 主人取消：心跳回 cancelled → 杀掉 claude
                hang = FakeProc(hang=True)
                api = FakeApi(cancelled=True)
                body = R.Runner(api, d, run=FakePopen([hang])).run_job(job(6))
                self.assertFalse(body["ok"])
                self.assertTrue(hang.killed)
                self.assertIn("取消", body["error"])
                self.assertTrue(any(p == "/tasks/6/heartbeat" for _, p, _ in api.calls))
        finally:
            R.WAIT_TICK, R.HEARTBEAT_SEC = old_t, old_hb


if __name__ == "__main__":
    unittest.main()
