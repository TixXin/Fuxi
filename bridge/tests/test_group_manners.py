"""第二档（2026-12-06 群聊和私聊复盘）：群里少说、说短、不外露管理输出；@ 出错补回；夜里进群早上欢迎；
主人的解答记进问答；私聊去重、群反馈交给分诊卡、卡片说人话；每周自检。合成数据。"""

import os
import tempfile
import time
import unittest
from unittest import mock

from fuxi_bridge import autopilot as ap_mod
from fuxi_bridge import feedback as fb
from fuxi_bridge import outreach, owneranswers, selfcheck, settings
from fuxi_bridge.app import Bridge
from fuxi_bridge.messages import Message
from fuxi_bridge.remote_agent import wechat_plain
from fuxi_bridge.replying import tidy_bubbles

G = "g@chatroom"
NOW = time.time()


def msg(text, sender="wxid_u1", t=NOW, n=1, self_=False, source="", quote=None, mtype="text", chat=G):
    return Message(chat=chat, local_id=n, sort_seq=n, type=mtype, sender=sender, is_self=self_, create_time=int(t),
                   text=text, source=source, shard="m0", quote=quote or {})


def at_bot(text, n=1, t=NOW, sender="wxid_u1"):
    return msg(text, sender=sender, n=n, t=t, source="<msgsource><atuserlist><![CDATA[wxid_bot]]></atuserlist></msgsource>")


def bare_bridge():
    b = object.__new__(Bridge)
    b.cfg = settings.Settings(os.path.join(tempfile.mkdtemp(), "s.json"), {})
    b.self_wxid = "wxid_bot"
    b.masters = ["wxid_owner"]
    b.names_cache = {G: "浮屿用户交流群", "wxid_owner": "煜哥 - tixxin"}
    b.self_names = lambda chat: ["浮汐"]
    return b


class BubbleTest(unittest.TestCase):
    def test_emoji_bubbles_join_text_in_groups_only(self):
        self.assertEqual(tidy_bubbles(["这条我记下了", "🥺"], True), ["这条我记下了 🥺"])
        self.assertEqual(tidy_bubbles(["a", "b", "c", "d"], True), ["a", "b", "c\nd"])
        self.assertEqual(tidy_bubbles(["好", "~~"], False), ["好", "~~"])


class SettleTest(unittest.TestCase):
    def setUp(self):
        self.b = bare_bridge()
        self.b.settle, self.b.group_settle, self.b.group_burst = 1.5, 3.5, 12.0
        self.b.pending, self.b.pending_first = {}, {}

    def test_unaddressed_waits_for_the_burst_to_end(self):
        self.b.pending[G] = [msg("还有一个问题")]
        self.b.pending_first[G] = 100.0
        self.assertFalse(self.b._settled(G, 5, 105))
        self.assertTrue(self.b._settled(G, 12, 112))
        self.assertTrue(self.b._settled(G, 5, 100 + 46), "最多等 45 秒")

    def test_addressed_full_sentence_goes_fast_but_half_sentence_waits(self):
        self.b.pending[G] = [at_bot("@浮汐 歌词怎么不显示了")]
        self.b.pending_first[G] = 100.0
        self.assertTrue(self.b._settled(G, 4, 104))
        self.b.pending[G] = [at_bot("@浮汐 在吗")]
        self.assertFalse(self.b._settled(G, 4, 104))
        self.assertTrue(self.b._settled("wxid_x", 2, 104), "私聊照旧")


class CommandRouteTest(unittest.TestCase):
    def test_group_command_result_goes_to_owner_dm(self):
        b = bare_bridge()
        b.control = mock.Mock(handle=mock.Mock(return_value="最近 7 天的反馈：…"))
        b.send = mock.Mock(return_value=mock.Mock(error=""))
        b.is_feedback_group = lambda c: c == G
        b.is_assistant_group = lambda c: False
        b._control_hashes = []
        b._run_command("/反馈", G, msg("/反馈", sender="wxid_owner"))
        job = b.send.call_args.args[0]
        self.assertEqual(job.chat, "wxid_owner")
        self.assertTrue(job.text.startswith("（你在「浮屿用户交流群」发的 /反馈，结果私聊给你）"))
        b._run_command("/状态", "wxid_owner", None)
        self.assertEqual(b.send.call_args.args[0].chat, "wxid_owner")


