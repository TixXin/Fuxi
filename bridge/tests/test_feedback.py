"""群反馈收集（F1）：收集、识别补写、模型整理并合并、反查反馈人、查重、摘要、群小结、定时。合成数据，不联网。"""

import json
import os
import tempfile
import time
import unittest

from fuxi_bridge import feedback as fb

DAY = time.mktime((2026, 11, 24, 0, 0, 0, 0, 0, -1))   # 本地时间 2026-11-24 00:00


class FakeFuyu:
    def find(self, text, k=1):
        if "闪退" in text:
            return [(0.3, {"number": 1234, "title": "设置页闪退", "state": "closed"}),
                    (0.2, {"number": 77, "title": "设置页卡顿", "state": "open"})]
        return [(0.1, {"number": 1, "title": "无关", "state": "open"})]

    def status(self, n):
        return "#1234「设置页闪退」已修复：PR #1235 合并于 2026-11-23，包含在 v0.3.13（2026-11-23 发布）"


class FakeModel:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.prompts = []

    def __call__(self, system, text):
        self.prompts.append((system, text))
        return self.answers.pop(0)


def make(model):
    return fb.Feedback(tempfile.mkdtemp(), complete=model, fuyu=FakeFuyu())


def add(f, n, text, sender="wxid_a", name="小明", role="", ts=None):
    f.add(f"g:{n}", ts or DAY + 9 * 3600 + n * 60, "g@chatroom", sender, name, text, role)


class CollectTest(unittest.TestCase):
    def test_classify_merge_and_reporters(self):
        model = FakeModel(
            json.dumps({"items": [
                {"ref": None, "category": "bug", "title": "设置页一打开就闪退", "detail": "Windows 11，v0.3.12",
                 "platform": "Windows", "messages": [1, 2], "answered": False},
                {"ref": None, "category": "question", "title": "怎么关掉开机自启", "messages": [3, 4],
                 "answered": True},
                {"category": "chat", "title": "闲聊"},          # 非法类别丢掉
            ]}),
            json.dumps({"matches": [{"id": 1, "issue": 1234}, {"id": 2, "issue": 999}]}),   # 999 不在候选里，丢掉
            "好的：" + json.dumps({"items": [{"ref": 1, "category": "bug", "title": "设置页闪退",
                                             "messages": [1], "answered": False}]}))
        f = make(model)
        add(f, 1, "设置页一点就闪退了")
        add(f, 2, "我也是，Windows 11", sender="wxid_b", name="小红")
        add(f, 3, "开机自启在哪关", sender="wxid_c", name="小刚")
        add(f, 4, "设置 → 通用 → 开机自启", sender="wxid_me", name="煜哥", role="owner")
        f.annotate("g:1", "设置页一点就闪退了（图片内容：报错弹窗）")
        msg = f.classify(now=DAY + 12 * 3600)
        self.assertIn("新反馈 2 条", msg)
        self.assertIn("报错弹窗", model.prompts[0][1], "识别补写要替换原文")
        self.assertIn("煜哥（主人）", model.prompts[0][1])
        bug, q = f.items
        self.assertEqual((bug["id"], bug["status"], bug["issue"]), (1, "known", 1234))
        self.assertEqual([r["name"] for r in bug["reporters"]], ["小明", "小红"])
        self.assertEqual(q["status"], "answered")
        self.assertEqual([r["wxid"] for r in q["reporters"]], ["wxid_c"], "主人不算反馈人")
        # 第二轮：只交新消息，并入已有条目
        self.assertEqual(f.classify(now=DAY + 12 * 3600), "没有新消息")
        add(f, 10, "又闪退了", sender="wxid_d", name="小李")
        f.classify(now=DAY + 13 * 3600)
        self.assertEqual(len(f.items), 2)
        self.assertEqual(len(f.items[0]["reporters"]), 3)
        self.assertIn("#1 [bug] 设置页一打开就闪退", model.prompts[2][0], "已有条目要给模型看")
        self.assertIn("候选 #1234（已关闭）设置页闪退", model.prompts[1][1])
        self.assertNotIn("怎么关掉开机自启", model.prompts[1][1], "提问不去对 issue")
        # 落盘后重新加载
        again = fb.Feedback(f.root, complete=model, fuyu=FakeFuyu())
        self.assertEqual(len(again.items), 2)
        self.assertEqual(again.meta["next_id"], 3)

    def test_bad_model_output_keeps_messages(self):
        f = make(FakeModel("我不知道", json.dumps({"items": []})))
        add(f, 1, "有个问题")
        with self.assertRaises(ValueError):
            f.classify(now=DAY + 12 * 3600)
        self.assertIn("上次出错", f.brief())
        self.assertIn("整理了 1 条", f.classify(now=DAY + 12 * 3600), "失败的批次下次重来")

    def test_recent_messages_wait(self):
        f = make(FakeModel())
        add(f, 1, "刚发的", ts=time.time())
        self.assertEqual(f.classify(), "没有新消息", "30 秒内的消息可能还在补识别")


