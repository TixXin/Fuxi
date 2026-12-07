"""反馈人档案（认环境、来源优先级、只问一次）与闭环三态回访（发版 @ 后「好了 / 还不行」）。合成数据。"""

import os
import tempfile
import time
import unittest

from fuxi_bridge import feedback as fb
from fuxi_bridge import profiles as pf
from tests.test_feedback_followup import CHAT, NOW, bridge, item, payload, rec


class ParseEnvTest(unittest.TestCase):
    def test_platforms_and_versions(self):
        self.assertEqual(pf.parse_env("我是win11，浮屿0.3.15"),
                         {"platform": "Windows", "os": "Windows 11", "version": "0.3.15"})
        self.assertEqual(pf.parse_env("macOS 15 上也这样")["os"], "macOS 15")
        self.assertEqual(pf.parse_env("sequoia 一更新就闪")["os"], "macOS 15")
        self.assertEqual(pf.parse_env("我用的 MacBook")["platform"], "macOS")
        e = pf.parse_env("v0.3.16-beta.5 还是有")
        self.assertEqual((e["version"], e["channel"]), ("0.3.16-beta.5", "beta"))
        self.assertEqual(pf.parse_env("我用的测试版")["channel"], "beta")
        self.assertEqual(pf.parse_env("双屏，缩放150%")["display"], ["多显示器", "缩放 150%"])

    def test_noise(self):
        for text in ("窗口挡住了", "window 显示不对", "今天好卡", "winner", "既有 win 又有 mac"):
            self.assertNotIn("platform", pf.parse_env(text), text)
        self.assertEqual(pf.parse_env("今天天气不错"), {})


class ProfilesTest(unittest.TestCase):
    def setUp(self):
        self.p = pf.Profiles(os.path.join(tempfile.mkdtemp(), "profiles.json"))

    def test_learn_persist_and_env(self):
        self.assertEqual(self.p.learn("wxid_a", "小俊", "win10 双屏"), ["platform", "os", "display"])
        self.assertEqual(self.p.learn("wxid_a", "小俊", "win10"), [])
        self.p.learn("wxid_a", "小俊", "现在是 0.3.15")
        again = pf.Profiles(self.p.path)
        self.assertEqual(again.env("wxid_a"), "Windows 10 · 浮屿 0.3.15 · 多显示器")
        self.assertEqual(again.stats()["windows"], 1)

    def test_source_rank_and_platform_switch(self):
        self.p.update("wxid_a", "小俊", {"platform": "macOS", "os": "macOS 15"}, "diag")
        self.assertEqual(self.p.learn("wxid_a", "小俊", "win11"), [])          # 聊天不覆盖诊断码
        self.p.owner_set("wxid_a", "小俊", "win11")
        self.assertEqual(self.p.get("wxid_a")["os"], "Windows 11")

    def test_ask_once_and_no_empty_entries(self):
        self.p.learn("wxid_b", "路人", "今天好卡")
        self.assertNotIn("wxid_b", self.p.data)
        self.assertTrue(self.p.should_ask("wxid_b"))
        self.p.mark_asked("wxid_b", "路人")
        self.assertFalse(self.p.should_ask("wxid_b"))
        self.assertIn("问过平台", self.p.listing())


class ItemEnvTest(unittest.TestCase):
    def test_item_platform_from_profile_and_back(self):
        f = fb.Feedback(tempfile.mkdtemp())
        f.profiles = pf.Profiles(os.path.join(f.root, "profiles.json"))
        f.profiles.learn("wxid_a", "一两风", "我是 win11 0.3.15")
        new, cur = f._merge({"category": "bug", "title": "岛贴不到顶", "platform": "未知",
                             "_msgs": [rec(1, "岛贴不到顶")]}, [rec(1, "岛贴不到顶")])
        self.assertTrue(new)
        self.assertEqual(cur["platform"], "Windows")
        self.assertEqual(f.env_lines(cur), ["Windows 11 · 浮屿 0.3.15"])
        # 模型判断出平台、只有一个反馈人而档案还没有：记进档案
        _, cur2 = f._merge({"category": "bug", "title": "菜单发黑", "platform": "macOS",
                            "_msgs": [rec(2, "菜单发黑", sender="wxid_c", name="c")]},
                           [rec(2, "菜单发黑", sender="wxid_c", name="c")])
        self.assertEqual(f.profiles.platform("wxid_c"), "macOS")
        self.assertEqual(f.profiles.get("wxid_c")["src"]["platform"], "item")


class SeedTest(unittest.TestCase):
    def test_seed_from_inbox_and_items_once(self):
        f = fb.Feedback(tempfile.mkdtemp())
        f.profiles = pf.Profiles(os.path.join(f.root, "profiles.json"))
        f.add(f"{CHAT}:m9:1", time.time() - 60, CHAT, "wxid_a", "一两风", "我是 win11")
        item(f, sender="wxid_m", platform="macOS")
        self.assertEqual(f.seed_profiles(), 2)
        self.assertEqual(f.profiles.platform("wxid_a"), "Windows")
        self.assertEqual(f.profiles.platform("wxid_m"), "macOS")
        self.assertEqual(f.seed_profiles(), 0)   # 已经有档案就不再回填