class MissedRetryTest(unittest.TestCase):
    def test_retry_once_on_transient_failure(self):
        b = bare_bridge()
        tr = mock.Mock(replies=[], reason="内核出错：502")
        batch = [at_bot("@浮汐 插件语言怎么跟设置走")]
        with mock.patch("fuxi_bridge.app.threading.Timer") as timer:
            b._retry_missed(G, batch, tr)
            b._retry_missed(G, batch, tr)
        self.assertEqual(timer.call_count, 1, "同一条只补一次")
        self.assertEqual(len(b.missed), 2)
        with mock.patch("fuxi_bridge.app.threading.Timer") as timer:
            b._retry_missed(G, [at_bot("@浮汐 谢谢你", n=2)], mock.Mock(replies=[], reason="内核决定不回：寒暄"))
            b._retry_missed(G, [msg("随便聊聊", n=3)], tr)
        timer.assert_not_called()


class TalkBudgetTest(unittest.TestCase):
    def test_budget_follows_group_activity(self):
        b = bare_bridge()
        b.reader = mock.Mock()
        users = [msg(f"群友{i}", n=i, t=NOW - 1200 + i * 60) for i in range(6)]
        # 3 轮间隔 > 30s 的主动发言：群友 6 句、浮汐主动 3 轮 → 到 50% 上限
        b.reader.history.return_value = users + [msg("浮汐", self_=True, n=10 + i, t=NOW - 500 + i * 120) for i in range(3)]
        self.assertFalse(b._talk_budget_ok(G), "群友 6 句、浮汐主动 3 轮：到 50% 了")
        # 同一轮拆出 3 个气泡（间隔 7 秒）只算 1 轮，不会虚增爆额度
        b.reader.history.return_value = users + [msg("浮汐气泡", self_=True, n=20 + i, t=NOW - 200 + i * 7) for i in range(3)]
        self.assertTrue(b._talk_budget_ok(G), "同轮多气泡应合并算 1 轮")
        # 被 @ / 引用引发的多轮被动回复 + 欢迎新人，都不占主动开口额度
        passive_hist = [
            msg("进群系统通知", n=1, t=NOW - 900, mtype="system"),
            msg("@新人 欢迎进群", self_=True, n=2, t=NOW - 850),
        ]
        for i in range(5):
            base = NOW - 700 + i * 100
            passive_hist.extend([
                at_bot(f"@浮汐 问题{i}", n=10 + i * 3, t=base),
                msg(f"答复{i}-1", self_=True, n=11 + i * 3, t=base + 10),
                msg(f"答复{i}-2", self_=True, n=12 + i * 3, t=base + 17),
            ])
        passive_hist.append(msg("新群友没艾特报问题", n=50, t=NOW - 10))
        b.reader.history.return_value = passive_hist
        self.assertTrue(b._talk_budget_ok(G), "被 @ 被动回复和欢迎新人不应占满主动开口额度")
        # 没人说话也至少留 3 轮
        b.reader.history.return_value = [msg("浮汐", self_=True, n=30 + i, t=NOW - 300 + i * 120) for i in range(2)]
        self.assertTrue(b._talk_budget_ok(G), "没人说话也留 3 轮")
        b.cfg.set("group_talk_ratio", 0)
        b.reader.history.return_value = [msg("浮汐", self_=True, n=40 + i, t=NOW - 1000 + i * 60) for i in range(9)]
        self.assertTrue(b._talk_budget_ok(G))

    def test_manners_name_the_owner(self):
        b = bare_bridge()
        self.assertIn("称呼开发者用「煜哥」，绝不叫「主人」", b._group_manners())


class OwnerNotifyTest(unittest.TestCase):
    def test_same_notice_once_in_ten_minutes(self):
        b = bare_bridge()
        b.cfg.set("owner_notify_hours", "")
        b.tell_owner = mock.Mock()
        b.notify_owner("🤖 FB-51 的 PR #1 CI 没过", now=NOW)
        b.notify_owner("🤖 FB-51 的 PR #1  CI 没过", now=NOW + 60)
        b.notify_owner("🤖 FB-51 的 PR #1 CI 没过", now=NOW + 700)
        self.assertEqual(b.tell_owner.call_count, 2)

    def test_feedback_dm_left_to_triage_card(self):
        b = bare_bridge()
        b.autopilot = mock.Mock(mode=mock.Mock(return_value="beta"))
        self.assertTrue(b._autopilot_takes({"category": "bug"}))
        self.assertFalse(b._autopilot_takes({"category": "question"}))
        b.autopilot.mode.return_value = "off"
        self.assertFalse(b._autopilot_takes({"category": "bug"}))


