"""群反馈 5 分钟静默后触发 Mac Orca 专属 agy 会话整理建单：服务端状态机、游标、防回环、与自动驾驶/回群通知联动。"""

import os
import tempfile
import time
import unittest
from unittest import mock

from fuxi_bridge import autopilot as ap_mod
from fuxi_bridge import feedback as fb
from fuxi_bridge import handlers, intake, issues, outreach, settings

G = "58017233233@chatroom"
DAY = time.mktime((2026, 12, 9, 10, 0, 0, 0, 0, -1))


def make_bridge():
    d = tempfile.mkdtemp()
    b = mock.Mock()
    b.self_wxid = "wxid_bot"
    b.paused = False
    b.night = None
    b.cfg = settings.Settings(os.path.join(d, "settings.json"), {})
    b.cfg.set("feedback_groups", G)
    b.cfg.set("intake_enabled", "开")
    b.cfg.set("intake_settle_min", "5")
    b.cfg.set("issue_notify", "开")
    b.is_feedback_group = lambda c: c == G
    b._allowed_chat = lambda c: c == G
    b.name_of = lambda c: "浮屿用户交流群" if c == G else c
    b.owner_chat = lambda: "wxid_owner"
    b.sent = []
    b.owner_notes = []

    def fake_send(job):
        job.ok = True
        job.error = ""
        b.sent.append(job)
        return job

    b.send = mock.Mock(side_effect=fake_send)
    b.notify_owner = mock.Mock(side_effect=lambda text, now=None, ref=None: b.owner_notes.append(text))
    b.reader = mock.Mock()
    b.reader.member_name = lambda chat, wxid: {"u1": "李斯文", "u2": "zhanchen"}.get(wxid, "")
    b.fuyu = type("F", (), {"repo": "TixXin/Fuyu", "issues": {}, "fixes_for": staticmethod(lambda n: [])})()
    b.feedback = fb.Feedback(os.path.join(d, "feedback"), complete=None, fuyu=None)
    b.outreach = outreach.Outreach(b, os.path.join(d, "outreach"))
    b.intake = intake.FeedbackIntake(b, os.path.join(d, "feedback"))
    b.autopilot = ap_mod.Autopilot(b, os.path.join(d, "autopilot.json"))
    return b


def fb_item(iid, title, sender="u1", name="李斯文", ts=DAY, **kw):
    base = {
        "id": iid, "category": "bug", "title": title, "detail": title,
        "platform": "Windows", "status": "new", "first_seen": ts, "last_seen": ts,
        "count": 1, "reporters": [{"wxid": sender, "name": name}],
        "quotes": [f"10:00 {name}：{title}"], "issue": None, "issue_score": 0, "chats": [G],
    }
    return {**base, **kw}


