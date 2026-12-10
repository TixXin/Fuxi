"""第三档：每周小贴士、同类用户周报（只读）、群里小调查。合成数据，不联网。"""

import json
import os
import tempfile
import time
import unittest
from unittest import mock

from fuxi_bridge import survey as sv_mod
from fuxi_bridge import tips as tips_mod
from fuxi_bridge import watch as watch_mod
from fuxi_bridge import weekly
from fuxi_bridge.knowledge import Chunk
from fuxi_bridge.messages import Message

G = "g@chatroom"
W = "w@chatroom"
THU = time.mktime((2026, 12, 10, 12, 35, 0, 0, 0, -1))   # 2026-12-10 周四


def msg(text, sender="wxid_u1", t=THU, n=1, self_=False, quote=None, mtype="text", chat=G):
    return Message(chat=chat, local_id=n, sort_seq=n, type=mtype, sender=sender, is_self=self_, create_time=int(t),
                   text=text, source="", shard="m0", quote=quote or {})


def bridge(cfg=None):
    b = mock.Mock()
    b.cfg = {"feedback_groups": [G], "group_tip_at": "周四 12:30", "quiet": "", **(cfg or {})}
    b.paused, b.halted = False, ""
    b.night.active.return_value = False
    b.masters = ["wxid_owner"]
    b.resolve_chat = lambda name: name
    b.name_of = lambda c: {G: "浮屿用户交流群", W: "fly-island用户交流1群", "wxid_owner": "煜哥 - tixxin"}.get(c, c)
    b.send.return_value = mock.Mock(ok=True, error="")
    return b


class WeeklyTest(unittest.TestCase):
    def test_parse_and_due(self):
        self.assertEqual(weekly.parse_weekly("周四 12:30"), (3, 12, 30))
        self.assertEqual(weekly.parse_weekly("星期日 9:05"), (6, 9, 5))
        self.assertIsNone(weekly.parse_weekly("每周四"))
        slot = time.mktime((2026, 12, 10, 12, 30, 0, 0, 0, -1))
        self.assertEqual(weekly.due(THU, "周四 12:30", None, 3600), slot)
        self.assertIsNone(weekly.due(THU, "周四 12:30", slot, 3600), "这一班跑过了")
        self.assertIsNone(weekly.due(THU + 7200, "周四 12:30", None, 3600), "过了补的时间")
        self.assertIsNone(weekly.due(THU, "", None, 3600))

    def test_can_post(self):
        b = bridge()
        self.assertTrue(weekly.can_post(b, THU))
        b.night.active.return_value = True
        self.assertFalse(weekly.can_post(b, THU))


class TipTest(unittest.TestCase):
    def make(self, model='{"tip": "岛上的歌词可以右键锁定位置，切歌时不会跳回去，看长歌词更方便。"}'):
        b = bridge()
        chunks = [Chunk("docs/features/music.md", "音乐 › 歌词", "歌词可以右键锁定位置……" * 5),
                  Chunk("docs/features/notify.md", "通知 › 显示内容", "在设置 → 通知 里打开显示消息内容……" * 5),
                  Chunk("docs/privacy.md", "隐私", "x" * 100)]
        b.knowledge.index.chunks = chunks
        b.knowledge.index.search.return_value = [(3.0, chunks[1])]
        b.feedback.items = [{"category": "question", "title": "通知看不到内容", "last_seen": THU - 86400}]
        b.feedback.complete = mock.Mock(return_value=model)
        return b, tips_mod.WeeklyTip(b, os.path.join(tempfile.mkdtemp(), "tips.json"))

    def test_weekly_tip_prefers_recent_questions_and_never_repeats(self):
        b, t = self.make()
        t.tick(THU)
        job = b.send.call_args.args[0]
        self.assertEqual(job.chat, G)
        self.assertTrue(job.text.startswith("【你可能不知道】岛上的歌词"))
        self.assertIn("通知 › 显示内容", b.feedback.complete.call_args.args[1])
        self.assertEqual(t.state["used"], ["通知 › 显示内容"])
        t.tick(THU + 60)
        self.assertEqual(b.send.call_count, 1, "一周只发一次")
        b.knowledge.index.search.return_value = []
        self.assertIn("来自「音乐 › 歌词」", t.command(""), "预演挑下一段没发过的")
        self.assertEqual(b.send.call_count, 1, "预演不发")

    def test_unsuitable_or_offline(self):
        b, t = self.make(model='{"tip": ""}')
        self.assertIn("都不适合", t.run(THU))
        b.send.assert_not_called()
        self.assertEqual(len(t.state["used"]), 2, "不适合的段落记下，下次跳过")
        b2, t2 = self.make()
        b2.night.active.return_value = True
        t2.tick(THU)
        b2.send.assert_not_called()


