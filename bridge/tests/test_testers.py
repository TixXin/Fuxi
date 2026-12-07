"""测试员与点名实测：任务解析、报名退出、挑人、点名、收回报、写回 issue。合成数据，不联网。"""

import os
import tempfile
import time
import unittest
from unittest import mock

from fuxi_bridge import feedback as fb
from fuxi_bridge import profiles as pf
from fuxi_bridge import testers as ts
from fuxi_bridge.messages import Message

CHAT = "g@chatroom"
NOW = time.time() - 600

TASK = """---
id: A11
title: 实测 Antigravity IDE 2.x 的窗口跳转（Windows 和 Mac）
status: 待做
needs: user
issue: 676
---

## 说明

A10 合入后在真机上核对 Antigravity 会话的跳转。
"""


def msg(text, sender="wxid_a", n=1, mtype="text", t=NOW, quote=None):
    return Message(chat=CHAT, local_id=n, sort_seq=n, type=mtype, sender=sender, is_self=False,
                   create_time=int(t), text=text, source="", shard="m0", quote=quote or {})


def bridge():
    root = tempfile.mkdtemp()
    b = mock.Mock()
    b.masters = ["wxid_me"]
    b.self_wxid = "wxid_bot"
    b.profiles = pf.Profiles(os.path.join(root, "p.json"))
    b.feedback = fb.Feedback(os.path.join(root, "fb"))
    b.outreach.state = {"active": {CHAT: NOW}}
    b.is_feedback_group = lambda c: c == CHAT
    b.name_of = lambda c: "浮屿用户交流群" if c == CHAT else c
    b.send = mock.Mock(return_value=mock.Mock(ok=True, error=""))
    b.kernel.complete = mock.Mock(return_value="先在 设置 → 关于 → 版本 切到测试版并更新，然后点一下岛上的会话，看能不能跳到 IDE 窗口。结果直接回群里就行～")
    t = ts.Testers(b, os.path.join(root, "testers"))
    t.tasks = {"A11": ts.parse_task(TASK), "B2": ts.parse_task(TASK.replace("A11", "B2").replace("needs: user\n", ""))}
    t._reply = mock.Mock()
    return b, t


class ParseTest(unittest.TestCase):
    def test_parse_and_filter(self):
        t = ts.parse_task(TASK)
        self.assertEqual((t["id"], t["needs"], t["issue"]), ("A11", "user", 676))
        self.assertEqual(ts.task_platforms(t), ["Windows", "macOS"])
        self.assertTrue(ts.is_field_test(t))
        self.assertFalse(ts.is_field_test({**t, "needs": ""}))
        self.assertEqual(ts.parse_task("没有头部"), {})

    def test_join_leave_regex(self):
        for s in ("报名测试员", "我想当测试员", "算我一个测试员", "可以当内测", "报名测试"):
            self.assertTrue(ts.JOIN_RE.search(s), s)
        for s in ("测试一下这个功能", "测试版有问题"):
            self.assertFalse(ts.JOIN_RE.search(s), s)
        self.assertTrue(ts.LEAVE_RE.search("退出测试员"))


