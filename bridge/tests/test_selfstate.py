"""实时自身状态、无暗号派单、发 beta、拦空头承诺。

回归用例来自 2026-12-05 主人（煜哥）和浮汐的真实对话：
- 群里「@浮汐 你能查 mac 正在跑的 agent 的任务进度吗」→「查不到…没接口」；「那你能读取 fuxi 后台吗」→「读不了」；
  「那你能读取什么 能操控什么」→ 一张含糊又不对的清单；
- 「你今天都干了啥」→「今天没干啥正经事…读了几遍 release 页面」，那天自动驾驶合了 3 个 PR、发了 v0.3.16-beta.4；
- 「给你今晚下个目标任务 适配 Linux 系统 并发正式版」→「这个我现在做不了…就说「让 mac 处理：……」」；
- 私聊「发 beta」→「这个我现在做不了」；
- 「你全网调研 … 整理个分析报告和方案出来 私发给我」→「行，那就开跑…跑完私发给你」，之后什么都没发。
"""

import os
import time
import unittest
from unittest import mock

from fuxi_bridge import assist, autopilot as ap_mod, owner_agent as oa, promise, selfstate
from tests.test_remote_agent import make_bridge as remote_bridge


def dm(text):
    return {"chat_type": "private", "sender_id": "wxid_owner", "user_id": "wxid_owner", "chat_id": "wxid_owner",
            "text": text, "at_me": False, "reply_to_bot": False, "self_names": ["浮汐"], "senderName": "煜哥"}


def grp(text, sender="wxid_owner", at_me=True):
    return {"chat_type": "group", "sender_id": sender, "user_id": sender, "chat_id": "g@chatroom",
            "text": text, "at_me": at_me, "reply_to_bot": False, "self_names": ["浮汐"], "senderName": "煜哥"}


def state_bridge(with_autopilot=True):
    """自动驾驶今天合了 3 个 PR、发了 v0.3.16-beta.4；Mac 节点在线。"""
    b = remote_bridge()
    b.owner_agent = b.agent
    b.halted = ""
    now = time.time()
    b.feedback.items = [
        {"id": 60 + i, "category": "bug", "title": f"问题{i}", "status": "new", "first_seen": now - 7200,
         "last_seen": now - 600, "count": 1, "reporters": [], "quotes": [], "issue": 1400 + i, "chats": ["g@chatroom"],
         "autopilot": {"stage": "released", "pr": 1410 + i, "started_at": now - 3600, "merged_at": now - 1800,
                       "released_at": now - 900, "released_in": "v0.3.16-beta.4"}}
        for i in range(3)
    ]
    b.fuyu.latest.side_effect = lambda prerelease=False: (
        {"tag_name": "v0.3.16-beta.4"} if prerelease else {"tag_name": "v0.3.15"})
    if with_autopilot:
        b.cfg.set("autopilot_mode", "beta")
        b.autopilot = ap_mod.Autopilot(b, os.path.join(b.remote.root, "autopilot.json"))
        b.autopilot._all_gh_views = lambda: []
        b.autopilot.meta["beta_last"] = {"event": "released", "tag": "v0.3.16-beta.4", "at": now - 900}
    b.remote.heartbeat("mac", "MacBookPro")
    return b