class LoopTest(unittest.TestCase):
    def test_ok_kind(self):
        for text in ("好了", "更新后好了，谢谢", "可以了！", "确认修复", "没问题了"):
            self.assertEqual(fb.followup_kind(text), "ok", text)
        for text in ("好了吗", "还没好", "好的", "可以了吗", "今天搞定了一个大单子然后又去吃了饭再回来看看"):
            self.assertNotEqual(fb.followup_kind(text), "ok", text)

    def test_stage_confirm_and_stats(self):
        f = fb.Feedback(tempfile.mkdtemp())
        it = item(f, status="fixed", agent_pr=1476)
        self.assertEqual(fb.stage(it), "merged")
        f.ask_confirm([it], "v0.3.16-beta.5", now=NOW)
        self.assertEqual(fb.stage(it), "released")
        self.assertIn("等反馈人回话", f._line(it))
        self.assertIs(f.confirm_target(CHAT, "wxid_b", NOW + 60), None)   # 不是反馈人
        self.assertIs(f.confirm_target("other@chatroom", "wxid_a", NOW + 60), None)
        self.assertIs(f.confirm_target(CHAT, "wxid_a", NOW + 60), it)
        self.assertTrue(f.confirm(it, "wxid_a", NOW + 60, rec(9, "好了")))
        self.assertFalse(f.confirm(it, "wxid_a", NOW + 61, rec(9, "好了")))   # 同一条消息只记一次
        self.assertEqual(fb.stage(it), "confirmed")
        self.assertIn("反馈人说好了", f.detail(it["id"]))
        st = f.confirm_stats(now=NOW + 120)
        self.assertEqual((st["asked"], st["confirmed"], st["rate"]), (1, 1, 1.0))
        self.assertIn("1 确认", f.brief())

    def test_broken_after_confirm_ask_reopens(self):
        f = fb.Feedback(tempfile.mkdtemp())
        it = item(f, status="fixed", agent_pr=1476)
        f.ask_confirm([it], "v0.3.16-beta.5", now=NOW)
        self.assertTrue(f.note_followup(it, [rec(3, "还是不行", ts=NOW + 100)], broken=True, now=NOW + 100))
        self.assertEqual((it["status"], it["confirm"]["state"]), ("reopened", "broken"))
        self.assertEqual(f.confirm_stats(now=NOW + 200)["broken"], 1)

    def test_silent_after_a_week(self):
        f = fb.Feedback(tempfile.mkdtemp())
        it = item(f, status="fixed")
        f.ask_confirm([it], "v0.3.16", now=NOW - 8 * 86400)
        self.assertEqual(f.confirm_stats(now=NOW)["silent"], 1)

    def test_classify_records_ok_without_model_new_item(self):
        f = fb.Feedback(tempfile.mkdtemp(), complete=lambda s, t: '{"items":[]}')
        it = item(f, status="fixed")
        f.ask_confirm([it], "v0.3.16", now=NOW - 60)
        f.add(f"{CHAT}:m0:5", NOW, CHAT, "wxid_a", "一两风", "更新后好了")
        f.classify(now=NOW + 120)
        self.assertEqual(it["confirm"]["state"], "confirmed")


class AssistLoopTest(unittest.TestCase):
    def setUp(self):
        self.b = bridge()
        self.b.profiles = pf.Profiles(os.path.join(tempfile.mkdtemp(), "p.json"))
        self.it = item(self.b.feedback, agent_pr=1298)

    def test_ok_after_release_confirms_and_thanks(self):
        self.b.feedback.ask_confirm([self.it], "v0.3.16-beta.5", now=NOW - 60)
        p = payload("好了")
        self.b._assist(CHAT, p)
        self.assertEqual(self.it["confirm"]["state"], "confirmed")
        self.assertTrue(p["at_me"])
        self.assertIn("已经好了", p.get("fuxi_context", ""))

    def test_ok_without_release_is_plain_chat(self):
        p = payload("好了")
        self.b._assist(CHAT, p)
        self.assertFalse(p["at_me"])
        self.assertNotIn("confirm", self.it)

    def test_feedback_ack_asks_platform_once(self):
        self.b.cfg.set("fuyu_feedback_pct", 100)
        self.b._wait_qa_yield = lambda *a, **k: False
        self.b._notify_feedback = lambda *a, **k: None
        p = payload("设置页打开就闪退", sender="wxid_n", name="新人", msg_id=f"{CHAT}:m1:1", _mids=[])
        self.assertTrue(self.b._emit_feedback_ack(CHAT, p, p["text"], [], None))
        self.assertIn("Windows 还是 Mac", p["fuxi_context"])
        self.assertFalse(self.b.profiles.should_ask("wxid_n"))
        p2 = payload("托盘图标也不见了", sender="wxid_n", name="新人", msg_id=f"{CHAT}:m1:2", _mids=[])
        self.b._fb_ack_at = {}
        self.b._emit_feedback_ack(CHAT, p2, p2["text"], [], None)
        self.assertNotIn("Windows 还是 Mac", p2.get("fuxi_context", ""))


if __name__ == "__main__":
    unittest.main()
