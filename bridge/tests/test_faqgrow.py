"""问答沉淀：每周日把群问答交给模型挑，写进浮屿 docs/faq.md 开 PR（不合并）、私聊主人。合成数据，不联网。"""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

from fuxi_bridge import faqgrow as fg
from fuxi_bridge import feedback as fb
from fuxi_bridge import groupqr

SUN_2105 = time.mktime((2026, 12, 6, 21, 5, 0, 0, 0, -1))   # 2026-12-06 是周日
NOW = SUN_2105

EXISTING = "# 常见问题\n\n说明。\n\n## 浮屿怎么切到测试版？\n\n设置 → 关于 → 版本 里切换。\n"


class FakeGh:
    def __init__(self, text=EXISTING, ready=True):
        self.text, self.ready, self.published = text, ready, []

    def get_file(self, path):
        if self.text is None:
            raise groupqr.QrError("GitHub GET /contents/docs/faq.md 返回 404：Not Found")
        return self.text.encode()

    def publish(self, files, branch, title, body, merge=True):
        self.published.append((files, branch, title, body, merge))
        return {"number": 1500, "url": "https://github.com/TixXin/Fuyu/pull/1500", "merged": False, "error": ""}


def q_item(iid, title, quotes, ago=86400, status="answered"):
    ts = NOW - ago
    return {"id": iid, "category": "question", "title": title, "detail": "", "status": status,
            "first_seen": ts, "last_seen": ts, "quotes": quotes, "reporters": [], "chats": []}


def bridge(gh, out):
    b = mock.Mock()
    b.halted = ""
    b.cfg = {"faq_grow": True}
    b.feedback = fb.Feedback(tempfile.mkdtemp(), complete=mock.Mock(return_value=json.dumps(out, ensure_ascii=False)))
    b.feedback.items = [
        q_item(1, "怎么关掉尺寸提示", ["21:00 小林：调整大小的标识怎么关掉", "21:01 煜：设置 → 外观 → 关掉「显示尺寸提示」"]),
        q_item(2, "支持 Linux 吗", ["20:00 阿杰：支持 linux 吗", "20:02 浮汐：暂时只有 Windows 和 macOS"]),
        q_item(3, "很久以前的", ["a：x", "b：y"], ago=30 * 86400),
        q_item(4, "只有问没有答", ["c：这是啥"]),
        {**q_item(5, "bug 不算", ["a：x", "b：y"]), "category": "bug"},
    ]
    b.knowledge.faq_list.return_value = [{"id": 1, "q": "浮屿收费吗", "a": "免费"}]
    b.notify_owner = mock.Mock()
    return b


GOOD = {"entries": [
    {"q": "怎么关掉调整大小时的尺寸提示？", "a": "设置 → 外观 → 关掉「显示尺寸提示」。", "from": [1]},
    {"q": "浮屿怎么切到测试版", "a": "重复的", "from": [2]},            # FAQ 里已有
    {"q": "浮屿收费吗？", "a": "免费", "from": [2]},                     # 本地问答已有
    {"q": "编造的", "a": "x", "from": [99]},                              # 不是候选
    {"q": "浮屿支持 Linux 吗？", "a": "", "from": [2]},                   # 没答案
]}


class SlotTest(unittest.TestCase):
    def test_slot_and_due(self):
        self.assertEqual(fg.slot_before(SUN_2105), time.mktime((2026, 12, 6, 21, 0, 0, 0, 0, -1)))
        self.assertEqual(fg.slot_before(SUN_2105 - 3600), time.mktime((2026, 11, 29, 21, 0, 0, 0, 0, -1)))
        wed = time.mktime((2026, 12, 9, 10, 0, 0, 0, 0, -1))
        self.assertEqual(fg.slot_before(wed), time.mktime((2026, 12, 6, 21, 0, 0, 0, 0, -1)))
        f = fg.FaqGrow(bridge(FakeGh(), GOOD), tempfile.mkdtemp(), gh=FakeGh())
        self.assertTrue(f.due(SUN_2105))
        self.assertTrue(f.due(SUN_2105 + 13 * 3600), "周日没在线，周一白天补")
        self.assertFalse(f.due(wed), "过了补的时间就等下周")
        f.state["slot"] = fg.slot_before(SUN_2105)
        self.assertFalse(f.due(SUN_2105 + 60))