class SelfStateTest(unittest.TestCase):
    def test_owner_summary_is_real_and_short(self):
        b = state_bridge()
        s = selfstate.build(b, owner=True)
        self.assertLessEqual(len(s), selfstate.LIMIT)
        self.assertIn("不许说「查不到 / 没接口 / 读不了」", s)
        self.assertIn("合并 PR", s)                           # 来自主人工具白名单
        self.assertIn("派任务给 Mac/Win 上的 Claude", s)
        self.assertIn("立即发 beta", s)
        self.assertRegex(s, r"另有 \d+ 条 / 遥控指令")          # 来自 control.HELP
        self.assertIn("自动驾驶：自动合并并自动发 beta", s)
        self.assertIn("今天开工 3、合并 PR 3 个、随版发布 3 条，今天发了 v0.3.16-beta.4", s)
        self.assertIn("mac:在线", s)
        self.assertIn("正式版 v0.3.15、测试版 v0.3.16-beta.4", s)

    def test_one_broken_source_does_not_break_summary(self):
        b = state_bridge()
        b.autopilot.mode = mock.Mock(side_effect=RuntimeError("坏了"))
        b.remote.brief = mock.Mock(side_effect=RuntimeError("坏了"))
        b.fuyu.latest.side_effect = RuntimeError("坏了")
        s = selfstate.build(b, owner=True)
        self.assertIn("能直接做：", s)
        self.assertNotIn("自动驾驶：", s)
        self.assertNotIn("远程电脑", s)
        self.assertIn("今天跟进群反馈 3 条", s)
        # 什么都没有的空桥接也不炸
        bare = object.__new__(type(b))
        self.assertIn("能直接做：", selfstate.build(bare, owner=True))

    def test_public_subset_has_no_private_bits(self):
        b = state_bridge()
        s = selfstate.build(b, owner=False)
        self.assertIn("今天发了 v0.3.16-beta.4", s)
        for bad in ("远程电脑", "遥控指令", "/帮助", "暂停", "MacBookPro", "/state", "token"):
            self.assertNotIn(bad, s)

    def test_injected_on_every_owner_dm_turn(self):
        b = state_bridge()
        for text in ("你今天都干了啥", "那你能读取什么 能操控什么", "嗯"):
            p = dm(text)
            b._assist("wxid_owner", p)
            ctx = p.get("fuxi_context", "")
            self.assertIn("【浮汐实时自身状态", ctx, text)
            self.assertIn("今天发了 v0.3.16-beta.4", ctx, text)
            self.assertIn(assist.OWNER_NO_PROMISE_RULE, ctx, text)
            self.assertEqual(p["text"], text)                  # 原话不被污染

    def test_group_owner_at_gets_state_non_owner_gets_public_only(self):
        b = state_bridge()
        p = grp("@浮汐 你能查 mac 正在跑的 agent 的任务进度吗")
        b._assist("g@chatroom", p)                             # 不是产品助手群也要带
        self.assertIn("mac:在线", p.get("fuxi_context", ""))
        p2 = grp("@浮汐 你今天都干了啥", sender="wxid_u1")
        b._assist("g@chatroom", p2)
        ctx = p2.get("fuxi_context", "")
        self.assertIn("今天发了 v0.3.16-beta.4", ctx)
        self.assertNotIn("远程电脑", ctx)
        self.assertNotIn(assist.OWNER_NO_PROMISE_RULE, ctx)
        p3 = grp("@浮汐 哈哈好的呀", sender="wxid_u1")       # 群友闲聊不带
        b._assist("g@chatroom", p3)
        self.assertNotIn("自身状态", p3.get("fuxi_context", ""))
        p4 = grp("你今天都干了啥", at_me=False)                # 主人在群里没 @ 也不带
        b._assist("g@chatroom", p4)
        self.assertNotIn("自身状态", p4.get("fuxi_context", ""))