class FlowTest(unittest.TestCase):
    def setUp(self):
        self.b, self.t = bridge()

    def join(self, wxid, name, env_text):
        self.b.profiles.learn(wxid, name, env_text)
        self.t.observe(msg("报名测试员", sender=wxid), name, "报名测试员")

    def test_join_and_leave(self):
        self.t.observe(msg("报名测试员"), "小俊", "报名测试员")
        self.assertEqual(len(self.b.profiles.testers()), 1)
        self.assertIn("Windows 还是 Mac", self.t._reply.call_args[0][2])
        self.b.notify_owner.assert_called_once()
        self.t.observe(msg("报名测试员", n=2), "小俊", "报名测试员")   # 已经是了：不重复回
        self.assertEqual(self.t._reply.call_count, 1)
        self.t.observe(msg("退出测试员", n=3), "小俊", "退出测试员")
        self.assertEqual(self.b.profiles.testers(), [])
        self.t.observe(msg("报名测试员", sender="wxid_me"), "煜", "报名测试员")   # 主人不算
        self.assertEqual(self.b.profiles.testers(), [])

    def test_pick_prefers_platform_coverage_and_beta(self):
        self.join("wxid_w1", "w1", "win11")
        self.join("wxid_w2", "w2", "win10 我用的测试版")
        self.join("wxid_m1", "m1", "macOS 15")
        picked = [w for w, _ in self.t.pick(self.t.tasks["A11"])]
        self.assertEqual(picked[:2], ["wxid_w2", "wxid_m1"])
        self.assertEqual(len(picked), 3)

    def test_preview_send_capture_and_write_back(self):
        self.join("wxid_w1", "w1", "win11")
        out = self.t.preview("A11")
        self.assertIn("【预览】A11", out)
        self.assertIn("切到测试版", out)
        self.assertEqual(self.t.calls["A11"]["state"], "preview")
        self.assertIn("已在「浮屿用户交流群」点名 1 位", self.t.send("A11"))
        sent = self.b.send.call_args[0][0]
        self.assertEqual((sent.chat, sent.at), (CHAT, "w1"))
        at = self.t.calls["A11"]["at"]
        # 别人说话、无关闲聊不算；结果、引用浮汐、紧跟着的截图算
        self.t.observe(msg("可以跳到了", sender="wxid_x", n=10, t=at + 60), "路人", "可以跳到了")
        self.t.observe(msg("今天吃啥", sender="wxid_w1", n=11, t=at + 60), "w1", "今天吃啥")
        self.t.observe(msg("试了，可以跳到 IDE", sender="wxid_w1", n=12, t=at + 120), "w1", "试了，可以跳到 IDE")
        self.t.observe(msg("[图片]", sender="wxid_w1", n=13, t=at + 150, mtype="image"), "w1", "[图片]")
        self.t.observe(msg("嗯", sender="wxid_w1", n=14, t=at + 160, quote={"sender": "wxid_bot"}), "w1", "嗯")
        rs = self.t.calls["A11"]["results"]
        self.assertEqual([r["kind"] for r in rs], ["text", "image", "text"])
        self.assertEqual(self.b.notify_owner.call_count, 2)   # 报名一次 + 第一条回报一次
        self.assertIn("试了，可以跳到 IDE", self.t.results("A11"))
        gh = self.b.fixflow.gh
        gh.ready.return_value = True
        self.assertIn("写到 issue #676", self.t.write_back("A11"))
        body = gh.comment.call_args[0][1]
        self.assertIn("测试员 1", body)
        self.assertNotIn("w1", body)
        self.assertIn("Windows 11", body)
        self.assertIn("已结束", self.t.close("A11") and self.t.results("A11"))

    def test_no_tester_or_unknown_task(self):
        self.assertIn("没有对得上", self.t.preview("A11"))
        self.assertIn("没找到任务", self.t.preview("Z9"))
        self.assertIn("没有待发的预览", self.t.send("A11"))

    def test_candidates_only_field_tests(self):
        self.assertEqual([t["id"] for t in self.t.candidates()], ["A11"])
        with mock.patch.object(self.t, "sync", return_value=""):
            self.assertIn("A11", self.t.listing())


class SyncTest(unittest.TestCase):
    def test_sync_lists_and_fetches_changed_only(self):
        import json
        b, t = bridge()
        b.cfg.get.return_value = "TixXin/Fuyu"
        calls = []

        def get(url, raw=False, timeout=30):
            calls.append(url)
            if url.endswith("/docs/tasks/A"):
                return json.dumps([{"type": "file", "name": "A11.md", "sha": "s1"}]).encode()
            if "/contents/" in url:
                raise RuntimeError("HTTP Error 404: Not Found")
            return TASK.encode()
        b.knowledge._get = get
        self.assertIn("1 个没结束的任务（新下载 1 个）", t.sync(force=True))
        n = len(calls)
        self.assertIn("新下载 0 个", t.sync(force=True))
        self.assertEqual(len(calls) - n, 7)   # 第二次只列目录
        self.assertEqual(t.sync(), "")          # 一小时内不重复同步


if __name__ == "__main__":
    unittest.main()
