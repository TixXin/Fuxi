"""当场认出已知问题：字面挑候选、模型判断、挂到已有反馈上、整理时提示模型、接话带上核对过的进度。合成数据。"""

import json
import tempfile
import time
import unittest
from unittest import mock

from fuxi_bridge import feedback as fb

CHAT = "g@chatroom"
NOW = time.time()


def item(iid, title, detail="", status="known", category="bug", ago=3600, reporters=("wxid_a",)):
    ts = NOW - ago
    return {"id": iid, "category": category, "title": title, "detail": detail, "platform": "Windows",
            "status": status, "first_seen": ts, "last_seen": ts, "count": len(reporters),
            "reporters": [{"wxid": w, "name": w[-1]} for w in reporters],
            "quotes": [f"{fb._hm(ts)} a：{title}"], "refs": [{"mid": f"{CHAT}:m0:{iid}", "ts": ts, "chat": CHAT,
                                                             "sender": reporters[0]}],
            "issue": None, "chats": [CHAT]}


def store(complete=None):
    f = fb.Feedback(tempfile.mkdtemp(), complete=complete)
    f.items = [item(1, "岛贴不到顶", "窗口贴顶后又掉下来"),
               item(2, "设置页打不开", "点设置没反应"),
               item(3, "希望支持自定义岛的颜色", category="suggestion"),
               item(4, "很久以前的老问题岛贴不到顶", ago=90 * 86400),
               item(5, "被忽略的岛贴不到顶", status="ignored")]
    return f


class FindTest(unittest.TestCase):
    def test_ranks_same_problem_first(self):
        f = store()
        hits = f.find_known("我的岛今天又贴不到顶了")
        self.assertEqual(hits[0][1]["id"], 1)
        self.assertGreaterEqual(hits[0][0], fb.KNOWN_CAND)
        self.assertNotIn(4, [it["id"] for _, it in hits], "太久没人提的不比")
        self.assertNotIn(5, [it["id"] for _, it in hits], "忽略的不比")
        self.assertEqual(f.find_known("好的"), [], "太短不比")

    def test_model_decides(self):
        f = store(complete=mock.Mock(return_value='{"same": 1}'))
        self.assertEqual(f.known_issue("我的岛今天又贴不到顶了")["id"], 1)
        prompt = f.complete.call_args[0][1]
        self.assertIn("#1 [问题] 岛贴不到顶", prompt)
        f.complete.return_value = '{"same": null}'
        self.assertIsNone(f.known_issue("我的岛今天又贴不到顶了"))
        f.complete.return_value = '{"same": 99}'
        self.assertIsNone(f.known_issue("我的岛今天又贴不到顶了"), "不在候选里的编号不认")

    def test_without_model_only_very_close(self):
        f = store()
        self.assertEqual(f.known_issue("岛贴不到顶")["id"], 1)
        self.assertIsNone(f.known_issue("岛的动画有点卡顿，贴边的时候"))

    def test_model_error_falls_back_to_floor(self):
        f = store(complete=mock.Mock(side_effect=RuntimeError("502")))
        self.assertEqual(f.known_issue("岛贴不到顶")["id"], 1)


class MountTest(unittest.TestCase):
    def test_mount_adds_reporter_once_and_hints_classifier(self):
        f = store(complete=mock.Mock(return_value=json.dumps({"items": []})))
        rec = {"mid": f"{CHAT}:m0:50", "ts": NOW - 60, "chat": "g2@chatroom", "sender": "wxid_b", "name": "小林",
               "text": "岛又贴不到顶了", "role": ""}
        it = f.get(1)
        self.assertTrue(f.mount(it, rec))
        self.assertFalse(f.mount(it, rec), "同一条不重复挂")
        self.assertEqual([r["wxid"] for r in it["reporters"]], ["wxid_a", "wxid_b"])
        self.assertEqual(it["count"], 2)
        self.assertIn("g2@chatroom", it["chats"], "别的群报的也挂上，修好时两个群都通知")
        self.assertEqual(it["mounted"], 1)
        self.assertIn("当场认出已知问题 1 次", f.brief())
        f._classify_batch([rec])
        self.assertIn("（这条报的是已有条目 #1 同一个问题）", f.complete.call_args[0][1])

    def test_classify_later_does_not_double_count(self):
        f = store()
        rec = {"mid": f"{CHAT}:m0:51", "ts": NOW - 60, "chat": CHAT, "sender": "wxid_b", "name": "小林",
               "text": "岛又贴不到顶了", "role": ""}
        it = f.get(1)
        f.mount(it, rec)
        f._merge({"ref": 1, "category": "bug", "title": "岛贴不到顶", "_msgs": [rec]}, [rec])
        self.assertEqual(it["count"], 2)
        self.assertEqual(len(it["reporters"]), 2)

    def test_bot_reply_is_not_kept_as_quote(self):
        """12-07 FB-80：浮汐的「记下了，转给煜哥看」被存成原话，开 issue 时列成了群友原话。"""
        f = store()
        u = {"mid": f"{CHAT}:m0:70", "ts": NOW - 60, "chat": CHAT, "sender": "wxid_b", "name": "小林",
             "text": "又报 GetWindowSubclass 了", "role": ""}
        bot = {"mid": f"{CHAT}:m0:71", "ts": NOW - 50, "chat": CHAT, "sender": "wxid_bot", "name": "浮汐",
               "text": "这个报错我记下了，转给煜哥看", "role": "bot"}
        f._merge({"ref": 1, "category": "bug", "title": "岛贴不到顶", "_msgs": [u, bot]}, [u, bot])
        quotes = f.get(1)["quotes"]
        self.assertTrue(any("GetWindowSubclass" in q for q in quotes))
        self.assertFalse(any("煜哥" in q for q in quotes))
        self.assertIn("浮汐自己的回复", fb.SYSTEM)


