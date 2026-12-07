"""微信 ↔ 电脑端远程 Agent 实时多轮遥控测试：会话启动、长轮询、多轮续接、排队、打断、关窗退出、图片透传与 OwnerAgent 集成。"""

import base64
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from fuxi_bridge import control, events, feedback as fb, issues as isu, knowledge as kn, owner_agent as oa, remote_agent as ra, settings
from fuxi_bridge.app import Bridge
from fuxi_bridge.messages import Message
from fuxi_bridge.sending import SendJob


def make_bridge():
    d = tempfile.mkdtemp()
    b = object.__new__(Bridge)
    b.self_wxid = "wxid_bot"
    b.kernel_ready = False
    b.paused = False
    b.masters = ["wxid_owner"]
    b.cfg = settings.Settings(os.path.join(d, "settings.json"), {})
    b.cfg.set("owners", "wxid_owner")
    b.cfg.set("knowledge_repo", "TixXin/Fuyu")
    b.events = events.Events()
    b.names_cache = {"g@chatroom": "浮屿用户交流群", "wxid_owner": "煜哥", "wxid_u1": "群友A"}
    b.kernel = mock.Mock()
    b.knowledge = kn.Knowledge(os.path.join(d, "kn"))
    b.fuyu = mock.Mock()
    b.feedback = fb.Feedback(os.path.join(d, "fb"), complete=None, fuyu=b.fuyu)
    b.fixflow = isu.FixFlow(b.feedback, isu.Issues(lambda: "TixXin/Fuyu", token="tok"))
    b.reader = mock.Mock()
    b.reader.history.return_value = []
    b.images = mock.Mock()
    b.owner_chat = lambda: "wxid_owner"
    b._control_hashes = []
    b._sent = []

    def fake_send(job: SendJob):
        job.ok = True
        b.note_out(job)
        b._sent.append((job.chat, job.text))
        return job

    b.send = fake_send
    b.remote = ra.RemoteAgent(b, os.path.join(d, "remote"))
    b.control = control.Control(b)
    b.agent = oa.OwnerAgent(b, d)
    return b


def wait_sent(b, count: int, timeout: float = 2.0):
    deadline = time.monotonic() + timeout
    while len(b._sent) < count and time.monotonic() < deadline:
        time.sleep(0.02)
    return list(b._sent)


