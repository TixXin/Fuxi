"""群友追问自己报过的反馈：认追问、挂回原条目、已处理的改待复核、按真实状态唤醒回复；晚入库的消息照样整理。合成数据。"""

import collections
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from fuxi_bridge import events, settings
from fuxi_bridge import feedback as fb

NOW = time.mktime((2026, 11, 28, 17, 1, 44, 0, 0, -1))
CHAT = "g@chatroom"


class FakeFuyu:
    def __init__(self, table=None):
        self.table = table or {}

    def status(self, n):
        return self.table.get(n, f"#{n} 不在缓存里")

    def find(self, text, k=1):
        return []


def make(model=None, fuyu=None):
    return fb.Feedback(tempfile.mkdtemp(), complete=model, fuyu=fuyu or FakeFuyu())


def item(f, iid=22, status="fixed", sender="wxid_a", days_ago=3, **kw):
    ts = NOW - days_ago * 86400
    it = {"id": iid, "category": "bug", "title": "界面偶发文字模糊看不清", "detail": "", "platform": "未知",
          "status": status, "first_seen": ts, "last_seen": ts, "count": 4,
          "reporters": [{"wxid": sender, "name": "一两风"}], "quotes": ["18:32 一两风：为啥经常这样这 看不见字"],
          "refs": [{"mid": f"old:{iid}", "ts": ts, "chat": CHAT, "sender": sender}],
          "issue": None, "issue_score": 0, "chats": [CHAT], "images": []}
    it.update(kw)
    f.items.append(it)
    f.meta["next_id"] = max(int(f.meta.get("next_id") or 1), iid + 1)
    return it


def rec(n, text, sender="wxid_a", name="一两风", ts=NOW, media=""):
    r = {"mid": f"{CHAT}:m0:{n}", "ts": ts, "chat": CHAT, "sender": sender, "name": name, "text": text, "role": ""}
    if media:
        r["media"] = media
    return r


class KindTest(unittest.TestCase):
    def test_kinds(self):
        for text in ("这个问题还没有修复吗", "还是这样", "还没好", "又出现了", "经常这样的",
                     "还是不行[图片]（图片内容：设置页报错弹窗还是这样）"):
            self.assertEqual(fb.followup_kind(text), "broken", text)
        for text in ("修好了吗", "修复了没", "这个什么时候能修", "有进度吗", "@浮汐 修了没"):
            self.assertEqual(fb.followup_kind(text), "ask", text)
        for text in ("今天天气不错", "还在吗", "你好", "对有些时候又会好", "",
                     "[图片]（图片内容：一张截图，写着还是这样）",
                     "我觉得这个设计挺好的，就是有个地方" * 4 + "还是这样"):
            self.assertEqual(fb.followup_kind(text), "", text)
        # 引用里的字不算本人说的
        self.assertEqual(fb.followup_kind("哈哈\n（引用 浮汐 的消息：还是这样吗）"), "")