class MatchTest(unittest.TestCase):
    def item(self):
        return {"id": 5, "category": "bug", "title": "设置页闪退", "detail": "", "status": "new", "issue": None,
                "quotes": ["09:00 小明：设置页闪退"]}

    def test_model_says_no_match(self):
        f = make(FakeModel(json.dumps({"matches": [{"id": 5, "issue": None}]})))
        it = self.item()
        f._match([it])
        self.assertIsNone(it["issue"])
        self.assertEqual(it["status"], "new")

    def test_model_fails_falls_back_to_high_lexical_only(self):
        f = make(FakeModel("坏了"))
        it = self.item()
        f._match([it])
        self.assertIsNone(it["issue"], "字面分 0.3 不够 0.5，不配")


class FixedBeforeTest(unittest.TestCase):
    # 12-07：「弹窗没跟着收起」「点空白收岛」都挂到了前一天修好关掉的 #1524，自动驾驶就不管了
    CLOSED = {"number": 1524, "title": "待办弹窗下拉点岛别处会收起展开岛", "state": "closed",
              "state_reason": "completed", "closed_at": "2026-12-06T16:41:34Z"}
    AT = 1796575294.0   # 上面 closed_at 的时间戳

    def make(self, *answers):
        closed = self.CLOSED

        class Fuyu(FakeFuyu):
            issues = {1524: closed}

            def find(self, text, k=1):
                return [(0.9, closed)]
        return fb.Feedback(tempfile.mkdtemp(), complete=FakeModel(*answers), fuyu=Fuyu())

    def item(self, first_seen, **kw):
        return {"id": 5, "category": "bug", "title": "岛收起后弹出的选项窗口没跟着收起", "detail": "", "status": "new",
                "issue": None, "quotes": [], "first_seen": first_seen, **kw}

    def test_reported_after_fix_is_not_linked(self):
        pick = json.dumps({"matches": [{"id": 5, "issue": 1524}]})
        f = self.make(pick, pick)
        late = self.item(self.AT + 3600)
        f._match([late])
        self.assertIsNone(late["issue"])
        self.assertNotIn("#1524", f.complete.prompts[0][1], "修好关掉的不进候选")
        early = self.item(self.AT - 3600)
        f._match([early])
        self.assertEqual((early["issue"], early["status"]), (1524, "known"), "修好之前就报的照挂")
        f2 = self.make(pick)
        f2.fuyu.issues = {1524: dict(self.CLOSED, state_reason="not_planned")}
        f2.fuyu.find = lambda text, k=1: [(0.9, f2.fuyu.issues[1524])]
        late2 = self.item(self.AT + 3600)
        f2._match([late2])
        self.assertEqual(late2["issue"], 1524, "不计划处理的照挂：之前决定不做")

    def test_old_wrong_links_are_unlinked(self):
        f = self.make()
        f.items = [self.item(self.AT + 60, id=62, status="known", issue=1524, issue_score=0.7),
                   self.item(self.AT + 60, id=63, status="known", issue=1524, issue_score=1),        # /fix 开的
                   self.item(self.AT + 60, id=64, status="known", issue=1524, issue_score=0.7,
                             autopilot={"stage": "triaged"}),                                       # 自动驾驶在管
                   self.item(self.AT - 60, id=65, status="known", issue=1524, issue_score=0.7)]     # 修好前报的
        self.assertEqual(f.classify(), "没有新消息")
        self.assertEqual((f.items[0]["issue"], f.items[0]["status"], f.items[0]["unlinked_from"]), (None, "new", 1524),
                         "没有新消息的那一轮也要摘")
        self.assertEqual([i["issue"] for i in f.items[1:]], [1524, 1524, 1524])
        self.assertEqual(f._unlink_fixed_before(), 0)


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.f = make(FakeModel())
        base = {"detail": "", "platform": "Windows", "count": 1, "quotes": ["09:01 小明：闪退"], "chats": ["g@chatroom"],
                "issue": None, "issue_score": 0}
        t = DAY + 10 * 3600
        self.f.items = [
            {**base, "id": 1, "category": "bug", "title": "设置页闪退", "status": "known", "issue": 1234,
             "first_seen": t, "last_seen": t, "reporters": [{"wxid": "a", "name": "小明"}, {"wxid": "b", "name": "小红"}]},
            {**base, "id": 2, "category": "suggestion", "title": "希望支持农历", "status": "new",
             "first_seen": t, "last_seen": t, "reporters": [{"wxid": "a", "name": "小明"}]},
            {**base, "id": 3, "category": "question", "title": "怎么关开机自启", "status": "answered",
             "first_seen": t, "last_seen": t, "reporters": []},
            {**base, "id": 4, "category": "bug", "title": "旧问题", "status": "new",
             "first_seen": t - 3 * 86400, "last_seen": t - 3 * 86400, "reporters": []},
        ]

    def test_digest_for_owner(self):
        d = self.f.digest(since=DAY)
        self.assertIn("共 3 条", d)
        self.assertIn("FB-1 [问题] 设置页闪退（2 人） → issue #1234", d)
        self.assertIn("包含在 v0.3.13", d)
        self.assertNotIn("旧问题", d)
        self.assertIn("没有新的反馈", self.f.digest(since=DAY + 86400))

    def test_group_summary_is_public_safe(self):
        s = self.f.group_summary("2026-11-24")
        self.assertTrue(s.startswith("【今日反馈小结】11月24日"))
        self.assertIn("设置页闪退 —— 已在 v0.3.13 修复，更新到最新版即可", s)
        self.assertIn("希望支持农历 —— 已记录", s)
        self.assertIn("怎么关开机自启 —— 已在群里解答", s)
        for secret in ("小明", "小红", "#1234", "issue", "旧问题"):
            self.assertNotIn(secret, s)
        self.f.ignore(2)
        self.assertNotIn("农历", self.f.group_summary("2026-11-24"))
        self.assertEqual(self.f.group_summary("2026-11-25"), "", "没有反馈不发")

    def test_group_summary_card_matches_text_numbering(self):
        md, caption, total = self.f.group_summary_card("2026-11-24")
        self.assertEqual(total, 3)
        self.assertIn("**已修好 1 · 已解答 1 · 已记录 1**", md)
        self.assertIn("## 问题 · 1 条\n1. 设置页闪退\n  - 已在 v0.3.13 修复，更新到最新版即可", md)
        self.assertIn("## 提问 · 1 条\n3. 怎么关开机自启\n  - 已在群里解答", md, "编号和文字版一致")
        self.assertTrue(caption.startswith("【今日反馈小结】11月24日：今天 3 条反馈都记下了"))
        for secret in ("小明", "小红", "#1234", "issue", "旧问题"):
            self.assertNotIn(secret, md + caption)
        self.assertEqual(self.f.group_summary_card("2026-11-25"), ("", "", 0))
        from fuxi_bridge import cards
        if cards._font_path():
            secs = cards.sections(md)
            self.assertEqual([s["title"] for s in secs], ["", "问题 · 1 条", "建议 · 1 条", "提问 · 1 条", "谢谢大家"])
            self.assertEqual(secs[1]["body"], [("li0", "1. 设置页闪退"), ("li1", "已在 v0.3.13 修复，更新到最新版即可")])
            self.assertTrue(cards.render(md, "今日反馈小结", kicker="浮汐 · 群反馈").startswith(b"\x89PNG"))

    def test_detail_and_listing(self):
        d = self.f.detail(1)
        self.assertIn("反馈人：小明、小红", d)
        self.assertIn("09:01 小明：闪退", d)
        self.assertEqual(self.f.detail(99), "没有 FB-99")
        self.assertIn("FB-2 [建议] 希望支持农历 → 新", self.f.listing(days=10_000))

    def test_due_once_per_day_within_window(self):
        noon = DAY + 12 * 3600
        self.assertFalse(self.f.due("digest", "12:00", noon - 60))
        self.assertTrue(self.f.due("digest", "12:00", noon + 60))
        self.f.mark("digest", noon + 60)
        self.assertFalse(self.f.due("digest", "12:00", noon + 120), "一天只发一次")
        self.assertFalse(self.f.due("group", "20:00", DAY + 23 * 3600), "晚了 3 小时不补发")
        self.assertTrue(self.f.due("group", "20:00", DAY + 21 * 3600))
        self.assertFalse(self.f.due("group", "", DAY + 21 * 3600), "空 = 关闭")