class RemoteAgentTest(unittest.TestCase):
    def test_start_long_poll_reply_followup_queue_interrupt_and_close(self):
        b = make_bridge()
        r = b.remote
        r.heartbeat("mac", "MacBookPro")
        self.assertTrue(r.is_node_online("mac"))

        # 后台线程模拟 Mac 长轮询等待任务
        polled = []

        def poller():
            polled.extend(r.poll("mac", wait=3.0, host="MacBookPro"))

        t = threading.Thread(target=poller, daemon=True)
        t.start()
        time.sleep(0.05)

        sess, dm = r.start_session("mac", "TixXin/fuyu-plugins", "看下最新 PR 并给出意见", readonly=True)
        self.assertEqual(sess["id"], "R1")
        self.assertIn("只读审查模式", dm)
        self.assertNotIn("离线", dm)
        t.join(timeout=2.0)
        self.assertEqual(len(polled), 1)
        self.assertEqual(polled[0]["op"], "run")
        self.assertEqual(polled[0]["repo"], "TixXin/fuyu-plugins")
        self.assertTrue(polled[0]["readonly"])

        # 运行中主人又发了一条追问 → 自动排队
        q_msg = r.handle_private_message("顺便看下 manifest 权限声明合理不")
        self.assertIn("已排进 #R1 队列", q_msg)

        # 第一轮回复到达 → 私发主人，并自动把排队中的下一条下发给 Mac
        res = r.deliver_reply(
            sid="R1", seq=polled[0]["seq"], ok=True,
            text="审完了：这个 FreeControl 插件整体很干净，只有 icon 路径需要改下。",
            claude_session_id="csid-abc-123", duration_s=12.4, cost_usd=0.025,
        )
        self.assertTrue(res["queued_next"])
        sent = wait_sent(b, 1)
        self.assertEqual(sent[0][0], "wxid_owner")
        self.assertIn("FreeControl", sent[0][1])
        self.assertIn("MAC #R1 · 12s · $0.025", sent[0][1])

        # Mac 立刻领到排队的第 2 轮，且自动带上了 claude_session_id
        cmds2 = r.poll("mac", wait=0.1, host="MacBookPro")
        self.assertEqual(len(cmds2), 1)
        self.assertEqual(cmds2[0]["claude_session_id"], "csid-abc-123")
        self.assertIn("manifest", cmds2[0]["prompt"])

        # 打断当前轮
        stop_msg = r.handle_private_message("停一下")
        self.assertIn("已向 MAC（#R1）发送打断信号", stop_msg)
        cmds_stop = r.poll("mac", wait=0.1)
        self.assertEqual(cmds_stop[0]["op"], "cancel")

        # 退出并关窗
        exit_msg = r.handle_private_message("退出 agent")
        self.assertIn("已退出 MAC 远程会话 #R1", exit_msg)
        self.assertFalse(r.has_active())
        cmds_close = r.poll("mac", wait=0.1)
        self.assertEqual(cmds_close[0]["op"], "close")

    def test_idle_timeout_auto_closes_and_offline_warning(self):
        b = make_bridge()
        r = b.remote
        # 未连线时应给出离线提示
        _, dm = r.start_session("mac", "TixXin/Fuyu", "查下编译报错", readonly=False)
        self.assertIn("尚未连线", dm)
        r.deliver_reply("R1", 1, True, "查到了", claude_session_id="c1")
        wait_sent(b, 1)

        # 模拟 2 小时无互动 → tick 自动关闭并推送 close 指令
        r.active["last_at"] = time.time() - ra.IDLE_TIMEOUT - 10
        r.tick()
        self.assertFalse(r.has_active())
        sent = wait_sent(b, 2)
        self.assertIn("2 小时无互动", sent[1][1])
        cmds = r.poll("mac", wait=0.1)
        self.assertTrue(any(c["op"] == "close" for c in cmds))

    def test_session_survives_bridge_redeploy_so_reply_and_idle_close_still_work(self):
        # 12-06 23:49、12-07 01:42 两次部署后桥接忘了 #R5、#R6：结果被丢、2 小时空闲不关，Ghostty 窗一直留着
        b = make_bridge()
        root = b.remote.root
        b.remote.start_session("mac", "TixXin/Fuyu", "看下 PR", readonly=True)
        b.remote.poll("mac", wait=0.1)

        r = ra.RemoteAgent(b, root)
        b.remote = r
        self.assertTrue(r.has_active())
        res = r.deliver_reply("R1", 1, True, "看完了，可以合", claude_session_id="c1")
        self.assertNotIn("ignored", res)
        self.assertIn("看完了", wait_sent(b, 1)[0][1])

        r.active["last_at"] = time.time() - ra.IDLE_TIMEOUT - 10
        r.tick()
        self.assertFalse(r.has_active())
        self.assertIn({"op": "close", "sid": "R1"}, r.poll("mac", wait=0.1))
        self.assertFalse(ra.RemoteAgent(b, root).has_active())

    def test_new_session_after_redeploy_closes_the_old_window(self):
        b = make_bridge()
        root = b.remote.root
        b.remote.start_session("mac", "TixXin/Fuyu", "改设置页", readonly=False)
        b.remote.poll("mac", wait=0.1)

        r = ra.RemoteAgent(b, root)
        sess, _ = r.start_session("mac", "TixXin/Fuyu", "审 PR", readonly=True)
        self.assertEqual(sess["id"], "R2")
        cmds = r.poll("mac", wait=0.1)
        self.assertEqual(cmds[0], {"op": "close", "sid": "R1"})
        self.assertEqual((cmds[1]["op"], cmds[1]["sid"], cmds[1]["seq"]), ("run", "R2", 2))

    def test_turn_lost_on_the_computer_closes_the_session_after_six_hours(self):
        b = make_bridge()
        r = b.remote
        r.start_session("mac", "TixXin/Fuyu", "跑一下", readonly=True)
        r.poll("mac", wait=0.1)
        r.active["running_since"] = time.time() - ra.STUCK_TURN_SEC - 10
        r.active["warned_long"] = True
        r.tick()
        self.assertFalse(r.has_active())
        self.assertIn({"op": "close", "sid": "R1"}, r.poll("mac", wait=0.1))
        self.assertIn("还没回音", wait_sent(b, 1)[0][1])

    def test_chunk_splitting_preserves_readability(self):
        long_text = "\n\n".join([f"第{i}段：" + "测试内容" * 120 for i in range(6)])
        chunks = ra.split_chunks(long_text, limit=600)
        self.assertLessEqual(len(chunks), 4)
        self.assertIn("输出过长已截断", chunks[-1])

    def test_owner_agent_group_trigger_private_passthrough_and_image_forwarding(self):
        b = make_bridge()
        b.remote.heartbeat("mac", "MacBookPro")
        b.kernel.complete.return_value = (
            '{"mode":"act","calls":[{"tool":"remote_start","args":'
            '{"target":"mac","repo":"TixXin/fuyu-plugins","prompt":"把最新的 PR 看下给出意见","readonly":true}}]}'
        )
        # 群里 @浮汐 触发：群里只给简短确认，私聊发启动回执
        grp_reply = b.agent.maybe_handle("g@chatroom", {
            "chat_type": "group", "sender_id": "wxid_owner", "user_id": "wxid_owner",
            "text": "@浮汐 把最新的插件 PR 看下，把看法私发我", "at_me": True, "reply_to_bot": False,
            "self_names": ["浮汐"],
        })
        self.assertIn("已交给 MAC 处理（会话 #R1", grp_reply)
        sent = wait_sent(b, 1)
        self.assertEqual(sent[0][0], "wxid_owner")
        self.assertIn("已启动 MAC 远程会话 #R1", sent[0][1])

        # 先消费掉第 1 轮并回传，让会话进入等待回复态
        c1 = b.remote.poll("mac", wait=0.1)
        b.remote.deliver_reply("R1", c1[0]["seq"], True, "看法如下", claude_session_id="c99")
        wait_sent(b, 2)

        # 活跃期间，主人在私聊里发消息 + 附图：直接透传给 Mac，不再调用路由器模型
        b.kernel.complete.reset_mock()
        b.images.load.return_value = (b"\xff\xd8\xff\xe0IMGDATA", "full")
        img_msg = Message(chat="wxid_owner", local_id=10, sort_seq=10, type="image", sender="wxid_owner",
                          is_self=False, create_time=int(time.time()), text="[图片]", source="", shard="m0", media="m123")
        dm_reply = b.agent.maybe_handle("wxid_owner", {
            "chat_type": "private", "sender_id": "wxid_owner", "user_id": "wxid_owner",
            "text": "按我截的这个图帮我改一下", "at_me": False, "reply_to_bot": False,
            "self_names": ["浮汐"],
        }, batch=[img_msg])
        b.kernel.complete.assert_not_called()
        self.assertIn("已发给 MAC（#R1）继续执行（附 1 张图）", dm_reply)
        c2 = b.remote.poll("mac", wait=0.1)
        self.assertEqual(len(c2[0]["images"]), 1)
        self.assertEqual(c2[0]["claude_session_id"], "c99")

        # 非主人绝无法操控远程会话
        self.assertIsNone(b.agent.maybe_handle("wxid_u1", {
            "chat_type": "private", "sender_id": "wxid_u1", "user_id": "wxid_u1",
            "text": "退出 agent", "at_me": False, "reply_to_bot": False, "self_names": ["浮汐"],
        }))
        self.assertTrue(b.remote.has_active())

        # 主人私聊发「关闭终端」→ 结束会话，恢复正常聊天
        out_exit = b.agent.maybe_handle("wxid_owner", {
            "chat_type": "private", "sender_id": "wxid_owner", "user_id": "wxid_owner",
            "text": "关闭终端", "at_me": False, "reply_to_bot": False, "self_names": ["浮汐"],
        })
        self.assertIn("已退出 MAC 远程会话 #R1", out_exit)
        self.assertFalse(b.remote.has_active())

    def test_readonly_session_turns_read_write_when_owner_says_go(self):
        # 12-06 #R2：审完 PR 主人说「按你推荐来」，回评论、批 CI、开自动合并全被只读拦下
        b = make_bridge()
        r = b.remote
        r.heartbeat("mac", "MacBookPro")
        r.start_session("mac", "TixXin/Fuyu", "审下 PR #1526 给结论", readonly=True)
        c = r.poll("mac", wait=0.1)
        r.deliver_reply("R1", c[0]["seq"], True, "建议合并", claude_session_id="c1")
        r.handle_private_message("为什么建议合并？")
        c = r.poll("mac", wait=0.1)
        self.assertTrue(c[0]["readonly"], "问问题不算要动手")
        r.deliver_reply("R1", c[0]["seq"], True, "因为改动小", claude_session_id="c1")
        r.handle_private_message("按你推荐来")
        c = r.poll("mac", wait=0.1)
        self.assertFalse(c[0]["readonly"])
        self.assertTrue(c[0]["prompt"].startswith("【维护者已授权"))
        self.assertTrue(c[0]["prompt"].endswith("按你推荐来"))

    def test_dev_task_never_opens_read_only(self):
        # 12-07 #R3：「调研分析然后开发首页小组件」路由给了只读，白跑一轮
        b = make_bridge()
        b.remote.heartbeat("mac", "MacBookPro")
        b.kernel.complete.return_value = (
            '{"mode":"act","calls":[{"tool":"remote_start","args":'
            '{"target":"mac","repo":"TixXin/Fuyu","prompt":"调研分析然后开发插件系统的首页小组件功能","readonly":true}}]}')
        b.agent.maybe_handle("wxid_owner", {
            "chat_type": "private", "sender_id": "wxid_owner", "user_id": "wxid_owner",
            "text": "让 mac 调研分析然后开发插件系统的首页小组件功能", "at_me": False, "reply_to_bot": False,
            "self_names": ["浮汐"]})
        self.assertFalse(b.remote.poll("mac", wait=0.1)[0]["readonly"])
        b.remote.close_active()
        b.remote.poll("mac", wait=0.1)
        b.kernel.complete.return_value = (
            '{"mode":"act","calls":[{"tool":"remote_start","args":'
            '{"target":"mac","repo":"TixXin/Fuyu","prompt":"看下 PR 有没有问题，不要改代码","readonly":true}}]}')
        b.agent.maybe_handle("wxid_owner", {
            "chat_type": "private", "sender_id": "wxid_owner", "user_id": "wxid_owner",
            "text": "让 mac 看下 #1526 这个 PR", "at_me": False, "reply_to_bot": False, "self_names": ["浮汐"]})
        self.assertTrue(b.remote.poll("mac", wait=0.1)[0]["readonly"], "审 PR 照旧只读")

    def test_owner_agent_result_in_user_group_goes_to_dm(self):
        # 12-07 主人在群里「总结下刚才的私发给我」：反馈列表连同 /fix 用法整段发在了群里
        b = make_bridge()
        b.owner_agent = b.agent
        b._is_user_group = lambda c: True
        b.agent.pending["g@chatroom"] = {"at": time.time(), "desc": "派给 Mac", "fn": lambda: "派了"}
        out = b._owner_agent_to_dm("g@chatroom", {"sender_id": "wxid_owner"}, "最近 1 天的反馈：FB-66 …（/fix 编号 修复）")
        self.assertEqual(out, "好，私聊你了，要确认的在私聊回我")
        self.assertEqual(b._sent[-1][0], "wxid_owner")
        self.assertTrue(b._sent[-1][1].startswith("（你在「浮屿用户交流群」@ 我的，结果私聊给你）"))
        self.assertIn("FB-66", b._sent[-1][1])
        self.assertIn("wxid_owner", b.agent.pending)
        self.assertNotIn("g@chatroom", b.agent.pending)
        self.assertEqual(b._owner_agent_to_dm("g@chatroom", {"sender_id": "wxid_owner"}, "排上了"), "好，私聊你了")

    def test_owner_continuous_group_command_without_at_and_deliver_to_group(self):
        b = make_bridge()
        b.remote.heartbeat("mac", "MacBookPro")
        # 刚在群里对话过（3 分钟内）→ 下一句不带 @ 也能触发 OwnerAgent
        b.agent.note_owner_reply("g@chatroom")
        b.kernel.complete.return_value = (
            '{"mode":"act","calls":[{"tool":"remote_start","args":'
            '{"target":"mac","repo":"TixXin/Fuyu","prompt":"查源码解释钥匙串弹窗","readonly":true,"deliver_to":"group"}}]}'
        )
        grp_reply = b.agent.maybe_handle("g@chatroom", {
            "chat_type": "group", "sender_id": "wxid_owner", "user_id": "wxid_owner",
            "text": "在mac 启动 claude 查下这个是什么原因 然后结果发群里", "at_me": False, "reply_to_bot": False,
            "self_names": ["浮汐"],
        })
        self.assertIn("查完结果会直接发到本群", grp_reply)
        c1 = b.remote.poll("mac", wait=0.1)
        b.remote.deliver_reply("R1", c1[0]["seq"], True, "源码核实结论：这是浮屿读取 Claude Code 凭据用于展示用量，点拒绝不影响主功能。")
        sent = wait_sent(b, 3)  # 启动私聊 + 群发结论 + 私聊回执
        group_msgs = [t for chat, t in sent if chat == "g@chatroom"]
        self.assertEqual(len(group_msgs), 1)
        self.assertIn("源码核实结论", group_msgs[0])
        self.assertNotIn("退出 agent", group_msgs[0])  # 群发不带主人控制尾注