class CardTest(unittest.TestCase):
    def test_plain_reason(self):
        raw = ("自动驾驶出错：fetch 失败：fatal: unable to access 'https://github.com/TixXin/Fuyu.git/': "
               "LibreSSL SSL_connect: SSL_ERROR_SYSCALL in connection to github.com:443")
        self.assertEqual(ap_mod.plain_reason(raw), "自动驾驶出错：连不上 GitHub（网络抖动），不是代码的问题")
        self.assertNotIn("verdict", ap_mod.plain_reason('审查没过：{"verdict": "request_changes", "summary": "' + "x" * 50 + '"}'))

    def test_card_head_follows_decision(self):
        from tests.test_autopilot import FakeBridge, item
        b = FakeBridge([item()])
        it = b.feedback.get(51)
        card = b.autopilot.card(it, {"gate": "propose", "decided": "go", "triage": {}})
        self.assertTrue(card.startswith("🤖 FB-51 分诊：已开工（决策 agent 判的）"))
        self.assertTrue(b.autopilot.card(it, {"gate": "propose", "triage": {}}).startswith("🤖 FB-51 分诊：先问你"))

    def test_remote_reply_is_plain(self):
        self.assertEqual(wechat_plain("结论**建议合并**。\n## 风险\n- 小\n\n✓"), "结论建议合并。\n风险\n- 小")


class DigestTest(unittest.TestCase):
    def test_open_only(self):
        f = fb.Feedback(tempfile.mkdtemp(), complete=None)
        base = {"category": "bug", "detail": "", "platform": "", "first_seen": NOW, "last_seen": NOW, "count": 1,
                "reporters": [], "quotes": [], "issue": None, "chats": [G]}
        f.items = [{**base, "id": 1, "title": "修好了的", "status": "fixed"},
                   {**base, "id": 2, "title": "还没修的", "status": "new"}]
        d = f.digest(since=NOW - 60, open_only=True)
        self.assertIn("还没修的", d)
        self.assertNotIn("修好了的", d)
        self.assertIn("另有 1 条已修好或已解答", d)
        self.assertIn("修好了的", f.digest(since=NOW - 60))


class WelcomeNightTest(unittest.TestCase):
    def test_no_welcome_while_offline(self):
        b = mock.Mock()
        b.cfg = {"outreach": True, "feedback_groups": [G], "quiet": "", "open_hours": ""}
        b.paused = False
        b.night.active.return_value = True
        o = object.__new__(outreach.Outreach)
        o.b = b
        o._welcome_due = mock.Mock()
        o._idle_due = mock.Mock()
        o.tick(NOW)
        o._welcome_due.assert_not_called()
        b.night.active.return_value = False
        o.tick(NOW)
        o._welcome_due.assert_called_once()


class OwnerAnswersTest(unittest.TestCase):
    def make(self, model='{"keep": true, "q": "通知怎么显示消息内容？", "a": "设置 → 通知 → 打开「显示内容」"}'):
        b = mock.Mock()
        b.cfg = {"learn_owner_answers": True}
        b.masters = ["wxid_owner"]
        b.self_wxid = "wxid_bot"
        b.pool = None
        b.feedback.complete = mock.Mock(return_value=model)
        b.knowledge.faq_list.return_value = []
        return b, owneranswers.OwnerAnswers(b)

    def test_quote_reply_is_learned(self):
        b, oa = self.make()
        q = {"sender": "wxid_u1", "name": "小林", "text": "通知怎么看不到内容？"}
        oa.observe(msg("设置里通知那页打开显示内容就行", sender="wxid_owner", quote=q, mtype="quote"),
                   "设置里通知那页打开显示内容就行", "owner")
        b.knowledge.faq_save.assert_called_once_with("通知怎么显示消息内容？", "设置 → 通知 → 打开「显示内容」")
        self.assertEqual(oa.saved_since(NOW - 60), 1)

    def test_at_reply_after_question_and_skips(self):
        b, oa = self.make()
        oa.observe(msg("微信多开的话是用不了吗", sender="wxid_u2", t=NOW - 300), "微信多开的话是用不了吗", "")
        src = "<msgsource><atuserlist><![CDATA[wxid_u2]]></atuserlist></msgsource>"
        oa.observe(msg("@阿杰 多开只认第一个微信窗口", sender="wxid_owner", source=src), "@阿杰 多开只认第一个微信窗口", "owner")
        self.assertIn("微信多开的话是用不了吗", b.feedback.complete.call_args.args[1])
        b2, oa2 = self.make(model='{"keep": false}')
        oa2.observe(msg("在修了", sender="wxid_owner", quote={"sender": "wxid_u1", "text": "这个能修吗？"}, mtype="quote"),
                    "在修了", "owner")
        b2.feedback.complete.assert_not_called()   # 太短，不问模型
        b3, oa3 = self.make()
        b3.knowledge.faq_list.return_value = [{"q": "通知怎么显示消息内容"}]
        oa3.observe(msg("设置里通知那页打开显示内容就行", sender="wxid_owner",
                        quote={"sender": "wxid_u1", "text": "通知怎么看不到内容？"}, mtype="quote"), "x", "owner")
        b3.knowledge.faq_save.assert_not_called()   # 已有同一个问题