class WatchTest(unittest.TestCase):
    def test_report_is_anonymous_and_owner_only(self):
        b = bridge({"watch_groups": ["fly-island用户交流1群"], "watch_report_at": "周六 10:00"})
        b.resolve_chat = lambda name: W
        b.reader.history.return_value = (
            [msg(f"能不能加个游戏模式 第{i}次", sender=f"wxid_{i % 7}", n=i, chat=W) for i in range(30)]
            + [msg("哈哈", n=99, chat=W), msg("浮汐自己", self_=True, n=100, chat=W)])
        b.knowledge.index.chunks = [Chunk("docs/features/game.md", "全屏时隐藏", "x" * 80)]
        b.feedback.complete = mock.Mock(return_value="**需求排行**\n1. 游戏模式（约 30 次）")
        w = watch_mod.WatchReport(b, os.path.join(tempfile.mkdtemp(), "watch.json"))
        self.assertTrue(w.is_watched(W))
        self.assertFalse(w.is_watched(G))
        out = w.run(THU)
        sent = b.feedback.complete.call_args.args[1]
        self.assertIn("用户1：能不能加个游戏模式", sent)
        self.assertNotIn("wxid_", sent)
        self.assertNotIn("哈哈", sent, "太短的不要")
        self.assertIn("全屏时隐藏", sent, "带上浮屿功能目录")
        self.assertIn("【同类用户周报】「fly-island用户交流1群」", out)
        self.assertIn("30 条、7 人说话", out)
        self.assertNotIn("**", out)
        sat = time.mktime((2026, 12, 12, 10, 1, 0, 0, 0, -1))
        w.tick(sat)
        w.tick(sat + 60)
        b.notify_owner.assert_called_once()
        b.send.assert_not_called()

    def test_quiet_week_and_unset(self):
        b = bridge({"watch_groups": [W]})
        b.reader.history.return_value = [msg("能不能加个主题", chat=W)]
        w = watch_mod.WatchReport(b, os.path.join(tempfile.mkdtemp(), "watch.json"))
        self.assertIn("只有 1 条消息", w.run(THU))
        b2 = bridge({"watch_groups": []})
        self.assertIn("没设「只读的同类群」", watch_mod.WatchReport(b2, os.path.join(tempfile.mkdtemp(), "w.json")).run(THU))

    def test_daily_report_and_backfill(self):
        b = bridge({"watch_groups": [W], "watch_report_at": "09:00"})
        d = lambda day, h=9, mi=0: time.mktime((2026, 12, day, h, mi, 0, 0, 0, -1))
        talk = [msg(f"能不能加个歌词 {i}", n=i, t=d(day, 3) + i, chat=W)
                for day in (8, 10) for i in range(6)]   # 12-09 那天没人说话
        b.reader.history.side_effect = lambda chat, since: [m for m in talk if m.create_time >= since]
        b.feedback.complete = mock.Mock(return_value="1. 歌词（约 6 次）")
        b.knowledge.index.chunks = []
        w = watch_mod.WatchReport(b, os.path.join(tempfile.mkdtemp(), "watch.json"))
        now = d(10, 23, 30)
        self.assertEqual(w.missed_days(now), [d(day) for day in range(4, 11)], "第一次开：补最近 7 天")
        out = w.run(d(10), "day")
        self.assertIn("【同类用户日报】「fly-island用户交流1群」12-09 09:00 ～ 12-10 09:00，6 条", out)
        self.assertIn("最近 24 小时", b.feedback.complete.call_args.args[0])
        with mock.patch.object(watch_mod.threading, "Thread") as th:
            w.tick(now)
            slots = th.call_args.kwargs["args"][0]
            w._send_days(slots)
        texts = [c.args[0] for c in b.notify_owner.call_args_list]
        self.assertEqual(len(texts), 2, "没人说话的天不补发")
        self.assertIn("12-07 09:00 ～ 12-08 09:00", texts[0])
        self.assertIn("12-09 09:00 ～ 12-10 09:00", texts[1])
        w.tick(now + 60)
        self.assertEqual(w.missed_days(now + 60), [])
        self.assertEqual(w.missed_days(d(11, 9, 1)), [d(11)], "第二天 9 点只发一天")
        self.assertEqual(w.missed_days(d(11, 8, 59)), [])

    def test_report_time_setting(self):
        from fuxi_bridge import settings as st
        item = next(i for i in st.ITEMS if i.key == "watch_report_at")
        self.assertEqual(item.default, "09:00")
        for ok in ("09:00", "每天 9:00", "周六 10:00"):
            self.assertTrue(st.parse(item, ok))
        with self.assertRaises(ValueError):
            st.parse(item, "早上九点")

    def test_material_trims_chatter_first(self):
        b = bridge({"watch_groups": [W]})
        topic = [msg("插件下载太慢了" + "啊" * 120, n=i, t=THU - 1000 + i, chat=W) for i in range(150)]
        chatter = [msg("今天中午吃什么呢" + "呀" * 120, n=500 + i, t=THU - 2000 + i, chat=W) for i in range(150)]
        b.reader.history.return_value = chatter + topic
        w = watch_mod.WatchReport(b, os.path.join(tempfile.mkdtemp(), "watch.json"))
        text, n, _ = w.material(W, THU - 86400)
        self.assertLessEqual(len(text), watch_mod.MAX_CHARS)
        self.assertEqual(text.count("插件下载太慢了"), 150)
        self.assertEqual(n, 300)