class WiringTest(unittest.TestCase):
    """接进桥接：收集、定时发摘要和群小结、遥控指令。"""

    def setUp(self):
        import os
        from unittest import mock
        from fuxi_bridge import control, settings
        from fuxi_bridge.app import Bridge
        d = tempfile.mkdtemp()
        b = object.__new__(Bridge)
        b.cfg = settings.Settings(os.path.join(d, "s.json"), {})
        b.cfg.set("feedback_groups", "浮屿用户交流群")
        b.names_cache = {"g@chatroom": "浮屿用户交流群", "h@chatroom": "别的群", "wxid_a": "小明", "wxid_me": "煜哥"}
        b.masters = ["wxid_me"]
        b.self_wxid = "wxid_bot"
        b.allowlist = mock.Mock(items=["g@chatroom"])
        b._allowed_chat = lambda c: c == "g@chatroom"
        b.send = mock.Mock(return_value=mock.Mock(ok=True, error=""))
        b.cards_dir = os.path.join(d, "cards")
        model = FakeModel(json.dumps({"items": [{"ref": None, "category": "bug", "title": "设置页闪退",
                                                 "messages": [1], "answered": False}]}),
                          json.dumps({"matches": [{"id": 1, "issue": 1234}]}))
        b.feedback = fb.Feedback(os.path.join(d, "fb"), complete=model, fuyu=FakeFuyu())
        b.outreach = mock.Mock()
        b._agent_watch = mock.Mock()
        self.b, self.c, self.mock = b, control.Control(b), mock

    def msg(self, n, text, sender="wxid_a", chat="g@chatroom", ts=None):
        from fuxi_bridge.messages import Message
        return Message(chat=chat, local_id=n, sort_seq=n, type="text", sender=sender, is_self=sender == "wxid_bot",
                       create_time=int(ts or DAY + 9 * 3600 + n), text=text, source="", shard="s")

    def test_collect_roles_and_group_filter(self):
        import collections
        from fuxi_bridge.sending import _h
        b = self.b
        b._control_hashes = collections.deque([_h("FB-1 → issue #1244")], maxlen=50)
        self.assertTrue(b.is_feedback_group("g@chatroom"))
        self.assertFalse(b.is_feedback_group("h@chatroom"))
        b._collect([
            self.msg(1, "设置页闪退"),
            self.msg(2, "我看看", sender="wxid_me"),
            self.msg(3, "收到", sender="wxid_bot"),
            self.msg(4, "FB-1 → issue #1244", sender="wxid_bot"),
            self.msg(5, "【预览】将在 TixXin/Fuyu 开 issue", sender="wxid_bot"),
        ])
        recs = b.feedback._inbox(0)
        self.assertEqual([(r["name"], r["role"]) for r in recs], [("小明", ""), ("煜哥", "owner"), ("浮汐", "bot")])

    def test_tick_sends_digest_and_summary(self):
        b = self.b
        b._collect([self.msg(1, "设置页一点就闪退")])
        b._feedback_tick(now=DAY + 12 * 3600 + 30)            # 中午：整理 + 摘要私聊主人
        job = b.send.call_args.args[0]
        self.assertEqual(job.chat, "wxid_me")
        self.assertIn("FB-1 [问题] 设置页闪退", job.text)
        b._feedback_tick(now=DAY + 12 * 3600 + 90)
        self.assertEqual(b.send.call_count, 1, "一天只发一次")
        b.cfg.set("group_summary_card", False)
        b._feedback_tick(now=DAY + 20 * 3600 + 30)            # 晚上：群小结发到反馈群（关了分享图：文字版）
        job = b.send.call_args.args[0]
        self.assertEqual(job.chat, "g@chatroom")
        self.assertIn("设置页闪退 —— 已在 v0.3.13 修复", job.text)
        self.assertNotIn("小明", job.text)

    def test_summary_goes_out_as_share_card_then_caption(self):
        from fuxi_bridge import cards
        b = self.b
        b._collect([self.msg(1, "设置页一点就闪退")])
        b.feedback.classify(DAY + 12 * 3600)
        if not cards._font_path():
            self.skipTest("没有中文字体")
        b.send.reset_mock()
        res = b.post_group_summary(now=DAY + 20 * 3600 + 30)
        jobs = [c.args[0] for c in b.send.call_args_list]
        self.assertEqual([(j.chat, bool(j.image)) for j in jobs], [("g@chatroom", True), ("g@chatroom", False)])
        self.assertTrue(jobs[0].image.endswith(".png"))
        self.assertTrue(jobs[1].text.startswith("【今日反馈小结】11月24日：今天 1 条反馈都记下了"))
        self.assertIn("浮屿用户交流群（分享图）", res)
        self.assertIsNone(b.feedback.meta.get("group_day"), "补发不改「今天已发过」的记录")
        b.outreach.bot_posted.assert_called_once()

        b.send.reset_mock()
        b.send.side_effect = lambda job: self.mock.Mock(ok=not job.image, error="图片发送失败" if job.image else "")
        res = b.post_group_summary(now=DAY + 20 * 3600 + 60)
        jobs = [c.args[0] for c in b.send.call_args_list]
        self.assertEqual([bool(j.image) for j in jobs], [True, False], "图发不出去改发文字版")
        self.assertIn("设置页闪退 —— 已在 v0.3.13 修复", jobs[1].text)
        self.assertIn("（文字）", res)

    def test_owner_command_resends_summary(self):
        self.b.post_group_summary = self.mock.Mock(return_value="群小结已发到 浮屿用户交流群（分享图）。")
        self.assertEqual(self.c.feedback("小结 发群"), "群小结已发到 浮屿用户交流群（分享图）。")
        self.assertEqual(self.c.feedback("补发小结"), "群小结已发到 浮屿用户交流群（分享图）。")

    def test_no_groups_no_work(self):
        self.b.cfg.set("feedback_groups", "")
        self.b._feedback_tick(now=DAY + 12 * 3600 + 30)
        self.b.send.assert_not_called()

    def test_dynamic_classify_interval_shortens_when_unclassified_messages_exist(self):
        b = self.b
        t0 = DAY + 10 * 3600
        b.feedback.meta["classified_at"] = t0
        self.assertEqual(b.feedback.classify_interval(t0 + 600), fb.CLASSIFY_EVERY)
        b._collect([self.msg(1, "设置页一点就关掉了", ts=t0 + 60)])     # 不像报问题的话：照 15 分钟
        self.assertFalse(b.feedback.soon_due(t0 + 600))
        self.assertTrue(b.feedback.has_unclassified(t0 + 120))
        self.assertEqual(b.feedback.classify_interval(t0 + 120), fb.ACTIVE_CLASSIFY_EVERY)
        # 10 分钟后未满 15 分钟冷却，暂不整理
        b._feedback_tick(now=t0 + 600)
        self.assertEqual(len(b.feedback.items), 0)
        # 满 15 分钟立即整理，无需苦等 60 分钟
        b._feedback_tick(now=t0 + 905)
        self.assertEqual(len(b.feedback.items), 1)
        self.assertFalse(b.feedback.has_unclassified(t0 + 910))
        self.assertEqual(b.feedback.classify_interval(t0 + 910), fb.CLASSIFY_EVERY)

    def test_report_is_classified_two_minutes_later(self):
        """12-07：有人报问题 / 提建议，2 分钟后就整理成条目（自动驾驶好早点接），他接着补充不往后推。"""
        b = self.b
        t0 = DAY + 10 * 3600
        b.feedback.meta["classified_at"] = t0
        b._collect([self.msg(1, "设置页一点就闪退", ts=t0 + 60)])
        b._collect([self.msg(2, "再补一张截图", ts=t0 + 150)])
        b._feedback_tick(now=t0 + 170)
        self.assertEqual(len(b.feedback.items), 0, "还没到 2 分钟")
        b._feedback_tick(now=t0 + 185)
        self.assertEqual(len(b.feedback.items), 1)
        self.assertFalse(b.feedback.soon_due(t0 + 190))
        b._collect([self.msg(3, "哈哈好的", sender="wxid_me", ts=t0 + 200)])   # 主人说的、不像报问题：不约
        self.assertFalse(b.feedback.soon_due(t0 + 400))
        b._collect([self.msg(4, "托盘图标也不见了", ts=t0 + 190)])
        self.assertFalse(b.feedback.soon_due(t0 + 320), "离上次整理不到 3 分钟，等一等")
        self.assertTrue(b.feedback.soon_due(t0 + 370))

    def test_commands(self):
        self.b._collect([self.msg(1, "设置页一点就闪退", ts=time.time() - 60)])
        self.assertIn("新反馈 1 条", self.c.feedback("sync"))
        self.assertIn("FB-1 [问题] 设置页闪退", self.c.feedback(""))
        self.assertIn("反馈人：小明", self.c.feedback("FB-1"))
        self.assertIn("【今日反馈小结】", self.c.feedback("summary"))
        self.assertIn("已忽略", self.c.ignore("FB-1"))
        self.assertEqual(self.c.ignore("x"), "用法：/ignore 3（或 FB-3）")

    def test_claim_and_done_lifecycle(self):
        from fuxi_bridge import handlers
        self.b._collect([self.msg(1, "设置页一点就闪退")])
        self.b.feedback.classify(DAY + 9 * 3600 + 60)
        it = handlers.feedback_claim(self.b, 1, {"by": "MacBook", "branch": "fix/settings-crash", "note": "排查中"})
        self.assertEqual(it["status"], "in_progress")
        self.assertEqual(it["claimed_by"], "MacBook")
        self.assertIn("处理中(MacBook)", self.b.feedback._line(self.b.feedback.get(1)))
        self.assertEqual(self.b.feedback.public_state(self.b.feedback.get(1)), "正在处理中")

        it2 = handlers.feedback_done(self.b, 1, {"pr": "1299", "note": "已修复并提 PR"})
        self.assertEqual(it2["status"], "fixed")
        self.assertEqual(it2["agent_pr"], 1299)
        self.assertIn("PR #1299", self.b.feedback._line(self.b.feedback.get(1)))
        self.assertEqual(handlers.feedback_get(self.b, 1)["done_note"], "已修复并提 PR")

        # 已结单的条目默认不允许重复认领；强行认领后可再释放回 known（因已关联 issue）
        with self.assertRaises(handlers.HandlerError) as cm:
            handlers.feedback_claim(self.b, 1, {"by": "other"})
        self.assertEqual(cm.exception.code, 409)
        handlers.feedback_claim(self.b, 1, {"by": "other", "force": True})
        rel = handlers.feedback_release(self.b, 1, {"by": "other"})
        self.assertEqual(rel["status"], "known")
        self.assertIsNone(self.b.feedback.get(1).get("claimed_by"))