class DispatchRoutingTest(unittest.TestCase):
    def test_unsupported_task_previews_mac_dispatch_in_write_mode(self):
        b = state_bridge()
        b.kernel.complete.return_value = '{"mode":"unsupported","want":"适配 Linux 系统并发正式版"}'
        out = b.agent.maybe_handle("wxid_owner", dm("给你今晚下个目标任务 适配 Linux 系统 并发正式版"))
        self.assertNotIn("让 mac 处理", out)
        self.assertNotIn("做不了。", out)
        self.assertIn("派给 MAC 上的 Claude", out)
        self.assertIn("写模式", out)
        self.assertIn("回「好 / 确认 / y」就开始", out)
        self.assertIsNone(b.remote.active)                     # 预览不派
        b.kernel.complete.reset_mock()
        b.agent.maybe_handle("wxid_owner", dm("好"))
        b.kernel.complete.assert_not_called()
        self.assertFalse(b.remote.active["readonly"])
        cmd = b.remote.commands["mac"][-1]
        self.assertIn("适配 Linux 系统 并发正式版", cmd["prompt"])
        self.assertEqual(cmd["repo"], "TixXin/Fuyu")

    def test_research_request_previews_readonly_dispatch(self):
        b = state_bridge()
        b.kernel.complete.return_value = '{"mode":"unsupported","want":"全网调研竞品并整理分析报告和方案"}'
        out = b.agent.maybe_handle("wxid_owner", dm("你全网调研一下同类悬浮岛软件 整理个分析报告和方案出来 私发给我"))
        self.assertIn("只读", out)
        self.assertIn("私发给你", out)
        b.agent.maybe_handle("wxid_owner", dm("y"))
        self.assertTrue(b.remote.active["readonly"])
        self.assertIn("只读任务", b.remote.commands["mac"][-1]["prompt"])

    def test_owner_at_in_group_skips_keyword_prefilter(self):
        b = state_bridge()
        b.kernel.complete.return_value = '{"mode":"chat"}'
        self.assertIsNone(b.agent.maybe_handle("g@chatroom", grp("@浮汐 那你能读取什么 能操控什么")))
        self.assertEqual(b.kernel.complete.call_count, 1)
        self.assertIsNone(b.agent.maybe_handle("g@chatroom", grp("@浮汐 早呀，昨晚睡得好吗")))
        self.assertEqual(b.kernel.complete.call_count, 2)

    def test_agent_progress_question_answers_with_status(self):
        b = state_bridge()
        b.kernel.complete.return_value = '{"mode":"act","calls":[{"tool":"autopilot_status","args":{}}]}'
        out = b.agent.maybe_handle("g@chatroom", grp("@浮汐 你能查 mac 正在跑的 agent 的任务进度吗"))
        self.assertIn("自动驾驶：", out)
        self.assertIn("远程 agent：节点 mac:在线", out)
        self.assertIn("autopilot_status", oa.ROUTER_SYSTEM)
        self.assertIn("autopilot_beta", oa.TOOLS)

    def test_ship_beta_uses_autopilot_manual_train(self):
        b = state_bridge()
        for text in ("发 beta", "发beta", "发测试版", "发个 beta 吧"):
            self.assertTrue(oa.BETA_RE.match(text), text)
        self.assertFalse(oa.BETA_RE.match("beta 版怎么切"))
        out = b.agent.maybe_handle("wxid_owner", dm("发 beta"))
        b.kernel.complete.assert_not_called()
        self.assertIn("【确认】立即排一班 beta", out)
        self.assertFalse(b.autopilot.meta.get("manual_beta_due"))
        res = b.agent.maybe_handle("wxid_owner", dm("好"))
        self.assertIn("已排入立即发 beta 车次", res)
        self.assertTrue(b.autopilot.meta["manual_beta_due"])
        self.assertTrue(b.autopilot.queue()["beta_force"])

    def test_ship_beta_without_autopilot_falls_back_to_mac(self):
        b = state_bridge(with_autopilot=False)
        out = b.agent.maybe_handle("wxid_owner", dm("发 beta"))
        self.assertIn("写模式", out)
        b.agent.maybe_handle("wxid_owner", dm("好"))
        self.assertIn("fuxi-autopilot.py beta --now", b.remote.commands["mac"][-1]["prompt"])

    def test_unsupported_without_remote_says_so_without_magic_phrase(self):
        b = state_bridge()
        b.remote = None
        b.kernel.complete.return_value = '{"mode":"unsupported","want":"改用户群的群名"}'
        out = b.agent.maybe_handle("wxid_owner", dm("把用户群的群名改成 浮屿交流群"))
        self.assertTrue(out.startswith("这个我现在做不了：改用户群的群名。"))
        self.assertNotIn("让 mac 处理", out)