def owner_dm(b, text, **extra):
    """主人私聊浮汐一句（extra 可带 reply_to_bot / reply_to_text 模拟引用）。"""
    payload = {"chat_type": "private", "sender_id": "wxid_owner", "user_id": "wxid_owner", "text": text,
               "at_me": False, "reply_to_bot": False, "self_names": ["浮汐", "浮汐 - Fuxi"]}
    payload.update(extra)
    return b.agent.maybe_handle("wxid_owner", payload)


def owner_at(b, text):
    """主人在群里 @浮汐 - Fuxi 说一句（群名片带「- Fuxi」，12-07 #R5 就是这样开到了 Fuxi 仓库）。"""
    return b.agent.maybe_handle("g@chatroom", {
        "chat_type": "group", "sender_id": "wxid_owner", "user_id": "wxid_owner", "text": text,
        "at_me": True, "reply_to_bot": False, "self_names": ["浮汐", "浮汐 - Fuxi"]})


def route(b, obj):
    import json
    b.kernel.complete.return_value = json.dumps(obj, ensure_ascii=False)


R3_WORDS = "@浮汐 - Fuxi 让 mac 调研分析然后开发插件系统的首页小组件功能（预留以后的桌面小组件入口） 当前提示词你优化下再发给 agent"
R4_WORDS = "@浮汐 - Fuxi 把刚才满天星河提的建议 在 mac 用 claude fable5.2 xhigh 跑起来 先调研 然后交给主管 agent 审批"
R5_WORDS = ("@浮汐 - Fuxi 我觉得现在的设置菜单 选项太多 设置项也多 要改设置得到处找 还乱 在 amc 启动 claude 调研分析 "
            "出重新设计方案 让 Gemini 出预览页 多弄几种方案 让我选择 另外把我托管机房服务器上搭建的 frp 在 mac 上部署 "
            "预览页出来把 访问 url 私发给我 有问题去找主管 agent 审批")