class FollowupMergeAndContextTest(unittest.TestCase):
    def test_short_reply_gets_prior_context_and_updates_platform_and_detail(self):
        from fuxi_bridge import profiles
        seen_calls = []

        def model(system, text):
            seen_calls.append((system, text))
            if len(seen_calls) == 1:
                return json.dumps({"items": [{
                    "ref": None, "category": "suggestion",
                    "title": "通知横幅停留时间短且框体偏小",
                    "detail": "收到通知后横幅停留太短，悬停框口偏小且不能放大",
                    "platform": "未知", "messages": [1], "answered": False,
                }]})
            if len(seen_calls) == 2:
                return json.dumps({"items": [{
                    "ref": 1, "category": "suggestion",
                    "title": "通知横幅停留时间短且框体偏小",
                    "detail": "Windows 下的 Agent 通知",
                    "platform": "Windows", "messages": [1], "answered": False,
                }]})
            return json.dumps({"items": [{
                "ref": 1, "category": "suggestion",
                "title": "通知横幅停留时间短且框体偏小",
                "detail": "macOS 上也有同样问题",
                "platform": "macOS", "messages": [1], "answered": False,
            }]})

        f = fb.Feedback(tempfile.mkdtemp(), complete=model)
        f.profiles = profiles.Profiles(os.path.join(f.root, "profiles.json"))
        f.owner_names = lambda: ["维护者甲"]
        t0 = time.time() - 1200
        f.add("m1", t0, "g@chatroom", "u1", "群友A", "收到通知能不能悬停多一会 框口太小还没看清就缩回来了")
        f.add("m2", t0 + 120, "g@chatroom", "bot", "浮汐", "你用的是 Windows 还是 Mac，主要是哪类通知？", role="bot")
        f.add("m3", t0 + 130, "g@chatroom", "owner", "维护者甲", "agent 通知 还是 QQ 微信", role="owner")
        f.classify(t0 + 200)
        it = f.get(1)
        self.assertEqual(it["platform"], "未知")

        # 6 分钟后群友发简短追答，无 @bot
        f.add("m4", t0 + 480, "g@chatroom", "u1", "群友A", "agent通知win系统")
        f.classify(t0 + 540)
        sys2, user2 = seen_calls[1]
        self.assertIn("[前文]", user2)
        self.assertIn("agent 通知 还是 QQ 微信", user2)
        self.assertIn("#1", user2)
        self.assertIn("维护者甲", sys2)
        self.assertIn("维护者", sys2)

        it = f.get(1)
        self.assertEqual(it["platform"], "Windows")
        self.assertIn("Agent 通知", it["detail"])
        self.assertIn("悬停框口偏小", it["detail"])
        self.assertTrue(any("agent通知win系统" in q for q in it["quotes"]))

        # 另一位 macOS 群友跟评：平台升级为「都有」
        f.add("m5", t0 + 700, "g@chatroom", "u2", "群友B", "我 macOS 上也觉得太短")
        f.classify(t0 + 760)
        self.assertEqual(f.get(1)["platform"], "都有")

    def test_profile_backfill_fills_unknown_platform_when_model_skips_reply(self):
        from fuxi_bridge import profiles
        calls = 0

        def model(system, text):
            nonlocal calls
            calls += 1
            if calls == 1:
                return json.dumps({"items": [{
                    "ref": None, "category": "bug",
                    "title": "通知太快消失", "detail": "通知几秒就消失",
                    "platform": "未知", "messages": [1], "answered": False,
                }]})
            return json.dumps({"items": []})

        f = fb.Feedback(tempfile.mkdtemp(), complete=model)
        f.profiles = profiles.Profiles(os.path.join(f.root, "profiles.json"))
        t0 = time.time() - 600
        f.add("m1", t0, "g@chatroom", "u1", "群友A", "通知几秒就消失")
        f.classify(t0 + 60)
        self.assertEqual(f.get(1)["platform"], "未知")

        # 之后档案学到了 u1 是 Windows，即使下一轮模型没合并该条消息，也能回填平台
        f.profiles.learn("u1", "群友A", "agent通知win系统", t0 + 180)
        f.add("m2", t0 + 180, "g@chatroom", "u1", "群友A", "agent通知win系统")
        f.classify(t0 + 240)
        self.assertEqual(f.get(1)["platform"], "Windows")
        self.assertEqual(f.get(1).get("platform_from"), "profile")