class AssistTest(unittest.TestCase):
    def bridge(self, complete_out='{"same": 1}', masters=()):
        from fuxi_bridge.app import Bridge
        b = object.__new__(Bridge)
        b.cfg = {"feedback_known_reply": True}
        b.masters = list(masters)
        b.feedback = store(complete=mock.Mock(return_value=complete_out))
        b.is_feedback_group = lambda c: c == CHAT
        b.name_of = lambda c: c
        mid = f"{CHAT}:m0:60"
        b.feedback.add(mid, NOW - 30, CHAT, "wxid_b", "小林", "岛又贴不到顶了")
        return b, {"sender_id": "wxid_b", "senderName": "小林", "_mids": [mid]}

    def test_known_block_and_mount(self):
        b, payload = self.bridge()
        out = b._known_issue(CHAT, payload, "岛又贴不到顶了")
        self.assertIn("【已核对】", out)
        self.assertIn("「岛贴不到顶」（算上他一共 2 位群友报过）", out)
        self.assertIn("现在的进度：已记录", out)
        self.assertIn("wxid_b", [r["wxid"] for r in b.feedback.get(1)["reporters"]])

    def test_not_known_owner_or_off(self):
        b, payload = self.bridge(complete_out='{"same": null}')
        self.assertEqual(b._known_issue(CHAT, payload, "岛又贴不到顶了"), "")
        b, payload = self.bridge(masters=["wxid_b"])
        self.assertEqual(b._known_issue(CHAT, payload, "岛又贴不到顶了"), "")
        b, payload = self.bridge()
        b.cfg["feedback_known_reply"] = False
        self.assertEqual(b._known_issue(CHAT, payload, "岛又贴不到顶了"), "")
        self.assertEqual(len(b.feedback.get(1)["reporters"]), 1)

    def test_other_group_tells_progress_without_mounting(self):
        b, payload = self.bridge()
        self.assertIn("【已核对】", b._known_issue("other@chatroom", payload, "岛又贴不到顶了"))
        self.assertEqual(len(b.feedback.get(1)["reporters"]), 1)


class SenderTest(unittest.TestCase):
    """12-07 20:32：小李接着补充「顶部滚动切换」，和他报的 FB-70 字面对不上，浮汐说成「没查到记录」。"""
    Q = "顶部滚动切换的时候，显示的内容和标签不一致"

    def store(self, complete=None):
        f = store(complete=complete)
        f.items.append(item(70, "页头滚动切页时内容跳到别的页", "滚动页头切换分页，内容和标签对不上",
                            reporters=("wxid_li",), ago=1800))
        return f

    def test_sender_boost_makes_own_report_a_candidate(self):
        f = self.store(complete=mock.Mock(return_value='{"same": 70}'))
        plain = dict((it["id"], s) for s, it in f.find_known(self.Q))
        mine = dict((it["id"], s) for s, it in f.find_known(self.Q, sender="wxid_li"))
        self.assertLess(plain[70], fb.KNOWN_CAND)
        self.assertGreaterEqual(mine[70], fb.KNOWN_CAND, "自己刚报过的加分")
        self.assertIsNone(f.known_issue(self.Q), "别人说同样的话够不上候选，不问模型")
        self.assertEqual(f.known_issue(self.Q, sender="wxid_li")["id"], 70)

    def test_search_is_fuzzy_and_puts_own_reports_first(self):
        f = self.store()
        self.assertEqual([it["id"] for it in f.search(self.Q)][:1], [70], "不再要求字面包含")
        self.assertEqual([it["id"] for it in f.search("设置那个页面点了打不开")][:1], [2])
        self.assertEqual([it["id"] for it in f.search("今天天气不错呀大家", sender="wxid_li")], [70],
                         "这位群友一天内报过的总带上")
        self.assertTrue(f.recent_reporter("wxid_li"))
        self.assertFalse(f.recent_reporter("wxid_zz"))
        f.get(70)["status"] = "fixed"
        self.assertFalse(f.recent_reporter("wxid_li"), "修好的不算还在跟进")


if __name__ == "__main__":
    unittest.main()