class SurveyTest(unittest.TestCase):
    def make(self):
        b = bridge()
        b.feedback.complete = mock.Mock(return_value="有效回答 2 人。\n1. 卡：小林\n2. 不卡：阿杰")
        return b, sv_mod.Survey(b, os.path.join(tempfile.mkdtemp(), "survey.json"))

    def test_preview_post_collect_summarize(self):
        b, s = self.make()
        out = s.command("M4 的 Mac 用浮屿卡不卡 | 卡 | 不卡", now=THU)
        self.assertIn("【预览】要发到「浮屿用户交流群」", out)
        self.assertIn("1. 卡  2. 不卡", out)
        self.assertIn("浮汐整理给煜哥", out)
        b.send.assert_not_called()
        self.assertIn("发到「浮屿用户交流群」了", s.command("发", now=THU + 60))
        self.assertTrue(b.send.call_args.args[0].text.startswith("【小调查】M4 的 Mac 用浮屿卡不卡"))
        self.assertIn("先 /问卷 结束", s.command("另一个问题问问", now=THU + 120))
        b.reader.history.return_value = [
            msg("1 有点卡", sender="wxid_u1", t=THU + 300, quote={"text": "【小调查】M4 的 Mac 用浮屿卡不卡"}, mtype="quote"),
            msg("不卡", sender="wxid_u2", t=THU + 400),
            msg("我自己的话不算", sender="wxid_owner", t=THU + 500),
            msg("浮汐的话", self_=True, t=THU + 600),
        ]
        b.name_of = lambda c: {"wxid_u1": "小林", "wxid_u2": "阿杰", G: "浮屿用户交流群"}.get(c, c)
        self.assertIn("群友发言 2 条", s.command("", now=THU + 700))
        s.tick(THU + 60 + sv_mod.RUN_SEC + 1)
        told = b.notify_owner.call_args.args[0]
        self.assertTrue(told.startswith("【调查汇总】M4 的 Mac 用浮屿卡不卡\n有效回答 2 人"))
        sent = b.feedback.complete.call_args.args[1]
        self.assertIn("小林：1 有点卡（引用了这个调查）", sent)
        self.assertNotIn("我自己的话不算", sent)
        self.assertIsNone(s.state.get("active"))
        self.assertIn("没有进行中的调查", s.command("结束", now=THU + 2 * 86400))

    def test_post_needs_fresh_draft(self):
        b, s = self.make()
        self.assertIn("没有待发的调查", s.command("发", now=THU))
        s.command("你们用的是 Windows 还是 Mac", now=THU)
        self.assertIn("没有待发的调查", s.command("发", now=THU + 7200))
        self.assertIn("问题太短", s.command("卡吗", now=THU))


if __name__ == "__main__":
    unittest.main()
