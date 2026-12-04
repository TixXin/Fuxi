"""发版公告：预览 → /发布 才发群，或直接发；幂等键；过期；微信不在线时排队、登回来补发；失败的可以重来、主人 /补发。"""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

from fuxi_bridge import announce, control
from fuxi_bridge.messages import Message

OFFLINE = "进入会话时出错（未粘贴任何内容）：找不到微信主窗口（未登录、待确认或已退出），放弃发送"


class Night:
    busy = False

    def __init__(self):
        self.on = False

    def active(self, b, now=None):
        return self.on


class FakeBridge:
    def __init__(self):
        self.sent = []
        self.fail_on = None
        self.error = "进不去会话"
        self.allowlist = mock.Mock()
        self.allowlist.allows.return_value = False
        self.names_cache = {}
        self.state = "ok"   # 微信窗口状态
        self.sender = mock.Mock()
        self.sender.window_state.side_effect = lambda: self.state
        self.night = Night()
        self.relogin_timer = None
        self.halted = ""
        self.keyring = mock.Mock(keys={"session/session.db": b"k", "message/message_0.db": b"k"})
        self.told = []

    def name_of(self, chat):
        return {"g@chatroom": "浮屿用户交流群"}.get(chat, chat)

    def tell_owner(self, text):
        self.told.append(text)

    def send(self, job):
        self.sent.append((job.chat, job.text, bool(job.image), job.source))
        job.ok = self.fail_on is None or not self.fail_on(job)
        job.error = "" if job.ok else self.error
        return job


class AnnounceTest(unittest.TestCase):
    def setUp(self):
        self.b = FakeBridge()
        self.root = tempfile.mkdtemp()
        self.a = announce.Announcer(self.b, self.root)

    def test_preview_then_publish(self):
        it, created = self.a.create("fuyu-v1.2.3", "g@chatroom", "浮屿 v1.2.3 已更新", b"png", ".png")
        self.assertTrue(created)
        self.assertEqual([s[0] for s in self.b.sent], ["filehelper"] * 3)      # 说明、图、正文
        self.assertIn(f"/发布 {it['code']}", self.b.sent[0][1])
        self.b.sent.clear()
        it = self.a.publish()
        self.assertEqual(it["status"], "sent")
        self.assertEqual(self.b.sent, [("g@chatroom", None, True, "api"), ("g@chatroom", "浮屿 v1.2.3 已更新", False, "api")])
        self.assertFalse(os.path.exists(os.path.join(self.root, os.path.basename(it["image"]))))

    def test_direct_skips_preview(self):
        it, created = self.a.create("fuyu-v1.2.4", "g@chatroom", "浮屿 v1.2.4 已更新", b"png", ".png", confirm=False)
        self.assertTrue(created)
        self.assertEqual(it["status"], "sent")
        self.assertEqual(self.b.sent, [("g@chatroom", None, True, "api"), ("g@chatroom", "浮屿 v1.2.4 已更新", False, "api")])
        self.b.sent.clear()
        it, created = self.a.create("fuyu-v1.2.4", "g@chatroom", "again", None, confirm=False)
        self.assertEqual((created, it["status"], self.b.sent), (False, "sent", []))

    def test_direct_failure_recorded(self):
        self.b.fail_on = lambda j: True
        it, _ = self.a.create("y", "g@chatroom", "字", None, confirm=False)
        self.assertEqual(it["status"], "failed")
        self.assertEqual(self.a.pending(), [])

    def test_idempotent_key(self):
        self.a.create("k", "g@chatroom", "hi", None)
        n = len(self.b.sent)
        it, created = self.a.create("k", "g@chatroom", "hi again", None)
        self.assertFalse(created)
        self.assertEqual(len(self.b.sent), n)
        self.a.publish()
        it, created = announce.Announcer(self.b, self.root).create("k", "g@chatroom", "hi", None)  # 重启后仍记得
        self.assertEqual((created, it["status"]), (False, "sent"))

    def test_needs_code_when_several(self):
        a1, _ = self.a.create("a", "g@chatroom", "一", None)
        self.a.create("b", "g@chatroom", "二", None)
        with self.assertRaises(announce.AnnounceError):
            self.a.publish()
        self.assertEqual(self.a.cancel(a1["code"])["status"], "cancelled")
        self.assertEqual(self.a.publish()["text"], "二")

    def test_expire(self):
        it, _ = self.a.create("old", "g@chatroom", "旧的", None)
        it["created"] -= announce.TTL + 1
        self.assertEqual(self.a.pending(), [])
        self.assertEqual(self.a.get("old")["status"], "expired")

    def test_failed_half_way_not_retried(self):
        self.a.create("x", "g@chatroom", "字", b"img")
        self.b.fail_on = lambda j: j.text == "字"
        it = self.a.publish()
        self.assertEqual(it["status"], "failed")
        with self.assertRaises(announce.AnnounceError):
            self.a.publish(it["code"])

    def test_requires_key_and_content(self):
        with self.assertRaises(announce.AnnounceError):
            self.a.create("", "g@chatroom", "x", None)
        with self.assertRaises(announce.AnnounceError):
            self.a.create("k2", "g@chatroom", None, None)

    def test_post_release_sync_notes_changelog_to_kernel_memory(self):
        class FakeFuyu:
            def __init__(self):
                self.synced = 0
                self.asked = []

            def sync(self):
                self.synced += 1
                return "ok"

            def release_notes(self, tag="", limit=1200, fetch_missing=True):
                self.asked.append((tag, limit, fetch_missing))
                return "【浮屿 v0.3.16-beta.2（测试版，2026-12-04 发布）】\n## 更新内容\n- 插件开发调试日志与重新加载"

        class FakeKB:
            def __init__(self):
                self.synced = 0

            def sync(self):
                self.synced += 1
                return "kb ok"

        class FakeMemo:
            def __init__(self):
                self.noted = []

            def bot_sent(self, chat, *, text=None, image=False, source="control", now=None):
                self.noted.append((chat, text, source))

        self.b.fuyu = FakeFuyu()
        self.b.knowledge = FakeKB()
        self.b.memo = FakeMemo()

        self.a._sync_release_after_send({
            "key": "fuyu-v0.3.16-beta.2",
            "chat_id": "g@chatroom",
            "text": "浮屿 v0.3.16-beta.2 已更新（测试版）",
        })
        self.assertEqual(self.b.fuyu.synced, 1)
        self.assertEqual(self.b.knowledge.synced, 1)
        self.assertEqual(self.b.fuyu.asked, [("v0.3.16-beta.2", 1200, True)])
        self.assertEqual(len(self.b.memo.noted), 1)
        chat, text, source = self.b.memo.noted[0]
        self.assertEqual((chat, source), ("g@chatroom", "api"))
        self.assertIn("v0.3.16-beta.2", text)
        self.assertIn("插件开发调试日志", text)