class FindNoteTest(unittest.TestCase):
    def test_find_only_own_recent_items_in_same_group(self):
        f = make()
        it = item(f)
        item(f, iid=5, sender="wxid_b")
        item(f, iid=6, days_ago=30)                       # 太久以前
        item(f, iid=7, status="ignored", days_ago=1)
        item(f, iid=8, days_ago=1, chats=["other@chatroom"])
        self.assertIs(f.find_followup(CHAT, "wxid_a", NOW, 14), it)
        self.assertIsNone(f.find_followup(CHAT, "wxid_c", NOW, 14))
        self.assertIsNone(f.find_followup(CHAT, "wxid_a", NOW, 2), "超过天数")
        self.assertIsNone(f.find_followup(CHAT, "wxid_a", NOW, 0), "0 = 关闭")
        newer = item(f, iid=9, days_ago=1)
        self.assertIs(f.find_followup(CHAT, "wxid_a", NOW, 14), newer, "挑他最近说到的那条")

    def test_note_attaches_and_reopens_fixed(self):
        f = make()
        it = item(f, agent_pr=1298)
        img = rec(2, "[图片]（图片内容：深色界面文字很暗）", media="abc.jpg")
        self.assertTrue(f.note_followup(it, [rec(1, "这个问题还没有修复吗"), img], broken=True, now=NOW))
        self.assertEqual(it["status"], "reopened")
        self.assertEqual(it["reopened_from"], "fixed")
        self.assertEqual(it["count"], 5)
        self.assertEqual(it["followups"], 1)
        self.assertEqual(it["last_seen"], NOW)
        self.assertIn("abc.jpg", it["images"])
        self.assertTrue(any("还没有修复吗" in q for q in it["quotes"]))
        self.assertIn(f"{CHAT}:m0:1", {r["mid"] for r in it["refs"]})
        # 同一条消息再记一次：不重复计数
        self.assertFalse(f.note_followup(it, [rec(1, "这个问题还没有修复吗")], broken=True, now=NOW))
        self.assertEqual(it["count"], 5)
        # 落盘：重新加载还在
        again = fb.Feedback(f.root, fuyu=FakeFuyu())
        self.assertEqual(again.get(22)["status"], "reopened")
        # 列表、主人进度里看得到
        self.assertIn("待复核", f.listing())
        self.assertIn("待复核", f.progress(it))
        self.assertIn("PR #1298", f.progress(it))
        self.assertIn("待处理 1", f.brief())
        self.assertEqual(f.public_state(it), "之前修过，这次又有人遇到，已在跟进")

    def test_ask_or_in_progress_does_not_reopen(self):
        f = make()
        fixed = item(f)
        self.assertFalse(f.note_followup(fixed, [rec(1, "修好了吗")], broken=False, now=NOW))
        self.assertEqual(fixed["status"], "fixed")
        doing = item(f, iid=23, status="in_progress")
        self.assertFalse(f.note_followup(doing, [rec(2, "还是这样")], broken=True, now=NOW))
        self.assertEqual(doing["status"], "in_progress")
        self.assertEqual(doing["count"], 5)

    def test_known_reopens_only_when_issue_resolved(self):
        f = make(fuyu=FakeFuyu({1: "#1「x」还没修（2026-11-20 提出）",
                                2: "#2「y」已修复：PR #3 合并于 2026-11-23，包含在 v0.3.13（2026-11-23 发布）"}))
        still_open = item(f, iid=30, status="known", issue=1)
        fixed = item(f, iid=31, status="known", issue=2)
        self.assertFalse(f.note_followup(still_open, [rec(1, "还是这样")], broken=True, now=NOW))
        self.assertTrue(f.note_followup(fixed, [rec(2, "还是这样")], broken=True, now=NOW))
        self.assertEqual(fixed["status"], "reopened")


class FactsTest(unittest.TestCase):
    def facts(self, status="fixed", table=None, **kw):
        f = make(fuyu=FakeFuyu(table))
        return f.followup_facts(item(f, status=status, **kw))

    def test_states(self):
        self.assertIn("正在修，还没修好", self.facts("in_progress"))
        self.assertIn("还没发版", self.facts("fixed", {1298: "PR #1298「x」已合并（2026-11-26），还没发版"}, agent_pr=1298))
        released = self.facts("fixed", {1298: "PR #1298「x」已合并（2026-11-26），包含在 v0.3.14（2026-11-27 发布）"},
                              agent_pr=1298)
        self.assertIn("v0.3.14（2026-11-27 发布）", released)
        self.assertIn("已随正式版 v0.3.14", self.facts("fixed", fixed_in="v0.3.14"))
        self.assertIn("测试版 v0.3.14-beta.1", self.facts(
            "known", {7: "#7「x」已修复：PR #8 合并于 2026-11-26，测试版 v0.3.14-beta.1 已包含，正式版还没发"}, issue=7))
        self.assertIn("还没开始修", self.facts("new"))
        reopened = self.facts("reopened", {1298: "PR #1298「x」已合并（2026-11-26），包含在 v0.3.14（2026-11-27 发布）"},
                              agent_pr=1298, reopened_from="fixed")
        self.assertIn("待复核", reopened)
        self.assertIn("v0.3.14", reopened)
        self.assertIn("不能说已经修好", reopened)
        self.assertIn("先更新试试", reopened)
        unreleased = self.facts("reopened", {1298: "PR #1298「x」已合并（2026-11-26），还没发版"},
                                agent_pr=1298, reopened_from="fixed")
        self.assertIn("还没发版", unreleased)
        self.assertNotIn("先更新试试", unreleased, "没发版就别让人去更新")


