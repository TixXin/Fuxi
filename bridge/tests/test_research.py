"""后台任务 + 联网调研测试：任务生命周期、每日上限、主人工具建任务、跑完私发主人（假发送）、通知时段、HTTP 领任务/心跳/回传。"""

import http.client
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock

from fuxi_bridge import api, control, events, feedback as fb, issues as isu, jobs, knowledge as kn, owner_agent as oa, research, settings
from fuxi_bridge.app import Bridge
from fuxi_bridge.sending import SendJob

OWNER = "wxid_owner"
MSG = "你全网调研 我想要你能全能 啥都能干 整理个分析报告和方案出来 私发给我"


def make_bridge(notify_hours: str = "", cards: bool = False):
    """cards=False：报告走老的分段文字（这些用例测的是任务流程）；卡片另见 CardDeliveryTest。"""
    d = tempfile.mkdtemp()
    b = object.__new__(Bridge)
    b.self_wxid = "wxid_bot"
    b.kernel_ready = False
    b.paused = False
    b.masters = [OWNER]
    b.cfg = settings.Settings(os.path.join(d, "settings.json"), {})
    b.cfg.set("owners", OWNER)
    b.cfg.set("owner_notify_hours", notify_hours)
    b.cfg.set("research_cards", cards)
    b.cards_dir = os.path.join(d, "cards")
    b.events = events.Events()
    b.names_cache = {"g@chatroom": "浮屿用户交流群", OWNER: "煜哥"}
    b.kernel = mock.Mock()
    b.knowledge = kn.Knowledge(os.path.join(d, "kn"))
    b.fuyu = mock.Mock()
    b.feedback = fb.Feedback(os.path.join(d, "fb"), complete=None, fuyu=b.fuyu)
    b.fixflow = isu.FixFlow(b.feedback, isu.Issues(lambda: "TixXin/Fuyu", token="tok"))
    b.reader = mock.Mock()
    b.reader.history.return_value = []
    b.images = mock.Mock()
    b.owner_chat = lambda: OWNER
    b._control_hashes = []
    b._sent = []
    b._fail_send = False

    b._fail_image = False

    def fake_send(job: SendJob):
        job.ok = not (b._fail_send or (b._fail_image and job.image))
        job.error = "" if job.ok else "微信没登录"
        if job.ok:
            b._sent.append((job.chat, job.text if job.image is None else f"[图]{os.path.basename(job.image)}"))
        return job

    b.send = fake_send
    b.tasks = jobs.JobStore(os.path.join(d, "jobs"))
    b.research = research.Research(b, b.tasks)
    b.research._spawn = lambda fn: fn()   # 同步发，方便断言
    b.control = control.Control(b)
    b.agent = oa.OwnerAgent(b, d)
    b._dir = d
    return b


REPORT = "摘要：能做，分三步。\n\n## 背景\n" + "\n\n".join(f"第 {i} 段：" + "内容" * 300 for i in range(1, 6)) + "\n\n## 来源\n[1] https://example.com"