class RemoteWriteModeTest(unittest.TestCase):
    """12-07：#R3 要开发、#R5 要部署 frp 都开成了只读；#R6 审完 PR 主人回「先合 再改」没升级成读写。"""

    def test_r3_dev_task_opens_read_write(self):
        b = make_bridge()
        b.remote.heartbeat("mac", "MacBookPro")
        route(b, {"mode": "act", "calls": [{"tool": "remote_start", "args": {
            "target": "mac", "repo": "TixXin/Fuyu", "prompt": "调研并开发插件系统的首页小组件", "readonly": True}}]})
        owner_at(b, R3_WORDS)
        cmd = b.remote.poll("mac", wait=0.1)[0]
        self.assertFalse(cmd["readonly"])
        self.assertEqual(cmd["repo"], "TixXin/Fuyu")

    def test_r5_settings_redesign_with_frp_deploy_goes_to_fuyu_read_write(self):
        b = make_bridge()
        b.remote.heartbeat("mac", "MacBookPro")
        # 路由没认出工具（当天就是 unsupported），走「派给 Mac」的预览
        route(b, {"mode": "unsupported", "want": "在 Mac 上启动 Claude 调研并重新设计浮屿设置菜单（让 Gemini 出预览页），"
                                                  "同时把托管机房服务器上搭建的 frp 部署到 Mac"})
        prev = owner_at(b, R5_WORDS)
        self.assertIn("- 仓库：TixXin/Fuyu", prev)
        self.assertIn("写模式", prev)
        self.assertNotIn("Fuxi", prev.split("- 仓库：")[1].splitlines()[0])
        out = b.agent.maybe_handle("g@chatroom", {
            "chat_type": "group", "sender_id": "wxid_owner", "user_id": "wxid_owner", "text": "确认",
            "at_me": False, "reply_to_bot": False, "self_names": ["浮汐", "浮汐 - Fuxi"]})
        self.assertIn("已交给 MAC 处理", out)
        cmd = b.remote.poll("mac", wait=0.1)[0]
        self.assertEqual(cmd["repo"], "TixXin/Fuyu")
        self.assertFalse(cmd["readonly"])
        self.assertIn("这是写任务", cmd["prompt"])
        self.assertNotIn("- Fuxi", cmd["prompt"])

    def test_read_only_session_upgrades_on_go_words_but_not_questions(self):
        cases = [("先合 再改", True),                      # 12-07 #R6
                 ("把 frp 在 mac 上部署一下", True),          # 12-07 #R5
                 ("接着改", True), ("合吧", True), ("上线吧", True),
                 ("frp 部署好了吗？", False), ("为什么建议先合", False), ("再看下第二条风险", False)]
        for words, upgrade in cases:
            with self.subTest(words=words):
                b = make_bridge()
                r = b.remote
                r.start_session("mac", "TixXin/Fuyu", "审下 PR #1580 给结论", readonly=True)
                c = r.poll("mac", wait=0.1)
                r.deliver_reply("R1", c[0]["seq"], True, "建议先合再改", claude_session_id="c1")
                r.handle_private_message(words)
                c = r.poll("mac", wait=0.1)
                self.assertEqual(not c[0]["readonly"], upgrade)
                self.assertEqual(c[0]["prompt"].startswith("【维护者已授权"), upgrade)