class ClassifyTest(unittest.TestCase):
    def test_classify_attaches_followup_without_new_item(self):
        prompts = []

        def model(system, text):
            prompts.append(text)
            # 模型也把追问归到 #22：不应重复计数
            return json.dumps({"items": [{"ref": 22, "category": "bug", "title": "界面文字看不清", "messages": [1]}]})
        f = make(model)
        it = item(f)
        f.add(f"{CHAT}:m0:1", NOW, CHAT, "wxid_a", "一两风", "这个问题还没有修复吗")
        f.add(f"{CHAT}:m0:2", NOW, CHAT, "wxid_b", "俊", "这个问题还没有修复吗")   # 不是反馈人
        msg = f.classify(now=NOW + 60)
        self.assertIn("追问 1 条（1 条改为待复核）", msg)
        self.assertIn("（这条是在追问已有条目 #22）", prompts[0])
        self.assertEqual(prompts[0].count("追问已有条目"), 1)
        self.assertEqual(it["status"], "reopened")
        self.assertEqual(it["count"], 5)
        self.assertEqual(len(f.items), 1)

    def test_late_record_with_same_timestamp_is_still_classified(self):
        prompts = []

        def model(system, text):
            prompts.append(text)
            return json.dumps({"items": []})
        f = make(model)
        f.add(f"{CHAT}:m0:666", NOW, CHAT, "wxid_a", "一两风", "这个问题还没有修复吗")
        f.classify(now=NOW + 60)
        f.add(f"{CHAT}:m0:667", NOW, CHAT, "wxid_a", "一两风", "[图片]")   # 同一秒、晚入库的截图
        self.assertNotEqual(f.classify(now=NOW + 200), "没有新消息")
        self.assertIn("[图片]", prompts[-1])
        self.assertNotIn("还没有修复吗", prompts[-1], "整理过的不再交")
        self.assertEqual(f.classify(now=NOW + 300), "没有新消息")

    def test_old_meta_without_mids_does_not_reclassify(self):
        f = make(lambda s, t: json.dumps({"items": []}))
        f.meta["classified_until"] = NOW
        f.add(f"{CHAT}:m0:1", NOW - 10, CHAT, "wxid_a", "一两风", "早就整理过的")
        self.assertEqual(f.classify(now=NOW + 60), "没有新消息")


def bridge():
    from fuxi_bridge.app import Bridge
    b = object.__new__(Bridge)
    b.cfg = settings.Settings(os.path.join(tempfile.mkdtemp(), "s.json"), {})
    b.cfg.set("assistant_groups", "浮屿用户交流群")
    b.cfg.set("feedback_groups", "浮屿用户交流群")
    b.cfg.set("owner_notify_hours", "")
    b.cfg.set("fuyu_feedback_pct", 0)
    b.cfg.set("fuyu_qa_pct", 0)
    b.names_cache = {CHAT: "浮屿用户交流群"}
    b.masters = ["wxid_me"]
    b.knowledge = mock.Mock(search=mock.Mock(return_value=[]))
    b.fuyu = mock.Mock(latest=mock.Mock(return_value=None), find=mock.Mock(return_value=[]),
                       version_brief=mock.Mock(return_value=""))
    b.feedback = make(fuyu=FakeFuyu({1298: "PR #1298「窗口白屏兜底」已合并（2026-11-26），包含在 v0.3.14（2026-11-27 发布）"}))
    b.feedback.followup_days = lambda: b.cfg.get("feedback_followup_days")
    b.kernel = mock.Mock()
    b.handoffs = collections.deque(maxlen=50)
    b.events = events.Events()
    b.send = mock.Mock(return_value=mock.Mock(ok=True, error=""))
    b.tell_owner = mock.Mock()
    return b


def payload(text, sender="wxid_a", name="一两风", **kw):
    p = {"text": text, "at_me": False, "reply_to_bot": False, "self_names": ["浮汐"], "senderName": name,
         "chat_type": "group", "sender_id": sender, "user_id": sender, "msg_id": f"{CHAT}:m0:1",
         "_msg_ts": NOW, "_mids": [f"{CHAT}:m0:1"]}
    p.update(kw)
    return p