class JobLifecycleTest(unittest.TestCase):
    def test_create_claim_heartbeat_finish_and_reload(self):
        d = tempfile.mkdtemp()
        st = jobs.JobStore(d)
        got = []
        t = threading.Thread(target=lambda: got.append(st.claim(["research"], host="mbp", wait=3)), daemon=True)
        t.start()
        time.sleep(0.05)
        it = st.create("research", "AI 助手调研", {"topic": "AI 助手调研"}, chat=OWNER)
        t.join(2)
        self.assertEqual(got[0]["id"], it["id"])
        self.assertEqual(st.get(it["id"])["status"], "running")
        self.assertTrue(st.worker_online("research")[0])
        self.assertEqual(st.heartbeat(it["id"], "在搜资料")["stage"], "在搜资料")
        done = st.finish(it["id"], ok=True, summary="摘要", report="# 报告", meta={"engine": "claude"})
        self.assertEqual(done["status"], "done")
        self.assertEqual(st.report_text(st.get(it["id"])), "# 报告")
        # 重复回传不覆盖
        self.assertTrue(st.finish(it["id"], ok=False, error="x").get("ignored"))
        # 落盘后重新加载，编号继续往上
        st2 = jobs.JobStore(d)
        self.assertEqual(st2.get(it["id"])["status"], "done")
        self.assertEqual(st2.create("research", "下一个")["id"], it["id"] + 1)
        self.assertIsNone(st2.claim(["other"], wait=0))

    def test_cancel_queued_and_running(self):
        st = jobs.JobStore(tempfile.mkdtemp())
        a = st.create("research", "A")
        st.cancel(a["id"])
        self.assertIsNone(st.claim(["research"]))          # 取消的不会被领
        with self.assertRaises(jobs.JobError):
            st.cancel(a["id"])
        b = st.create("research", "B")
        st.claim(["research"])
        st.cancel(b["id"])
        self.assertEqual(st.heartbeat(b["id"])["status"], "cancelled")   # 电脑下次心跳得知要停
        self.assertTrue(st.finish(b["id"], ok=True, report="晚到的").get("ignored"))
        self.assertEqual(st.get(b["id"])["result_file"], "")
        with self.assertRaises(jobs.JobError):
            st.heartbeat(999)

    def test_stale_running_job_fails_without_retry(self):
        st = jobs.JobStore(tempfile.mkdtemp())
        fired = []
        st.on_finish["research"] = fired.append
        it = st.create("research", "A")
        st.claim(["research"])
        self.assertEqual(st.reap_stale(time.time() + 60), [])
        dead = st.reap_stale(time.time() + jobs.STALE_SEC + 60)
        self.assertEqual([x["id"] for x in dead], [it["id"]])
        self.assertEqual(st.get(it["id"])["status"], "failed")
        self.assertIn("没心跳", st.get(it["id"])["error"])
        self.assertEqual(len(fired), 1)
        self.assertIsNone(st.claim(["research"]))          # 不会重新排队
        # 电脑醒来后真跑完了：照收
        self.assertEqual(st.finish(it["id"], ok=True, summary="s", report="r")["status"], "done")

    def test_control_commands(self):
        b = make_bridge()
        self.assertIn("/任务", control.COMMANDS)
        self.assertIn("还没有后台任务", b.control.handle("/任务"))
        reply = b.control.handle("/调研 AI 助手 | 侧重国内产品")
        self.assertIn("#1", reply)
        self.assertEqual(b.tasks.get(1)["payload"]["scope"], "侧重国内产品")
        self.assertIn("#1 [排队] AI 助手", b.control.handle("/任务"))
        self.assertIn("范围：侧重国内产品", b.control.handle("/任务 1"))
        self.assertIn("已取消任务 #1", b.control.handle("/任务 停 1"))
        self.assertIn("不用停", b.control.handle("/任务 停 1"))
        self.assertIn("用法", b.control.handle("/任务 停"))


class ResearchCapTest(unittest.TestCase):
    def test_daily_cap_and_switch(self):
        b = make_bridge()
        r = b.research
        for i in range(3):
            self.assertIn(f"#{i + 1}", r.start(f"主题{i}", chat=OWNER))
        refused = r.start("第四个", chat=OWNER)
        self.assertIn("名额用完", refused)
        self.assertEqual(len(b.tasks.list(10)), 3)
        # 排队时就取消的不占名额
        b.tasks.cancel(3)
        self.assertIn("#4", r.start("第四个", chat=OWNER))
        # 昨天的不算
        tomorrow = time.time() + 86400
        self.assertIn("#5", r.start("明天的", chat=OWNER, now=tomorrow))
        b.cfg.set("research_daily_cap", "0")
        self.assertIn("名额用完", r.start("x", chat=OWNER))
        b.cfg.set("research_daily_cap", "5")
        b.cfg.set("research_on", "关")
        self.assertIn("关着", r.start("x", chat=OWNER))
        self.assertIn("说一下主题", r.start("  ", chat=OWNER))

    def test_engine_and_timeout_go_into_payload(self):
        b = make_bridge()
        b.cfg.set("research_engine", "gemini")
        b.cfg.set("research_timeout_min", "60")
        reply = b.research.start("固态电池", "出报告", chat=OWNER)
        self.assertIn("Gemini Deep Research", reply)
        self.assertIn("还没连过", reply)
        p = b.tasks.get(1)["payload"]
        self.assertEqual((p["engine"], p["timeout_min"], p["scope"]), ("gemini", 60, "出报告"))