class OfflineQueueTest(unittest.TestCase):
    """微信不在线时排队，登回来稳定一会儿再发（v0.3.15-beta.4 落在夜间下线里被直接判失败）。"""

    def setUp(self):
        self.b = FakeBridge()
        self.root = tempfile.mkdtemp()
        self.a = announce.Announcer(self.b, self.root)

    def flush(self, now=None):
        now = time.time() if now is None else now
        self.assertIsNone(self.a.tick(now))                      # 刚能发：先稳定一会儿
        t = self.a.tick(now + announce.SETTLE + 1)
        self.assertIsNotNone(t)
        t.join(5)
        return t

    def test_logged_out_queues_then_sends_when_back(self):
        self.b.state = "login"
        it, created = self.a.create("fuyu-v1.3.0", "g@chatroom", "浮屿 v1.3.0 已更新", b"png", ".png", confirm=False)
        self.assertEqual((created, it["status"], it["wait"]), (True, "queued", "微信未登录或待手机确认"))
        self.assertEqual(self.b.sent, [])
        self.assertEqual(self.a.public(it)["status_zh"], "等微信上线")
        it2, created = self.a.create("fuyu-v1.3.0", "g@chatroom", "again", None, confirm=False)   # 排队中：幂等
        self.assertEqual((created, it2["status"], self.b.sent), (False, "queued", []))
        self.assertIn("fuyu-v1.3.0", self.a.listing())
        self.assertIsNone(self.a.tick())                         # 还没登回来
        self.b.state = "ok"
        self.flush()
        self.assertEqual(it["status"], "sent")
        self.assertEqual(self.b.sent, [("g@chatroom", None, True, "api"), ("g@chatroom", "浮屿 v1.3.0 已更新", False, "api")])
        self.assertFalse(os.path.exists(it["image"]))
        self.assertNotIn("wait", it)
        self.assertIsNone(self.a.tick(time.time() + 3600))       # 发完了，不再发

    def test_night_offline_queues(self):
        self.b.night.on = True
        it, _ = self.a.create("fuyu-v1.3.1", "g@chatroom", "字", b"png", confirm=False)
        self.assertEqual((it["status"], it["wait"]), ("queued", "夜间下线中"))
        self.assertIsNone(self.a.tick(time.time() + 3600))
        self.b.night.on = False
        self.flush()
        self.assertEqual(it["status"], "sent")
        self.assertEqual(len(self.b.sent), 2)

    def test_waits_for_keys_and_halt(self):
        self.b.state = "login"
        it, _ = self.a.create("k", "g@chatroom", "字", None, confirm=False)
        self.b.state = "ok"
        self.b._last_wx_state = "login"                          # 登回来了但还没重扫密钥
        self.assertEqual(self.a.offline_reason(), "微信刚登回来，还在重扫密钥")
        self.assertIsNone(self.a.tick(time.time() + 3600))
        self.b._last_wx_state = "ok"
        self.b.halted = "12:00 发错会话"
        self.assertIsNone(self.a.tick(time.time() + 3600))
        self.b.halted = ""
        self.b.keyring.keys = {}
        self.assertIsNone(self.a.tick(time.time() + 3600))
        self.b.keyring.keys = {"message/message_0.db": b"k"}
        self.flush()
        self.assertEqual(it["status"], "sent")

    def test_dropped_mid_way_resumes_with_the_rest(self):
        """图发出去了、发字时微信掉了：排队，回来只补字，不重复发图。"""
        self.b.fail_on = lambda j: j.text is not None
        self.b.error = OFFLINE
        it, _ = self.a.create("fuyu-v1.3.2", "g@chatroom", "字", b"png", confirm=False)
        self.assertEqual((it["status"], it["done"]), ("queued", ["image"]))
        self.assertEqual(announce.Announcer(self.b, self.root).get("fuyu-v1.3.2")["done"], ["image"])   # 落盘了
        self.b.fail_on, self.b.sent = None, []
        self.flush()
        self.assertEqual(it["status"], "sent")
        self.assertEqual(self.b.sent, [("g@chatroom", "字", False, "api")])

    def test_someone_using_wechat_queues(self):
        self.b.fail_on = lambda j: True
        self.b.error = "有人在用微信，等了 60 秒还没停手，这条没发"
        it, _ = self.a.create("k", "g@chatroom", "字", None, confirm=False)
        self.assertEqual((it["status"], it["wait"]), ("queued", "有人在用微信"))

    def test_queued_too_long_fails(self):
        self.b.state = "login"
        it, _ = self.a.create("k", "g@chatroom", "字", b"png", confirm=False)
        it["queued_at"] -= announce.QUEUE_TTL + 1
        self.assertEqual(self.a.get("k")["status"], "failed")
        self.assertIn("排队 24 小时还没发出去", it["error"])
        self.assertTrue(os.path.exists(it["image"]))              # 失败的留着图，好补发

    def test_failure_after_queue_tells_owner(self):
        self.b.state = "login"
        it, _ = self.a.create("fuyu-v1.3.3", "g@chatroom", "字", None, confirm=False)
        self.b.state = "ok"
        self.b.fail_on = lambda j: True                          # 回来后真失败了（不是掉线）
        self.flush()
        self.assertEqual(it["status"], "failed")
        self.assertIn("/补发 1.3.3", self.b.told[0])

    def test_preview_while_offline_is_sent_later(self):
        self.b.state = "login"
        it, created = self.a.create("fuyu-v1.3.4", "g@chatroom", "字", b"png")
        self.assertEqual((created, it["status"], it["preview_due"], self.b.sent), (True, "pending", True, []))
        self.b.state = "ok"
        self.flush()
        self.assertEqual([s[0] for s in self.b.sent], ["filehelper"] * 3)
        self.assertNotIn("preview_due", it)
        self.assertEqual(it["status"], "pending")               # 还是等主人 /发布
        it["created"] -= announce.TTL + 1                       # 24 小时从预览真正发出时算
        self.assertEqual(self.a.pending(), [it])
        self.assertEqual(self.a.publish()["status"], "sent")

    def test_restart_mid_send_is_not_resent(self):
        with open(os.path.join(self.root, "announce.json"), "w") as f:
            json.dump({"items": {"k": {"key": "k", "code": "123", "chat_id": "g@chatroom", "to": "群", "text": "字",
                                       "image": None, "status": "sending", "created": time.time(),
                                       "updated": time.time()}}}, f)
        a = announce.Announcer(self.b, self.root)
        self.assertEqual(a.get("k")["status"], "failed")
        self.assertIsNone(a.tick(time.time() + 3600))
        self.assertEqual(self.b.sent, [])