class IntakeSettleAndFilterTest(unittest.TestCase):
    def test_five_minute_settle_ignores_unrelated_chatter_and_acks(self):
        b = make_bridge()
        b.intake.state["cursor_ts"] = DAY - 60
        b.feedback.items = [fb_item(100, "微信二次消息不再提醒", sender="u1", name="李斯文", ts=DAY)]
        b.feedback.add("m1", DAY, G, "u1", "李斯文", "微信二次消息不再提醒")

        # 2 分钟时仍在静默等待
        p1 = b.intake.poll(DAY + 120)
        self.assertFalse(p1["ready"])
        self.assertEqual(p1["reason"], "settling")

        # 3 分钟时原反馈人补充短句：顺延 5 分钟计时
        b.feedback.add("m2", DAY + 180, G, "u1", "李斯文", "Windows系统")
        p2 = b.intake.poll(DAY + 360)
        self.assertFalse(p2["ready"])
        self.assertEqual(p2["reason"], "settling")

        # 4 分钟时无关群友闲聊：不重置原反馈人的 5 分钟计时
        b.feedback.add("m3", DAY + 420, G, "u9", "路人", "今天下雪了真冷")
        # 距 u1 最后补充（DAY+180）满 5 分钟（DAY+485）立刻就绪
        p3 = b.intake.poll(DAY + 485)
        self.assertTrue(p3["ready"])
        self.assertEqual(p3["item_ids"], [100])

    def test_ack_only_after_cursor_does_not_trigger_new_round(self):
        b = make_bridge()
        b.intake.state["cursor_ts"] = DAY
        b.feedback.add("m1", DAY + 10, G, "u1", "李斯文", "收到 666 谢谢")
        b.feedback.add("m2", DAY + 20, G, "bot", "浮汐", "不客气", role="bot")
        p = b.intake.poll(DAY + 600)
        self.assertFalse(p["ready"])
        self.assertEqual(p["reason"], "idle")

    def test_max_wait_cap_triggers_even_during_continuous_discussion(self):
        b = make_bridge()
        b.intake.state["cursor_ts"] = DAY - 60
        b.feedback.items = [fb_item(100, "双屏吸附问题", sender="u1", name="李斯文", ts=DAY)]
        # 反馈人每隔 2 分钟发一条补充，一直持续 16 分钟
        for k in range(1, 9):
            b.feedback.add(f"m{k}", DAY + k * 120, G, "u1", "李斯文", f"再补一个细节 {k}")
        p = b.intake.poll(DAY + 16 * 60)
        self.assertTrue(p["ready"])
        self.assertEqual(p["reason"], "max_wait")

    def test_unclassified_tech_signal_triggers_without_fb_item(self):
        b = make_bridge()
        b.intake.state["cursor_ts"] = DAY
        b.feedback.add("m1", DAY + 30, G, "u1", "李斯文", "这是 BrimDeck 和 PecoFence 的内存优化思路，WebView2 TrySuspend 可参考")
        self.assertFalse(b.intake.poll(DAY + 180)["ready"])
        p = b.intake.poll(DAY + 360)
        self.assertTrue(p["ready"])
        self.assertEqual(p["signal_count"], 1)