class OwnerToolTest(unittest.TestCase):
    def test_router_research_creates_real_job(self):
        b = make_bridge()
        b.kernel.complete.return_value = json.dumps({"mode": "act", "calls": [{"tool": "research", "args": {
            "topic": "微信 AI 助手怎样做到全能", "scope": "出分析报告和方案"}}]}, ensure_ascii=False)
        payload = {"chat_type": "private", "sender_id": OWNER, "user_id": OWNER, "text": MSG,
                   "at_me": False, "reply_to_bot": False, "self_names": ["浮汐"]}
        reply = b.agent.maybe_handle(OWNER, payload)
        self.assertIn("已建调研任务 #1", reply)
        self.assertIn("私发给你", reply)
        it = b.tasks.get(1)
        self.assertEqual((it["kind"], it["status"], it["chat"]), ("research", "queued", OWNER))
        self.assertEqual(it["payload"]["topic"], "微信 AI 助手怎样做到全能")
        # 防空头承诺的检查用：这一轮真建了任务
        self.assertEqual([x["id"] for x in b.tasks.created_this_turn(OWNER)], [1])
        self.assertEqual(b.tasks.created_this_turn("g@chatroom"), [])
        self.assertEqual(b.tasks.created_this_turn(OWNER, now=time.time() + 600), [])
        # 路由器提示里有这个工具，群里的「调研」也能过初筛
        self.assertIn("- research:", oa.ROUTER_SYSTEM)
        self.assertTrue(oa.INTENT_HINT_RE.search("帮我调研一下"))

    def test_router_research_when_disabled_says_so(self):
        b = make_bridge()
        b.cfg.set("research_on", "关")
        b.kernel.complete.return_value = '{"mode":"act","calls":[{"tool":"research","args":{"topic":"x"}}]}'
        payload = {"chat_type": "private", "sender_id": OWNER, "user_id": OWNER, "text": "调研下 x",
                   "at_me": False, "reply_to_bot": False, "self_names": []}
        self.assertIn("没建任务", b.agent.maybe_handle(OWNER, payload))
        self.assertEqual(b.tasks.list(), [])


class DeliveryTest(unittest.TestCase):
    def _finished(self, b, **kw):
        b.research.start("AI 助手全能方案", chat=OWNER)
        b.tasks.claim(["research"], host="mbp")
        return b.tasks.finish(1, **kw)

    def test_finish_dms_summary_and_chunks(self):
        b = make_bridge()
        self._finished(b, ok=True, summary="能做，分三步。", report=REPORT, meta={"engine": "claude", "duration_s": 900})
        sent = b._sent
        self.assertTrue(all(chat == OWNER for chat, _ in sent))
        self.assertIn("【调研完成 #1】AI 助手全能方案", sent[0][1])
        self.assertIn("能做，分三步。", sent[0][1])
        self.assertIn("15 分钟", sent[0][1])
        self.assertGreater(len(sent), 2)
        self.assertTrue(sent[1][1].startswith("【报告 #1 · 1/"))
        self.assertIn("https://example.com", sent[-1][1])
        self.assertTrue(all(len(t) <= research.CHUNK + 40 for _, t in sent[1:]))
        self.assertTrue(b.tasks.get(1)["delivered"])
        # tick 不会重发
        b.research.tick()
        self.assertEqual(len(b._sent), len(sent))

    def test_failure_with_budget_error_dms_reason(self):
        b = make_bridge()
        self._finished(b, ok=False, error="额度/预算错误：HTTP 429 spend cap", budget_error=True)
        self.assertEqual(len(b._sent), 1)
        text = b._sent[0][1]
        self.assertIn("【调研失败 #1】", text)
        self.assertIn("HTTP 429", text)
        self.assertIn("没重试", text)

    def test_outside_notify_hours_waits_then_delivers(self):
        b = make_bridge(notify_hours="09:00-10:00")
        lt = time.localtime()
        in_window = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 9, 30, 0, 0, 0, -1))
        out_window = in_window + 3 * 3600
        with mock.patch("fuxi_bridge.research.time.time", return_value=out_window):
            self._finished(b, ok=True, summary="s", report="摘要：s\n\n正文")
        self.assertEqual(b._sent, [])
        self.assertFalse(b.tasks.get(1)["delivered"])
        b.research.tick(now=out_window + 60)
        self.assertEqual(b._sent, [])
        b.research.tick(now=in_window + 86400)
        self.assertEqual(len(b._sent), 2)
        self.assertIn("【调研完成 #1】", b._sent[0][1])

    def test_send_failure_retried_by_tick(self):
        b = make_bridge()
        b._fail_send = True
        self._finished(b, ok=True, summary="s", report="摘要：s\n\n正文")
        self.assertFalse(b.tasks.get(1)["delivered"])
        b._fail_send = False
        b.research.tick()
        self.assertEqual(len(b._sent), 2)
        self.assertTrue(b.tasks.get(1)["delivered"])

    def test_split_report_truncates_overlong(self):
        chunks, dropped = research.split_report("\n\n".join("段" * 1000 for _ in range(30)))
        self.assertEqual(len(chunks), research.MAX_CHUNKS)
        self.assertGreater(dropped, 0)