class RemoteModelTest(unittest.TestCase):
    """12-07 #R4 主人说「在 mac 用 claude fable5.2 xhigh 跑起来」，Mac 端没传模型，跑的是默认模型。"""

    def test_parse_model_and_effort(self):
        self.assertEqual(ra.parse_model(R4_WORDS), "claude-fable-5-2")
        self.assertEqual(ra.parse_effort(R4_WORDS), "xhigh")
        self.assertEqual(ra.parse_model("让 mac 用 opus 跑"), "claude-opus-5-5")
        self.assertEqual(ra.parse_model("换成 sonnet"), "claude-sonnet-5-5")
        self.assertEqual(ra.parse_model("claude opus 4.8 high"), "claude-opus-4-8")
        self.assertEqual(ra.parse_effort("claude opus 4.8 high"), "high")
        self.assertEqual(ra.parse_model("看下 opus 相关的 PR"), "", "没说用它跑，不算点名")
        self.assertEqual(ra.parse_effort("让 mac 看下 max 值为什么不对"), "")
        self.assertEqual(ra.parse_model("claude-fable-5-2", cue=False), "claude-fable-5-2")
        self.assertEqual(ra.parse_model("Fable 5.2", cue=False), "claude-fable-5-2")
        self.assertEqual(ra.parse_model("gpt-9", cue=False), "")
        self.assertEqual(ra.parse_effort("X-High", cue=False), "xhigh")
        self.assertEqual(ra.parse_effort("ultra", cue=False), "")

    def test_r4_model_and_effort_reach_every_run_command(self):
        b = make_bridge()
        b.remote.heartbeat("mac", "MacBookPro")
        # 路由没填 model / effort：从主人原话里认
        route(b, {"mode": "act", "calls": [{"tool": "remote_start", "args": {
            "target": "mac", "repo": "TixXin/Fuyu", "prompt": "调研满天星河的两条插件 SDK 建议", "readonly": True}}]})
        owner_at(b, R4_WORDS)
        sent = wait_sent(b, 1)
        self.assertIn("claude-fable-5-2 · xhigh", sent[0][1])
        c = b.remote.poll("mac", wait=0.1)[0]
        self.assertEqual((c["model"], c["effort"]), ("claude-fable-5-2", "xhigh"))
        b.remote.deliver_reply("R1", c["seq"], True, "调研完了", claude_session_id="c1")
        b.remote.handle_private_message("接着看第二条")
        c2 = b.remote.poll("mac", wait=0.1)[0]
        self.assertEqual((c2["model"], c2["effort"]), ("claude-fable-5-2", "xhigh"))
        self.assertIn("claude-fable-5-2 · xhigh", b.remote.brief())

    def test_router_model_wins_and_no_model_means_default(self):
        b = make_bridge()
        route(b, {"mode": "act", "calls": [{"tool": "remote_start", "args": {
            "target": "mac", "repo": "TixXin/Fuyu", "prompt": "审 PR", "readonly": True, "model": "opus", "effort": "high"}}]})
        dm = owner_dm(b, "让 mac 审下 #1580")
        self.assertIn("claude-opus-5-5 · high", dm)
        c = b.remote.poll("mac", wait=0.1)[0]
        self.assertEqual((c["model"], c["effort"]), ("claude-opus-5-5", "high"))
        _, dm2 = b.remote.start_session("mac", "TixXin/Fuyu", "看下日志")
        self.assertIn("默认模型", dm2)
        c = [x for x in b.remote.poll("mac", wait=0.1) if x["op"] == "run"][0]
        self.assertEqual((c["model"], c["effort"]), ("", ""))