class PromiseGuardTest(unittest.TestCase):
    REAL = ["行，那就开跑…跑完私发给你", "整理好发你", "稍后给你", "查完告诉你", "我先去查一下，有结果了告诉你"]
    FINE = ["今天自动驾驶合了 3 个 PR，还发了 v0.3.16-beta.4", "写好了，发你看看：今晚八点更新", "好的，给你写了一段：……"]

    def test_detects_real_promises_only(self):
        for t in self.REAL:
            self.assertTrue(promise.has_promise(t), t)
            self.assertEqual(promise.strip_promise(t), "", t)
        for t in self.FINE:
            self.assertFalse(promise.has_promise(t), t)
        self.assertEqual(promise.rewrite(["这个题目挺大的。", "我先去查一下，整理好发你～"]),
                         ["这个题目挺大的。", promise.OFFER])

    def test_rewrites_and_really_offers_dispatch(self):
        b = state_bridge()
        since = time.time()
        ask = "你全网调研一下同类悬浮岛软件 整理个分析报告和方案出来 私发给我"
        resp = {"action": "reply", "reply": "行，那就开跑…跑完私发给你", "bubbles": ["行，那就开跑…跑完私发给你"]}
        out = b._guard_promise("wxid_owner", dm(ask), resp, since)
        self.assertEqual(out["bubbles"], [promise.OFFER])
        self.assertEqual(out["reply"], promise.OFFER)
        self.assertIn("wxid_owner", b.agent.pending)          # 回「好」真的接得住
        b.agent.maybe_handle("wxid_owner", dm("好"))
        self.assertTrue(b.remote.active["readonly"])
        self.assertIn("全网调研", b.remote.commands["mac"][-1]["prompt"])

    def test_leaves_reply_alone_when_job_created_or_not_owner(self):
        b = state_bridge()
        resp = {"action": "reply", "reply": "跑完私发给你", "bubbles": ["跑完私发给你"]}
        since = time.time() - 1
        # 本轮真的派了远程会话
        b.remote.start_session(target="mac", repo="TixXin/Fuyu", prompt="x", readonly=True)
        self.assertIs(b._guard_promise("wxid_owner", dm("调研下"), resp, since), resp)
        # 后台任务钩子：jobs.created_since / payload 标记
        b2 = state_bridge()
        b2.jobs = mock.Mock(created_since=mock.Mock(return_value=True))
        self.assertIs(b2._guard_promise("wxid_owner", dm("调研下"), resp, time.time()), resp)
        self.assertTrue(promise.job_created_this_turn(state_bridge(), "wxid_owner", time.time(), {"fuxi_job": "J1"}))
        self.assertFalse(promise.job_created_this_turn(state_bridge(), "wxid_owner", time.time(), {}))
        b = state_bridge()
        since = time.time() - 1
        b.tasks = mock.Mock()
        b.tasks.created_this_turn.return_value = [{"id": 3, "created_at": since + 0.5}]
        self.assertTrue(promise.job_created_this_turn(b, "wxid_owner", since, {}))
        b.tasks.created_this_turn.return_value = [{"id": 2, "created_at": since - 60}]
        self.assertFalse(promise.job_created_this_turn(b, "wxid_owner", since, {}))
        # 群友、主人在群里没 @、开关关掉：都不动
        b3 = state_bridge()
        self.assertIs(b3._guard_promise("g@chatroom", grp("调研下", sender="wxid_u1"), resp, time.time()), resp)
        self.assertIs(b3._guard_promise("g@chatroom", grp("调研下", at_me=False), resp, time.time()), resp)
        b3.cfg.set("promise_guard", False)
        self.assertIs(b3._guard_promise("wxid_owner", dm("调研下"), resp, time.time()), resp)
        self.assertEqual(b3.agent.pending, {})

    def test_reply_offering_mac_registers_pending(self):
        b = state_bridge()
        resp = {"action": "reply", "reply": "这个要电脑去跑，要不要派给 Mac 上的 Claude？", "bubbles": None}
        out = b._guard_promise("wxid_owner", dm("帮我把 Linux 适配做了"), resp, time.time())
        self.assertIs(out, resp)                               # 没承诺：原样发
        self.assertIn("wxid_owner", b.agent.pending)
        # 只是陈述「让 Mac 修过」不算提议，不存派单（免得主人下一句「好」派出莫名其妙的任务）
        b2 = state_bridge()
        said = {"action": "reply", "reply": "上次让 Mac 修的那个已经合了", "bubbles": None}
        b2._guard_promise("wxid_owner", dm("那个修好没"), said, time.time())
        self.assertEqual(b2.agent.pending, {})


if __name__ == "__main__":
    unittest.main()
