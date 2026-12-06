"""发送队列按优先级出队、排队用时统计、群里 @ 提问慢了先应一声。合成数据，不动微信。"""

import time
import unittest
from unittest import mock

from fuxi_bridge import replying, sending
from fuxi_bridge.messages import Message
from fuxi_bridge.sending import PRIO_CHATTER, SendJob, SendQueue, SendingMixin

CHAT = "g@chatroom"


class Q(SendingMixin):
    masters = ["wxid_me"]


class QueueTest(unittest.TestCase):
    def test_owner_then_replies_then_notices_then_chatter(self):
        b = Q()
        q = SendQueue(b.send_prio)
        jobs = [SendJob(chat=CHAT, text="冷场", source="api", priority=PRIO_CHATTER),
                SendJob(chat=CHAT, text="修复通知", source="api"),
                SendJob(chat=CHAT, text="回复1", source="bot"),
                SendJob(chat="filehelper", text="/状态", source="control"),
                SendJob(chat=CHAT, text="回复2", source="bot"),
                SendJob(chat="wxid_me", text="私聊主人", source="api"),
                SendJob(chat=CHAT, text="小结", source="control")]
        for j in jobs:
            q.put(j)
        self.assertEqual(q.qsize(), 7)
        got = [q.get().text for _ in jobs]
        self.assertEqual(got, ["/状态", "私聊主人", "回复1", "回复2", "修复通知", "小结", "冷场"])
        self.assertTrue(q.empty())

    def test_bad_prio_falls_back_to_notice(self):
        q = SendQueue(lambda job: 1 / 0)
        j = SendJob(chat=CHAT, text="x")
        with self.assertLogs("fuxi", "ERROR"):
            q.put(j)
        self.assertEqual(q.get_nowait().level, sending.PRIO_NOTICE)

    def test_wait_stats(self):
        b = Q()
        b.sendq = SendQueue(b.send_prio)
        for lvl, wait in ((1, 0.2), (1, 3.0), (1, 0.4), (2, 10.0)):
            j = SendJob(chat=CHAT, text="x")
            j.level, j.t_queued = lvl, time.monotonic() - wait
            b._note_wait(j)
        st = b.queue_stats()
        self.assertEqual((st["回复"]["n"], st["回复"]["p50"], st["回复"]["max"]), (3, 0.4, 3.0))
        self.assertEqual(st["通知"]["n"], 1)
        self.assertNotIn("主人", st)
        self.assertIn("回复 0.4/3.0s（3）", b.queue_brief())
        self.assertEqual(Q().queue_brief(), "")


class R(replying.ReplyMixin, SendingMixin):
    def __init__(self, wait=25):
        self.cfg = {"slow_ack_s": wait}
        self.masters = ["wxid_me"]
        self.paused, self.halted = False, ""
        self.sent_times = []
        self.reader = mock.Mock(member_name=mock.Mock(return_value="小林"))
        self.send = mock.Mock(return_value=mock.Mock(ok=True, error=""))
        self.name_of = lambda c: c

    def rate_ok(self, chat):
        return True


def batch(text, sender="wxid_a", ago=3):
    return [Message(chat=CHAT, local_id=1, sort_seq=1, type="text", sender=sender, is_self=False,
                    create_time=int(time.time() - ago), text=text, source="", shard="m0")]


def payload(text, sender="wxid_a", at_me=True, chat_type="group"):
    return {"chat_type": chat_type, "at_me": at_me, "sender_id": sender, "senderName": "小林", "text": text}


class SlowAckTest(unittest.TestCase):
    def start(self, r, text, **kw):
        timers = []

        class FakeTimer:
            def __init__(self, delay, fn):
                self.delay, self.fn, self.daemon, self.cancelled = delay, fn, False, False
                timers.append(self)

            def start(self):
                pass

            def cancel(self):
                self.cancelled = True
        with mock.patch.object(replying.threading, "Timer", FakeTimer):
            t = r._start_slow_ack(CHAT, batch(text, sender=kw.get("sender", "wxid_a"), ago=kw.get("ago", 3)),
                                  payload(text, **{k: v for k, v in kw.items() if k != "ago"}))
        return t

    def test_question_gets_ack_after_delay(self):
        r = R()
        t = self.start(r, "@浮汐 岛怎么贴不到顶了？")
        self.assertAlmostEqual(t.delay, 22, delta=1.5)   # 从对方发消息算起 25 秒
        t.fn()
        job = r.send.call_args[0][0]
        self.assertIn(job.text, replying.ACK_TEXTS)
        self.assertEqual((job.chat, job.at, job.source), (CHAT, "小林", "bot"))
        self.assertEqual(r.slow_acks, 1)

    def test_old_message_acks_soon(self):
        t = self.start(R(), "@浮汐 为什么闪退", ago=60)
        self.assertEqual(t.delay, 1.0)

    def test_no_ack_cases(self):
        r = R()
        self.assertIsNone(self.start(r, "@浮汐 谢谢"))
        self.assertIsNone(self.start(r, "@浮汐 为什么闪退", sender="wxid_me"))
        self.assertIsNone(self.start(r, "为什么闪退", at_me=False))
        self.assertIsNone(self.start(r, "为什么闪退", chat_type="private"))
        self.assertIsNone(self.start(R(wait=0), "@浮汐 为什么闪退"))
        self.assertIsNone(R()._start_slow_ack(CHAT, batch("为什么闪退"), payload("为什么闪退"), boot_catchup=True))

    def test_paused_when_fired_sends_nothing(self):
        r = R()
        t = self.start(r, "@浮汐 能不能改个颜色")
        r.paused = True
        t.fn()
        r.send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