class RemotePassthroughTest(unittest.TestCase):
    """12-07 #R5 开着时：15:02 主人回「做」是在回 15:01:58 浮汐私发的统管审批意见，15:04「结果转成图片分享卡片 发群里」
    说的是 Pulse 调研，两句都被转进了 #R5。现在只有点名会话、引用会话的回复、或在接会话刚发的话才直通。"""

    def setUp(self):
        self.b = b = make_bridge()
        b.remote._next_id = 5
        b.remote.heartbeat("mac", "MacBookPro")
        route(b, {"mode": "act", "calls": [{"tool": "remote_start", "args": {
            "target": "mac", "repo": "TixXin/Fuyu", "prompt": "重新设计浮屿设置菜单", "readonly": False}}]})
        dm = owner_dm(b, "让 mac 重新设计浮屿设置菜单")
        self.assertIn("#R5", dm)
        # 主人助手的回复由 app 按 reply_origin 标上会话：启动回执算会话的话
        b.send(SendJob(chat="wxid_owner", text=dm, source="owner-agent", origin=b.agent.reply_origin("wxid_owner")))
        self.assertEqual(b.last_out("wxid_owner")[1], "remote:R5")
        self.seq = b.remote.poll("mac", wait=0.1)[0]["seq"]
        b.remote.deliver_reply("R5", self.seq, True, "预览页做好了：Gemini 出了四套方案，我逐页打开测过，都能交互。",
                               claude_session_id="c5")
        wait_sent(b, 2)
        b.kernel.complete.reset_mock()
        route(b, {"mode": "chat"})

    def other_message(self, text, source="api"):
        """浮汐发给主人的非会话消息（API /send、调研回执、自动驾驶卡片……）。"""
        self.b.send(SendJob(chat="wxid_owner", text=text, source=source))

    def forwarded(self):
        return [c for c in self.b.remote.poll("mac", wait=0.05) if c["op"] == "run"]

    def test_reply_to_session_goes_straight_through(self):
        out = owner_dm(self.b, "按你推荐来")
        self.assertIn("已发给 MAC（#R5）", out)
        self.b.kernel.complete.assert_not_called()
        self.assertEqual(self.forwarded()[0]["prompt"], "按你推荐来")
        self.assertEqual(self.b.agent.reply_origin("wxid_owner"), "remote:R5")

    def test_todays_two_messages_are_not_swallowed(self):
        self.other_message("（接 #R4 的调研）统管的审批意见回来了：FB-72 同意按方案 A 做，只做平台这一步。")
        self.assertIsNone(owner_dm(self.b, "做"))
        self.other_message("已建调研任务 #1「开源文件管理软件 Pulse 的底层实现原理」", source="control")
        self.assertIsNone(owner_dm(self.b, "结果转成图片分享卡片 发群里"))
        self.assertEqual(self.forwarded(), [])
        self.assertEqual(self.b.kernel.complete.call_count, 2)
        ctx = self.b.kernel.complete.call_args.args[1]
        self.assertIn("进行中的远程会话：#R5", ctx)
        self.assertIn("任务：重新设计浮屿设置菜单", ctx)

    def test_named_quoted_and_control_words_still_reach_session(self):
        self.other_message("🤖 自动驾驶攒了 3 件要你拍板")
        out = owner_dm(self.b, "预览页用浏览器打开\n#r5 按你推荐来")       # 12-07 15:17 原话
        self.assertIn("已发给 MAC（#R5）", out)
        c = self.forwarded()[0]
        self.assertIn("#r5 按你推荐来", c["prompt"])
        self.b.remote.deliver_reply("R5", c["seq"], True, "定稿预览页和分步计划已提交。", claude_session_id="c5")
        wait_sent(self.b, 4)
        self.other_message("🤖 FB-75 分诊：要群友补信息")
        # 引用会话的回复（微信只给前 200 字）
        out = owner_dm(self.b, "第二套展开说说\n（引用 你 的消息：预览页做好了：Gemini 出了四套方案…）",
                       reply_to_bot=True, reply_to_text="预览页做好了：Gemini 出了四套方案…")
        self.assertIn("已发给 MAC（#R5）", out)
        self.assertEqual(len(self.forwarded()), 1)
        self.other_message("🤖 FB-76 分诊：先问你")
        self.assertIn("打断", owner_dm(self.b, "停一下"))
        self.b.kernel.complete.assert_not_called()

    def test_quoting_another_message_beats_session_spoke_last(self):
        # 会话刚回过话，但主人明明白白引用的是别的消息：交给路由
        self.assertIsNone(owner_dm(self.b, "做\n（引用 你 的消息：统管的审批意见回来了：FB-72 同意按方案 A 做）",
                                   reply_to_bot=True, reply_to_text="统管的审批意见回来了：FB-72 同意按方案 A 做"))
        self.assertEqual(self.forwarded(), [])
        self.b.kernel.complete.assert_called_once()

    def test_router_can_still_forward_with_remote_followup(self):
        self.other_message("已建调研任务 #1「Pulse」", source="control")
        route(self.b, {"mode": "act", "calls": [{"tool": "remote_followup", "args": {}}]})
        out = owner_dm(self.b, "设置菜单那几套方案再加一套极简风的")
        self.assertIn("已发给 MAC（#R5）", out)
        self.assertEqual(self.forwarded()[0]["prompt"], "设置菜单那几套方案再加一套极简风的")

    def test_send_attempt_records_origin(self):
        b = object.__new__(Bridge)
        b.cfg = settings.Settings(os.path.join(tempfile.mkdtemp(), "s.json"), {})
        b.sender = mock.Mock()
        b.sender.human_idle.return_value = None
        b.sender.last_open = 0.0
        b.names_cache = {"wxid_owner": "煜哥"}
        b.sent_hashes = []
        b.media_sent = {}
        job = SendJob(chat="wxid_owner", text="#R5 的回复", source="control", origin="remote:R5", verify=False)
        b._attempt(job)
        self.assertTrue(job.ok)
        self.assertEqual(b.last_out("wxid_owner")[1], "remote:R5")
        b._attempt(SendJob(chat="wxid_owner", text="审批意见", source="api", verify=False))
        self.assertEqual(b.last_out("wxid_owner")[1], "")
        self.assertEqual(b.last_out("someone_else"), (0.0, ""))


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
LONG = "结论：卡片图走通了。\n\n## 现在的情况\n" + "\n".join(f"- 第 {i} 条" for i in range(12)) + "\n\n↩"