class ResendTest(unittest.TestCase):
    """失败、过期的同 key 再调 /announce 会重来；主人 /补发。"""

    def setUp(self):
        self.b = FakeBridge()
        self.root = tempfile.mkdtemp()
        self.a = announce.Announcer(self.b, self.root)

    def test_failed_key_is_sent_again(self):
        self.b.fail_on = lambda j: True
        it, _ = self.a.create("fuyu-v1.2.5", "g@chatroom", "字", b"png", confirm=False)
        self.assertEqual(it["status"], "failed")
        self.assertTrue(os.path.exists(it["image"]))              # 失败的留着图
        old_img = it["image"]
        self.b.fail_on, self.b.sent = None, []
        it, created = self.a.create("fuyu-v1.2.5", "g@chatroom", "字", b"png2", confirm=False)
        self.assertEqual((created, it["status"], it["tries"]), (True, "sent", 2))
        self.assertEqual(len(self.b.sent), 2)
        self.assertFalse(os.path.exists(old_img))
        it, created = self.a.create("fuyu-v1.2.5", "g@chatroom", "字", b"png", confirm=False)   # 发出了：幂等
        self.assertEqual((created, len(self.b.sent)), (False, 2))

    def test_old_failed_record_without_image(self):
        """线上 beta.4 那种旧记录：失败时图已经删了，再推一次同 key 用新图重发。"""
        self.a.items["fuyu-v0.3.15-beta.4"] = {
            "key": "fuyu-v0.3.15-beta.4", "code": "817", "chat_id": "g@chatroom", "to": "浮屿用户交流群",
            "text": "浮屿 v0.3.15-beta.4 已更新", "image": os.path.join(self.root, "817-1.png"), "status": "failed",
            "created": time.time() - 3600, "updated": time.time() - 3600, "at": "", "error": OFFLINE}
        with self.assertRaises(announce.AnnounceError) as e:
            self.a.resend("beta.4")
        self.assertIn("图片已经删了", str(e.exception))
        self.assertIn("让浮屿再推一次", self.a.status_text("0.3.15-beta.4"))
        it, created = self.a.create("fuyu-v0.3.15-beta.4", "g@chatroom", "浮屿 v0.3.15-beta.4 已更新", b"png", confirm=False)
        self.assertEqual((created, it["status"]), (True, "sent"))
        self.assertEqual(self.b.sent, [("g@chatroom", None, True, "api"),
                                       ("g@chatroom", "浮屿 v0.3.15-beta.4 已更新", False, "api")])

    def test_expired_preview_is_previewed_again(self):
        it, _ = self.a.create("fuyu-v1.2.6", "g@chatroom", "字", None)
        it["created"] -= announce.TTL + 1
        self.assertEqual(self.a.get("fuyu-v1.2.6")["status"], "expired")
        self.b.sent = []
        it, created = self.a.create("fuyu-v1.2.6", "g@chatroom", "字", None)
        self.assertEqual((created, it["status"]), (True, "pending"))
        self.assertEqual([s[0] for s in self.b.sent], ["filehelper"] * 2)

    def test_resend(self):
        self.b.fail_on = lambda j: True
        self.a.create("fuyu-v1.2.7", "g@chatroom", "字", b"png", confirm=False)
        self.a.create("fuyu-v1.2.7-beta.1", "g@chatroom", "字", None, confirm=False)
        self.b.fail_on, self.b.sent = None, []
        with self.assertRaises(announce.AnnounceError) as e:
            self.a.resend("v1.2")
        self.assertIn("匹配到多条", str(e.exception))
        it = self.a.resend("v1.2.7")                              # 版本号精确匹配 fuyu-v1.2.7
        self.assertEqual((it["key"], it["status"]), ("fuyu-v1.2.7", "sent"))
        self.assertEqual(len(self.b.sent), 2)
        with self.assertRaises(announce.AnnounceError) as e:
            self.a.resend("1.2.7")
        self.assertIn("不重复发", str(e.exception))
        self.assertEqual(self.a.resend("")["key"], "fuyu-v1.2.7-beta.1")   # 不写就补最近一条失败的
        with self.assertRaises(announce.AnnounceError):
            self.a.resend("")
        with self.assertRaises(announce.AnnounceError):
            self.a.resend("9.9.9")

    def test_resend_while_offline_queues(self):
        self.b.fail_on = lambda j: True
        self.a.create("fuyu-v1.2.8", "g@chatroom", "字", None, confirm=False)
        self.b.fail_on, self.b.state = None, "login"
        it = self.a.resend("1.2.8")
        self.assertEqual(it["status"], "queued")
        self.assertIn("已排队", self.a.outcome(it))