class IntakeLifecycleAndCoordinationTest(unittest.TestCase):
    def test_claim_finish_merges_primary_and_split_notifications(self):
        b = make_bridge()
        b.intake.state["cursor_ts"] = DAY - 60
        b.feedback.items = [
            fb_item(99, "GLM 用量显示为 MCP", sender="u2", name="zhanchen", ts=DAY),
            fb_item(100, "微信二次消息不提醒", sender="u1", name="李斯文", ts=DAY + 10),
        ]
        b.feedback.add("m0", DAY - 120, G, "u2", "zhanchen", "前文上下文消息")
        b.feedback.add("m1", DAY, G, "u2", "zhanchen", "GLM 为啥显示 MCP")
        b.feedback.add("m2", DAY + 10, G, "u1", "李斯文", "微信二次消息不提醒")

        c = b.intake.claim(session_id="orca_session_id:abc", now=DAY + 400)
        self.assertTrue(c["claimed"])
        self.assertEqual([x["id"] for x in c["items"]], [100, 99])
        self.assertTrue(any(m["kind"] == "context" for m in c["messages"]))
        self.assertTrue(any(m["kind"] == "new" for m in c["messages"]))

        # 运行期间拒绝并发 claim
        c2 = b.intake.claim(session_id="orca_session_id:def", now=DAY + 410)
        self.assertFalse(c2["claimed"])
        self.assertEqual(c2["reason"], "running")

        # 模拟 agy 建主单 + 拆单后 finish
        b.feedback.get(99)["issue"] = 1833
        b.feedback.get(99)["status"] = "known"
        b.feedback.get(100)["issue"] = 1832
        b.feedback.get(100)["status"] = "known"
        fin = b.intake.finish(c["batch_id"], {
            "until_ts": c["until_ts"],
            "summary": "新建 3 个 issue",
            "created": ["#1832", "#1833", "#1836"],
            "processed_fb_ids": [99, 100],
            "notifications": [
                {"fb_id": 99, "issue": 1833, "title": "GLM 用量优先展示主 Token 额度", "url": "https://github.com/TixXin/Fuyu/issues/1833"},
                {"fb_id": 99, "issue": 1836, "title": "收起态用量环开关全开但仅打开 Claude 显示", "url": "https://github.com/TixXin/Fuyu/issues/1836"},
                {"fb_id": 100, "issue": 1832, "title": "微信二次消息不再触发岛通知", "url": "https://github.com/TixXin/Fuyu/issues/1832"},
            ],
        }, now=DAY + 500)
        self.assertEqual(fin["queued_notifications"], 3)
        self.assertTrue(b.owner_notes and "Orca 群反馈自动整理建单完成" in b.owner_notes[-1])

        # 25 秒后 outreach 发出：zhanchen 合并 1 条（2 个单），李斯文 1 条（1 个单）
        b.outreach.tick(DAY + 540)
        self.assertEqual(len(b.sent), 2)
        by_at = {j.at: j.text for j in b.sent}
        self.assertIn("zhanchen", by_at)
        self.assertIn("#1833", by_at["zhanchen"])
        self.assertIn("#1836", by_at["zhanchen"])
        self.assertIn("李斯文", by_at)
        self.assertIn("#1832", by_at["李斯文"])

        # 完成后游标已推进，无新消息时不再触发
        self.assertFalse(b.intake.poll(DAY + 900)["ready"])

    def test_autopilot_yields_wechat_triage_when_intake_enabled(self):
        b = make_bridge()
        b.feedback.items = [fb_item(100, "新问题", ts=DAY)]
        q = b.autopilot.queue(DAY + 600)
        self.assertEqual(q["triage"], [], "开启 Orca 自动整理建单时自动驾驶不抢跑群反馈分诊")

        b.cfg.set("intake_enabled", "关")
        q2 = b.autopilot.queue(DAY + 600)
        self.assertEqual([x["id"] for x in q2["triage"]], [100])

    def test_issue_api_no_notify_suppresses_immediate_outreach(self):
        b = make_bridge()
        it = fb_item(100, "微信二次消息不提醒", ts=DAY)
        b.feedback.items = [it]
        gh = mock.Mock()
        gh.create.return_value = {"number": 1832, "html_url": "https://github.com/TixXin/Fuyu/issues/1832"}
        gh.repo_of.return_value = "TixXin/Fuyu"
        b.fixflow = issues.FixFlow(b.feedback, gh, on_issue_created=b.outreach.on_issue_created)

        res = handlers.feedback_autopilot(b, 100, "issue", {"notify": False})
        self.assertEqual(res["issue"], 1832)
        self.assertEqual(b.outreach.state["issue_notices"], {}, "notify=false 时不提前入队回群通知")

    def test_fail_backoff_and_daily_cap(self):
        b = make_bridge()
        b.intake.state["cursor_ts"] = DAY - 60
        b.feedback.items = [fb_item(100, "问题", ts=DAY)]
        c = b.intake.claim(now=DAY + 400)
        self.assertTrue(c["claimed"])
        res = b.intake.fail(c["batch_id"], "Orca 超时", now=DAY + 420)
        self.assertEqual(res["fail_streak"], 1)
        p = b.intake.poll(DAY + 430)
        self.assertFalse(p["ready"])
        self.assertEqual(p["reason"], "backoff")

        # 到达每日上限后暂停自动触发
        b.intake.state["next_retry_at"] = 0
        b.cfg.set("intake_daily_cap", "1")
        b.intake.state["daily"] = {fb._day(DAY + 1000): 1}
        p2 = b.intake.poll(DAY + 1000)
        self.assertFalse(p2["ready"])
        self.assertEqual(p2["reason"], "daily_cap")


if __name__ == "__main__":
    unittest.main()