class RunTest(unittest.TestCase):
    def test_weekly_pr_appends_new_entries_only(self):
        gh = FakeGh()
        b = bridge(gh, GOOD)
        f = fg.FaqGrow(b, tempfile.mkdtemp(), gh=gh)
        f.tick(SUN_2105)
        prompt = b.feedback.complete.call_args[0][1]
        self.assertIn("- 浮屿怎么切到测试版？", prompt)
        self.assertIn("- 浮屿收费吗", prompt)
        self.assertIn("#1 怎么关掉尺寸提示", prompt)
        self.assertNotIn("很久以前", prompt)
        self.assertNotIn("只有问没有答", prompt)
        self.assertNotIn("bug 不算", prompt)
        files, branch, title, body, merge = gh.published[0]
        self.assertFalse(merge, "FAQ 要主人看过才合")
        self.assertTrue(branch.startswith("faq/weekly-20261206-"))
        self.assertIn("add 1 questions", title)
        text = files[fg.FAQ_PATH].decode()
        self.assertTrue(text.startswith(EXISTING))
        self.assertTrue(text.endswith("\n## 怎么关掉调整大小时的尺寸提示？\n\n设置 → 外观 → 关掉「显示尺寸提示」。\n"))
        self.assertNotIn("编造的", text)
        self.assertIn("FB-1", body)
        told = b.notify_owner.call_args[0][0]
        self.assertIn("PR #1500：https://github.com/TixXin/Fuyu/pull/1500", told)
        self.assertIn("回「合并」", told)
        self.assertEqual(f.state["seen"], {"1": 1500, "2": "skip"})
        self.assertFalse(f.due(SUN_2105 + 60))
        self.assertEqual(f.run(SUN_2105 + 120), "这周没有新的群问答", "送过的不再送")

    def test_new_file_and_no_token(self):
        gh = FakeGh(text=None)
        f = fg.FaqGrow(bridge(gh, GOOD), tempfile.mkdtemp(), gh=gh)
        f.run(SUN_2105)
        text = gh.published[0][0][fg.FAQ_PATH].decode()
        self.assertTrue(text.startswith(fg.HEADER))
        gh = FakeGh(ready=False)
        b = bridge(gh, GOOD)
        f = fg.FaqGrow(b, tempfile.mkdtemp(), gh=gh)
        f.run(SUN_2105)
        self.assertEqual(gh.published, [])
        self.assertIn("没配 FUXI_GITHUB_QR_TOKEN", b.notify_owner.call_args[0][0])

    def test_dry_run_changes_nothing(self):
        gh = FakeGh()
        f = fg.FaqGrow(bridge(gh, GOOD), tempfile.mkdtemp(), gh=gh)
        out = f.run(SUN_2105, dry=True)
        self.assertIn("【预演】", out)
        self.assertIn("怎么关掉调整大小时的尺寸提示", out)
        self.assertEqual(gh.published, [])
        self.assertEqual(f.state.get("seen"), {})

    def test_nothing_worth_adding(self):
        gh = FakeGh()
        b = bridge(gh, {"entries": []})
        f = fg.FaqGrow(b, tempfile.mkdtemp(), gh=gh)
        self.assertIn("没有要进 FAQ 的", f.run(SUN_2105))
        self.assertEqual(gh.published, [])
        b.notify_owner.assert_not_called()

    def test_error_tells_owner_once_per_week(self):
        gh = FakeGh()
        b = bridge(gh, GOOD)
        b.feedback.complete.side_effect = RuntimeError("内核 502")
        f = fg.FaqGrow(b, tempfile.mkdtemp(), gh=gh)
        f.tick(SUN_2105)
        self.assertIn("内核 502", b.notify_owner.call_args[0][0])
        f.tick(SUN_2105 + 120)
        self.assertEqual(b.notify_owner.call_count, 1)
        self.assertTrue(os.path.exists(f._path()))

    def test_off_does_nothing(self):
        gh = FakeGh()
        b = bridge(gh, GOOD)
        b.cfg["faq_grow"] = False
        f = fg.FaqGrow(b, tempfile.mkdtemp(), gh=gh)
        f.tick(SUN_2105)
        b.feedback.complete.assert_not_called()


if __name__ == "__main__":
    unittest.main()