class AnnounceControlTest(unittest.TestCase):
    def test_commands(self):
        b = FakeBridge()
        b.announcer = announce.Announcer(b, tempfile.mkdtemp())
        c = control.Control(b)
        self.assertEqual(c.handle("/待发"), "没有等确认的公告。")
        it, _ = b.announcer.create("k", "g@chatroom", "发版啦", None)
        self.assertIn(f"#{it['code']}", c.handle("/待发"))
        self.assertIn("没有等确认的 #000", c.handle("/发布 000"))
        self.assertEqual(c.handle(f"/发布 #{it['code']}"), f"#{it['code']} 已发到「浮屿用户交流群」。")
        self.assertEqual(c.handle("/取消"), "没有等确认的公告。")

    def test_resend_command(self):
        b = FakeBridge()
        b.announcer = announce.Announcer(b, tempfile.mkdtemp())
        c = control.Control(b)
        self.assertIn("没有发失败或过期的公告", c.handle("/补发"))
        b.fail_on = lambda j: True
        b.announcer.create("fuyu-v0.3.15-beta.4", "g@chatroom", "发版啦", b"png", confirm=False)
        self.assertIn("进不去会话", c.handle("/补发"))            # 不带参数：列出没发出去的
        b.fail_on = None
        self.assertEqual(c.handle("/补发 0.3.15-beta.4"), "「fuyu-v0.3.15-beta.4」已发到「浮屿用户交流群」。")
        self.assertIn("不重复发", c.handle("/resend fuyu-v0.3.15-beta.4"))

    def test_only_owner_can_resend(self):
        def m(**kw):
            base = dict(chat="g@chatroom", local_id=1, sort_seq=1, type="text", sender="wxid_member", is_self=False,
                        create_time=0, text="/补发 0.3.15-beta.4", source="", shard="message_0.db")
            return Message(**(base | kw))
        owners = ["wxid_owner"]
        self.assertFalse(control.is_command(m(), "wxid_bot", owners))
        self.assertFalse(control.is_command(m(chat="wxid_member"), "wxid_bot", owners))
        self.assertTrue(control.is_command(m(sender="wxid_owner"), "wxid_bot", owners))
        self.assertTrue(control.is_command(m(chat="wxid_owner", sender="wxid_owner"), "wxid_bot", owners))
        self.assertTrue(control.is_command(m(chat="filehelper", is_self=True, sender=""), "wxid_bot", owners))