if __name__ == "__main__":
    unittest.main()


class RegressionTest(unittest.TestCase):
    """关联 issue 已在 v0.3.13（2026-11-23 发布）修过：发布两天后还有人报，就不再说「更新到最新版即可」。"""

    def item(self, last_seen):
        return {"id": 9, "status": "known", "issue": 1234, "last_seen": last_seen}

    def test_report_soon_after_release_still_says_update(self):
        f = make(FakeModel())
        it = self.item(DAY + 9 * 3600)                       # 11-24，发布后第二天
        self.assertEqual(f.public_state(it), "已在 v0.3.13 修复，更新到最新版即可")
        self.assertNotIn("可能复发", f.progress(it))

    def test_report_well_after_release_is_regression(self):
        f = make(FakeModel())
        it = self.item(DAY + 2 * 86400 + 9 * 3600)            # 11-26，发布三天后
        self.assertEqual(f.public_state(it), "之前修过，这次又有人遇到，已在跟进")
        self.assertTrue(f.progress(it).endswith("；但 v0.3.13 发布后还有人报，可能复发"))


class MergeAndFollowupPolishTest(unittest.TestCase):
    def test_suggestion_never_merges_into_old_question(self):
        f = make(FakeModel())
        f.items = [{
            "id": 69, "category": "question", "title": "是否计划增加桌面组件功能",
            "detail": "用户询问是否计划增加桌面组件功能", "platform": "Windows", "status": "known",
            "first_seen": DAY, "last_seen": DAY, "count": 1,
            "reporters": [{"wxid": "u1", "name": "小李"}], "quotes": [], "issue": 1609, "issue_score": 1,
            "chats": ["g@chatroom"], "refs": [],
        }]
        f.meta["next_id"] = 70
        part = [{"mid": "m2", "ts": DAY + 100, "chat": "g@chatroom", "sender": "u1", "name": "小李",
                 "text": "是否开放桌面组件开发功能，支持桌面组件市场"}]
        new, cur = f._merge({
            "ref": 69, "category": "suggestion", "title": "开放桌面组件开发接口并支持组件市场",
            "detail": "希望开放桌面组件开发能力并支持组件市场", "platform": "Windows",
            "_msgs": part,
        }, part)
        self.assertTrue(new, "新建议不应误并进旧 question 条目")
        self.assertEqual(cur["id"], 70)
        self.assertEqual(cur["category"], "suggestion")

    def test_correction_overwrites_stale_detail_and_long_append_keeps_new(self):
        f = make(FakeModel())
        f.items = [{
            "id": 91, "category": "suggestion", "title": "通知功能参考 BrimDeck 顶部通知栏动效",
            "detail": "顶部滑出、内容就地切换（微信新消息→任务已完成）、打开按钮持续显示，希望实现类似连贯动效。",
            "platform": "Windows", "status": "known", "first_seen": DAY, "last_seen": DAY, "count": 1,
            "reporters": [{"wxid": "u1", "name": "小李"}], "quotes": [], "issue": 1788, "issue_score": 1,
            "chats": ["g@chatroom"], "refs": [],
        }]
        part = [{"mid": "m3", "ts": DAY + 200, "chat": "g@chatroom", "sender": "u1", "name": "小李",
                 "text": "不是的，是岛的边缘有动画效果，而不是简单的形变、位移变化。"}]
        new, cur = f._merge({
            "ref": 91, "category": "suggestion", "title": "通知功能参考 BrimDeck 顶部通知栏动效",
            "detail": "通知出现时岛边缘有独立动态效果（描边光效/波纹），不是整体位移或形变。",
            "platform": "Windows", "_msgs": part,
        }, part)
        self.assertFalse(new)
        self.assertIn("岛边缘有独立动态效果", cur["detail"])
        self.assertNotIn("微信新消息→任务已完成", cur["detail"])

        merged = f._merge_detail("A" * 160, "补充：Windows 11 下 Agent 通知框太小无法拖动放大", correction=False)
        self.assertIn("Windows 11", merged)
        self.assertLessEqual(len(merged), 200)

    def test_followup_ok_recognizes_short_praise(self):
        from fuxi_bridge.feedback import followup_kind
        for ok_txt in ("[强]", "👍", "666", "好用", "好使了", "可以"):
            self.assertEqual(followup_kind(ok_txt), "ok", ok_txt)
        self.assertEqual(followup_kind("可以了吗"), "")
        self.assertEqual(followup_kind("好了吗"), "ask")