class SelfCheckTest(unittest.TestCase):
    def test_report(self):
        b = mock.Mock()
        b.cfg = {"feedback_groups": [G], "selfcheck_weekly": True}
        b.masters = ["wxid_owner"]
        b.self_wxid = "wxid_bot"
        b.self_names = lambda chat: ["浮汐"]
        b.name_of = lambda c: "浮屿用户交流群" if c == G else c
        b.owner_chat.return_value = "wxid_owner"
        t0 = NOW - 3 * 86400
        group = [
            at_bot("@浮汐 歌词怎么不显示", n=1, t=t0),
            msg("@小林 设置里开一下", sender="wxid_bot", self_=True, n=2, t=t0 + 20,
                source="<msgsource><atuserlist><![CDATA[wxid_u1]]></atuserlist></msgsource>"),
            at_bot("@浮汐 插件语言跟不跟设置", n=3, t=t0 + 600, sender="wxid_u2"),
            msg("群友闲聊", sender="wxid_u3", n=4, t=t0 + 700),
            msg("最新正式版是 v0.3.14", sender="wxid_bot", self_=True, n=5, t=t0 + 4000),
            msg("你傻了？刚发了 v0.3.15", sender="wxid_owner", n=6, t=t0 + 4060),
        ]
        dm = [msg("🤖 卡片", sender="wxid_bot", self_=True, n=i, chat="wxid_owner") for i in range(14)]
        b.reader.history.side_effect = lambda chat, since: group if chat == G else dm
        b.missed = [{"ts": NOW - 100, "reason": "内核出错：502"}]
        b.owner_answers.saved_since.return_value = 2
        sc = selfcheck.SelfCheck(b, os.path.join(tempfile.mkdtemp(), "sc.json"))
        r = sc.report(NOW)
        self.assertIn("群友 3 句（3 人），浮汐 2 句", r)
        self.assertIn("@ 浮汐 2 次，30 分钟内回了 1 次，没回上：", r)
        self.assertIn("被你纠正 1 次", r)
        self.assertIn("出错没回上的 @：内核出错：502 1 次", r)
        self.assertIn("浮汐发给你 14 条（每天 2 条），你发了 0 条", r)
        self.assertIn("记了 2 条问答", r)

    def test_weekly_slot(self):
        mon = time.mktime((2026, 12, 7, 10, 5, 0, 0, 0, -1))   # 2026-12-07 周一
        self.assertEqual(selfcheck.slot_before(mon), time.mktime((2026, 12, 7, 10, 0, 0, 0, 0, -1)))
        b = mock.Mock()
        b.cfg = {"selfcheck_weekly": True}
        b.halted = ""
        sc = selfcheck.SelfCheck(b, os.path.join(tempfile.mkdtemp(), "sc.json"))
        sc.report = mock.Mock(return_value="自检")
        sc.tick(mon)
        sc.tick(mon + 60)
        b.notify_owner.assert_called_once_with("自检")



class AckEchoTest(unittest.TestCase):
    def test_answer_after_ack_drops_its_own_greeting(self):
        from fuxi_bridge.replying import strip_ack_echo
        r = strip_ack_echo({"action": "reply", "bubbles": ["看到了，设置里那条「快速添加待办」写着……", "第二句"]})
        self.assertEqual(r["bubbles"], ["设置里那条「快速添加待办」写着……", "第二句"])
        self.assertEqual(strip_ack_echo({"action": "reply", "reply": "收到！这个是全局快捷键"})["reply"], "这个是全局快捷键")
        same = {"action": "reply", "bubbles": ["看到了"]}
        self.assertIs(strip_ack_echo(same), same, "只剩问候就别删")
        other = {"action": "reply", "bubbles": ["这个确实是个漏收的问题"]}
        self.assertIs(strip_ack_echo(other), other)


class UnseenVideoGuardTest(unittest.TestCase):
    def test_skipped_video_triggers_unseen_video_guard_on_followup(self):
        from fuxi_bridge.app import Bridge
        from fuxi_bridge.messages import Message

        b = object.__new__(Bridge)
        vid = Message(chat="g@chatroom", local_id=1, sort_seq=1, type="video", sender="u1",
                      is_self=False, create_time=1000, text="[视频 18秒]", source="", shard="m0")
        b._remember_skipped_media("g@chatroom", [vid], now=1000.0)

        txt = Message(chat="g@chatroom", local_id=2, sort_seq=2, type="text", sender="u1",
                      is_self=False, create_time=1020, text="@浮汐 这是我录制的动效", source="", shard="m0")
        payload = {"chat_type": "group", "sender_id": "u1", "text": txt.text}
        self.assertTrue(b._has_unseen_video("g@chatroom", [txt], payload, now=1020.0))
        # 消费一次后不再重复触发
        self.assertFalse(b._has_unseen_video("g@chatroom", [txt], payload, now=1030.0))


if __name__ == "__main__":
    unittest.main()