class OwnerAgentAnnounceTest(unittest.TestCase):
    """主人私聊问公告能查到记录和原因；让她补发要先确认；群友不行。"""

    def test_status_and_resend(self):
        from tests.test_owner_agent import make_bridge, p
        b, ag = make_bridge()
        fake = FakeBridge()
        fake.fail_on = lambda j: True
        b.announcer = announce.Announcer(fake, tempfile.mkdtemp())
        b.announcer.create("fuyu-v0.3.15-beta.4", "g@chatroom", "发版啦", b"png", confirm=False)
        b.kernel.complete.return_value = '{"mode":"act","calls":[{"tool":"announce_status","args":{"query":"0.3.15-beta.4"}}]}'
        out = ag.maybe_handle("wxid_owner", p("beta.4 的公告为什么没发", chat_type="private", at_me=False))
        self.assertIn("发送失败", out)
        self.assertIn("进不去会话", out)
        self.assertIn("fuyu-v0.3.15-beta.4", b.kernel.complete.call_args.args[1])   # 路由器看得到公告记录
        b.kernel.complete.return_value = '{"mode":"act","calls":[{"tool":"announce_resend","args":{"query":"beta.4"}}]}'
        fake.fail_on, fake.sent = None, []
        out = ag.maybe_handle("wxid_owner", p("那你补发一下", chat_type="private", at_me=False))
        self.assertIn("【确认】", out)
        self.assertEqual(fake.sent, [])
        out = ag.maybe_handle("wxid_owner", p("好", chat_type="private", at_me=False))
        self.assertEqual(out, "「fuyu-v0.3.15-beta.4」已发到「浮屿用户交流群」。")
        self.assertEqual(len(fake.sent), 2)
        b.kernel.complete.reset_mock()
        self.assertIsNone(ag.maybe_handle("g@chatroom", p("@浮汐 把 beta.4 公告补发一下", sender="wxid_u1")))
        b.kernel.complete.assert_not_called()


if __name__ == "__main__":
    unittest.main()