def record_with_images(b, fail_image: bool = False):
    def fake_send(job: SendJob):
        job.ok = not (fail_image and job.image)
        job.error = "" if job.ok else "paste failed"
        if job.ok:
            b.note_out(job)
        b._sent.append((job.chat, job.text if job.text is not None else f"<image:{os.path.basename(job.image or '')}>"))
        return job
    b.send = fake_send


def start_and_poll(b, **kw):
    b.remote.heartbeat("mac", "MacBookPro")
    b.remote.start_session("mac", "TixXin/Fuyu", "看下 PR", **kw)
    return b.remote.poll("mac", wait=0.1)[0]["seq"]


class RemoteCardTest(unittest.TestCase):
    def test_summary_skips_markdown_and_marker(self):
        self.assertEqual(ra.card_summary("## 标题\n**结论**：可以合。后面还有。\n↩"), "标题")
        self.assertEqual(ra.card_summary("\n- `a.py` 改好了。再说别的"), "a.py 改好了。")
        self.assertEqual(ra.card_summary("↩"), "")
        self.assertIsNone(ra.decode_card("not base64!!"))
        self.assertIsNone(ra.decode_card(base64.b64encode(b"GIF89a").decode()))
        self.assertEqual(ra.decode_card(base64.b64encode(PNG).decode()), PNG)

    def test_owner_gets_card_image_then_summary_with_footer(self):
        b = make_bridge()
        seq = start_and_poll(b)
        record_with_images(b)
        b._sent.clear()
        res = b.remote.deliver_reply("R1", seq, True, LONG, duration_s=30, cost_usd=0.1,
                                     card_png_b64=base64.b64encode(PNG).decode())
        self.assertTrue(res.get("card"))
        sent = wait_sent(b, 2)
        self.assertEqual(len(sent), 2)
        self.assertTrue(sent[0][1].startswith("<image:R1-"))
        self.assertIn("结论：卡片图走通了。", sent[1][1])
        self.assertIn("MAC #R1 · 30s", sent[1][1])
        self.assertNotIn("第 11 条", sent[1][1])
        cards = os.listdir(os.path.join(b.remote.root, "cards"))
        self.assertEqual(len(cards), 1)

    def test_card_send_failure_falls_back_to_full_text(self):
        b = make_bridge()
        seq = start_and_poll(b)
        record_with_images(b, fail_image=True)
        b._sent.clear()
        b.remote.deliver_reply("R1", seq, True, LONG, card_png_b64=base64.b64encode(PNG).decode())
        sent = wait_sent(b, 3)
        texts = [t for _, t in sent if not t.startswith("<image:")]
        self.assertTrue(any("第 11 条" in t for t in texts))

    def test_bad_card_or_error_reply_keeps_plain_text(self):
        b = make_bridge()
        seq = start_and_poll(b)
        record_with_images(b)
        b._sent.clear()
        res = b.remote.deliver_reply("R1", seq, True, LONG, card_png_b64="@@@")
        self.assertNotIn("card", res)
        sent = wait_sent(b, 1)
        self.assertFalse(any(t.startswith("<image:") for _, t in sent))
        self.assertIn("第 11 条", sent[0][1])

    def test_group_delivery_sends_card_and_summary_without_footer(self):
        b = make_bridge()
        seq = start_and_poll(b, reply_chat="g@chatroom")
        record_with_images(b)
        b._sent.clear()
        res = b.remote.deliver_reply("R1", seq, True, LONG, card_png_b64=base64.b64encode(PNG).decode())
        self.assertTrue(res.get("delivered_group"))
        sent = wait_sent(b, 3)
        group = [t for chat, t in sent if chat == "g@chatroom"]
        self.assertTrue(group[0].startswith("<image:"))
        self.assertEqual(group[1], "结论：卡片图走通了。")
        owner = [t for chat, t in sent if chat == "wxid_owner"]
        self.assertIn("（图片）", owner[0])


if __name__ == "__main__":
    unittest.main()