class AssistFollowupTest(unittest.TestCase):
    def setUp(self):
        self.b = bridge()
        self.it = item(self.b.feedback, agent_pr=1298)
        self.b.feedback.add(f"{CHAT}:m0:1", NOW, CHAT, "wxid_a", "一两风", "这个问题还没有修复吗")

    def test_reporter_followup_wakes_with_real_status(self):
        p = payload("这个问题还没有修复吗")
        self.b._assist(CHAT, p)
        self.assertTrue(p["at_me"])
        self.assertEqual(p["text"], "这个问题还没有修复吗")
        ctx = p.get("fuxi_context", "")
        self.assertIn("这位群友在追问", ctx)
        self.assertIn("v0.3.14（2026-11-27 发布）", ctx)
        self.assertIn("待复核", ctx)
        self.assertEqual(self.it["status"], "reopened")
        self.assertEqual(self.it["count"], 5)
        self.b.tell_owner.assert_called_once()
        self.assertIn("FB-22", self.b.tell_owner.call_args[0][0])
        # 10 分钟内同一人再追问：挂上但不再主动答
        self.b.feedback.add(f"{CHAT}:m0:2", NOW + 5, CHAT, "wxid_a", "一两风", "还是这样")
        p2 = payload("还是这样", msg_id=f"{CHAT}:m0:2", _mids=[f"{CHAT}:m0:2"], _msg_ts=NOW + 5)
        self.b._assist(CHAT, p2)
        self.assertFalse(p2["at_me"])
        self.assertEqual(self.it["count"], 6)

    def test_ask_progress_when_in_progress(self):
        self.it["status"] = "in_progress"
        p = payload("修好了吗")
        self.b._assist(CHAT, p)
        self.assertTrue(p["at_me"])
        self.assertIn("正在修", p.get("fuxi_context", ""))
        self.assertEqual(self.it["status"], "in_progress")
        self.b.tell_owner.assert_not_called()

    def test_others_and_unrelated_chat_stay_quiet(self):
        cases = [
            payload("这个问题还没有修复吗", sender="wxid_b", name="俊"),          # 不是反馈人
            payload("今天吃什么"),                                               # 不像追问
            payload("还是这样", sender="wxid_me", name="煜哥"),                  # 主人
            payload("还是这样", at_other=True, mentioned_names=["俊"]),          # 在跟别人说
            payload("还是这样", reply_to_user_id="wxid_b"),                      # 引用别人
        ]
        for p in cases:
            before = p["text"]
            self.b._assist(CHAT, p)
            self.assertFalse(p["at_me"], p)
            self.assertEqual(p["text"], before)
        self.assertEqual(self.it["status"], "fixed")

    def test_quoting_own_message_or_owner_still_counts(self):
        p = payload("还没好吗", reply_to_user_id="wxid_a")
        self.b._assist(CHAT, p)
        self.assertTrue(p["at_me"])
        b = bridge()
        item(b.feedback, agent_pr=1298)
        p = payload("@煜哥 这个修好了吗", at_other=True, at_owner_only=True, mentioned_names=["煜哥"])
        b._assist(CHAT, p)
        self.assertTrue(p["at_me"])

    def test_switch_off(self):
        self.b.cfg.set("feedback_followup_days", 0)
        p = payload("这个问题还没有修复吗")
        self.b._assist(CHAT, p)
        self.assertFalse(p["at_me"])
        self.assertEqual(self.it["status"], "fixed")

    def test_yield_ignores_own_follow_up_screenshot(self):
        b = self.b
        b._chat_msg_seq = {CHAT: 3}
        b._chat_seq_log = {CHAT: collections.deque([(3, "wxid_a")])}
        b.paused = False
        self.assertFalse(b._wait_qa_yield(CHAT, 2, 0.6, sender="wxid_a"), "本人补截图不算有人接话")
        b._chat_seq_log[CHAT].append((4, "wxid_me"))
        b._chat_msg_seq[CHAT] = 4
        self.assertTrue(b._wait_qa_yield(CHAT, 2, 0.6, sender="wxid_a"))
        self.assertTrue(b._wait_qa_yield(CHAT, 2, 0.6), "不给 sender 时照旧看全部")


class HotRepollTest(unittest.TestCase):
    def test_recent_chat_is_repolled_when_db_changes_without_session_timestamp(self):
        from fuxi_bridge.app import Bridge
        b = object.__new__(Bridge)
        b.stale = 120
        b.session_seen = {}
        b._hot_chats = {}
        sessions = [{"username": CHAT, "last_timestamp": 100}, {"username": "x@chatroom", "last_timestamp": 50}]
        b.cache = mock.Mock(refresh=mock.Mock(return_value=True))
        b.reader = mock.Mock(shards=mock.Mock(return_value=[]), sessions=mock.Mock(side_effect=lambda n: sessions))
        b.session_seen = {CHAT: 90, "x@chatroom": 50, "__init__": 1}
        self.assertEqual(b._changed_chats(), [CHAT])
        # 图片同一秒晚入库：会话时间戳没变，库变了 → 还要再读这个会话
        self.assertEqual(b._changed_chats(), [CHAT])
        # 库没变就不读
        b.cache.refresh.return_value = False
        self.assertEqual(b._changed_chats(), [])
        # 过了 HOT_REPOLL 就不再追着读
        b.cache.refresh.return_value = True
        b._hot_chats[CHAT] -= 1000
        self.assertEqual(b._changed_chats(), [])


if __name__ == "__main__":
    unittest.main()