class CardDeliveryTest(unittest.TestCase):
    """12-07 Pulse 调研：摘要后面跟了「【报告 #1 · 1/7】…7/7」七段长文。改成卡片图 + 一句摘要。"""

    def _finished(self, b, report=REPORT, summary="能做，分三步。后面是细节。"):
        b.research.start("AI 助手全能方案", chat=OWNER)
        b.tasks.claim(["research"], host="mbp")
        return b.tasks.finish(1, ok=True, summary=summary, report=report, meta={"engine": "claude", "duration_s": 420})

    def test_cards_then_one_line_summary(self):
        b = make_bridge(cards=True)
        with mock.patch.object(research.cards, "paginate", return_value=(["## 背景\n正文", "## 来源\n[1]"], "")), \
                mock.patch.object(research.cards, "render", return_value=b"\x89PNG\r\n\x1a\nxx") as r:
            self._finished(b)
        texts = [t for _, t in b._sent]
        self.assertEqual([t.startswith("[图]research-1-") for t in texts], [True, True, False])
        self.assertEqual(texts[2], "【调研完成 #1】AI 助手全能方案\n能做，分三步。\n"
                                   "（完整报告见上面 2 张图 · Claude（WebSearch） · 7 分钟）")
        self.assertNotIn("【报告 #1", "".join(texts))
        self.assertEqual(r.call_args_list[0].args[1], "调研 #1")
        self.assertEqual([c.args[3] for c in r.call_args_list], ["浮汐 · 联网调研 · 1/2", "浮汐 · 联网调研 · 2/2"])
        self.assertTrue(b.tasks.get(1)["delivered"])

    def test_too_long_says_where_the_full_text_is(self):
        b = make_bridge(cards=True)
        with mock.patch.object(research.cards, "paginate", return_value=(["a", "b", "c"], "后" * 900)), \
                mock.patch.object(research.cards, "render", return_value=b"\x89PNG\r\n\x1a\nxx"):
            self._finished(b)
        cap = b._sent[-1][1]
        self.assertEqual(len(b._sent), 4)
        self.assertIn("报告前面部分见上面 3 张图，后面约 900 字放不下", cap)
        self.assertIn("~/.fuxi-agent/research/1/report.md", cap)
        self.assertIn("jobs/files/1.md", cap)

    def test_render_or_send_failure_falls_back_to_text(self):
        b = make_bridge(cards=True)
        with mock.patch.object(research.cards, "render", return_value=None):
            self._finished(b)
        self.assertTrue(b._sent[1][1].startswith("【报告 #1 · 1/"), "画不出：照旧分段文字")
        b = make_bridge(cards=True)
        b._fail_image = True
        with mock.patch.object(research.cards, "render", return_value=b"\x89PNG\r\n\x1a\nxx"):
            self._finished(b)
        self.assertIn("【调研完成 #1】", b._sent[0][1])
        self.assertTrue(b._sent[1][1].startswith("【报告 #1 · 1/"), "图发不出去：照旧分段文字")
        b = make_bridge(cards=False)
        with mock.patch.object(research.cards, "render") as r:
            self._finished(b)
        r.assert_not_called()

    def test_failed_job_stays_text(self):
        b = make_bridge(cards=True)
        b.research.start("x", chat=OWNER)
        b.tasks.claim(["research"], host="mbp")
        b.tasks.finish(1, ok=False, error="超时")
        self.assertEqual(len(b._sent), 1)
        self.assertIn("【调研失败 #1】", b._sent[0][1])

    @unittest.skipUnless(research.cards._font_path(), "没有中文字体")
    def test_paginate_real_layout(self):
        long = "摘要：结论一句。\n\n" + "\n\n".join(
            f"## 第 {k} 节\n" + "\n".join(f"- 第 {i} 条：" + "内容" * 40 for i in range(12)) for k in range(20))
        pages, rest = research.cards.paginate(long, max_pages=3)
        self.assertEqual(len(pages), 3)
        self.assertTrue(rest.strip())
        self.assertTrue(all(research.cards.height(p) <= research.cards.MAX_HEIGHT for p in pages))
        joined = "\n".join(pages)
        self.assertIn("第 0 节", joined)
        self.assertNotIn("第 19 节", joined)
        self.assertIn("第 19 节", rest)
        # 一节跨两张：第二张开头补「小节标题（续）」
        one = "## 唯一一节\n\n" + "\n\n".join("内容" * 300 for _ in range(14))
        pages, rest = research.cards.paginate(one, max_pages=3)
        self.assertGreater(len(pages), 1)
        self.assertEqual(rest, "")
        self.assertTrue(pages[1].startswith("## 唯一一节（续）"))
        short_pages, short_rest = research.cards.paginate(REPORT)
        self.assertEqual((len(short_pages), short_rest), (1, ""))
        self.assertIn("来源", short_pages[0])


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TasksApiTest(unittest.TestCase):
    def test_claim_heartbeat_finish_over_http(self):
        b = make_bridge()
        b.work = b._dir
        port = free_port()
        env = {"FUXI_API_TOKEN": "tok", "FUXI_API_HOST": "127.0.0.1", "FUXI_API_PORT": str(port)}
        with mock.patch.dict(os.environ, env):
            threading.Thread(target=api.serve, args=(b,), daemon=True).start()
            for _ in range(100):
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
                    break
                except OSError:
                    time.sleep(0.02)

        def req(method, path, body=None, token="tok"):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            h = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
            c.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=h)
            r = c.getresponse()
            out = json.loads(r.read() or b"{}")
            c.close()
            return r.status, out

        self.assertEqual(req("POST", "/tasks/claim", {"kinds": ["research"]}, token="bad")[0], 401)
        self.assertIsNone(req("POST", "/tasks/claim", {"kinds": ["research"], "wait": 0})[1]["job"])
        b.research.start("固态电池", chat=OWNER)
        code, out = req("POST", "/tasks/claim", {"kinds": ["research"], "host": "mbp", "wait": 1})
        self.assertEqual(code, 200)
        self.assertEqual(out["job"]["id"], 1)
        self.assertNotIn("chat", out["job"])
        code, out = req("POST", "/tasks/1/heartbeat", {"stage": "在搜"})
        self.assertEqual((code, out["cancelled"]), (200, False))
        code, out = req("POST", "/tasks/1/finish", {"ok": True, "summary": "固态电池还早", "report": "摘要：还早\n\n正文",
                                                    "meta": {"engine": "claude", "duration_s": 120}})
        self.assertEqual((code, out["status"]), (200, "done"))
        self.assertIn("【调研完成 #1】", b._sent[0][1])
        self.assertEqual(req("GET", "/tasks")[1]["items"][0]["status"], "done")
        self.assertEqual(req("GET", "/tasks/1")[1]["item"]["summary"], "固态电池还早")
        self.assertEqual(req("POST", "/tasks/9/heartbeat", {})[0], 404)


if __name__ == "__main__":
    unittest.main()
