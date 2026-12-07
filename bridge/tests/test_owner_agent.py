"""主人自然语言 Agent 路由测试：权限硬锁、闲聊零开销放行、补截图、改人设规则+撤销、二次确认开 issue/派修、改设置。"""

import os
import tempfile
import time
import unittest
from unittest import mock

from fuxi_bridge import control, events, feedback as fb, issues as isu, knowledge as kn, owner_agent as oa, settings
from fuxi_bridge.app import Bridge
from fuxi_bridge.messages import Message


def make_bridge():
    d = tempfile.mkdtemp()
    b = object.__new__(Bridge)
    b.self_wxid = "wxid_bot"
    b.kernel_ready = False
    b.masters = ["wxid_owner"]
    b.cfg = settings.Settings(os.path.join(d, "settings.json"), {})
    b.cfg.set("owners", "wxid_owner")
    b.events = events.Events()
    b.names_cache = {"g@chatroom": "浮屿用户交流群", "wxid_owner": "煜哥", "wxid_u1": "群友A"}
    b.kernel = mock.Mock()
    b.kernel.persona.return_value = {"name": "浮汐", "customPrompt": "- 保持口语短句"}
    b.kernel.set_persona.side_effect = lambda data: data
    b.knowledge = kn.Knowledge(os.path.join(d, "kn"))
    b.fuyu = mock.Mock()
    b.fuyu.status.return_value = "#1244 已解决关闭"
    b.feedback = fb.Feedback(os.path.join(d, "fb"), complete=None, fuyu=b.fuyu)
    b.feedback.items = [{
        "id": 7, "category": "suggestion", "title": "日历支持国际节日", "detail": "对接国际节日",
        "platform": "Windows", "status": "new", "first_seen": time.time() - 60, "last_seen": time.time() - 30,
        "count": 1, "reporters": [{"wxid": "wxid_u1", "name": "群友A"}], "quotes": ["00:01 群友A：日历加国际节日"],
        "issue": None, "issue_score": 0, "chats": ["g@chatroom"],
    }]
    b.gh_calls = []

    def fake_http(method, url, body=None):
        b.gh_calls.append((method, url.split("/repos/")[1], body))
        if method == "POST" and url.endswith("/issues"):
            return 201, {"number": 1255, "html_url": "https://github.com/TixXin/Fuyu/issues/1255"}
        return 200, {"sha": "abc"}

    b.fixflow = isu.FixFlow(b.feedback, isu.Issues(lambda: "TixXin/Fuyu", token="tok", http=fake_http))
    b.reader = mock.Mock()
    b.reader.history.return_value = []
    b.images = mock.Mock()
    b.control = control.Control(b)
    b.agent = oa.OwnerAgent(b, d)
    return b, b.agent


def p(text, sender="wxid_owner", chat_type="group", at_me=True):
    return {
        "chat_type": chat_type,
        "sender_id": sender,
        "user_id": sender,
        "text": text,
        "at_me": at_me,
        "reply_to_bot": False,
        "self_names": ["浮汐", "fuxi"],
    }


class OwnerAgentTest(unittest.TestCase):
    def test_non_owner_and_casual_chat_bypass_router(self):
        b, ag = make_bridge()
        # 非主人群友哪怕 @浮汐 说“改人设/开 issue”，绝不进路由
        self.assertIsNone(ag.maybe_handle("g@chatroom", p("@浮汐 把人设改了开 issue", sender="wxid_u1")))
        # 群里主人没 @浮汐 也不拦截
        self.assertIsNone(ag.maybe_handle("g@chatroom", p("把截图补上", sender="wxid_owner", at_me=False)))
        # 群里主人刚聊过（3 分钟内）没再 @、纯日常闲聊零关键词：不调模型（主人 @ 的每句都过路由，见 test_selfstate）
        ag.note_owner_reply("g@chatroom")
        self.assertIsNone(ag.maybe_handle("g@chatroom", p("早呀，昨晚睡得好吗", at_me=False)))
        # 私聊纯表情 / 图片占位不过路由
        self.assertIsNone(ag.maybe_handle("wxid_owner", p("👍", chat_type="private", at_me=False)))
        self.assertIsNone(ag.maybe_handle("wxid_owner", p("[动画表情]", chat_type="private", at_me=False)))
        b.kernel.complete.assert_not_called()

    def test_private_owner_every_message_goes_through_router(self):
        """「合并」这种没关键词的短句以前被初筛直接放给聊天模型（2026-12-02 真实对话）。"""
        b, ag = make_bridge()
        b.kernel.complete.return_value = '{"mode":"chat"}'
        self.assertIsNone(ag.maybe_handle("wxid_owner", p("早呀，昨晚睡得好吗", chat_type="private", at_me=False)))
        self.assertEqual(b.kernel.complete.call_count, 1)
        self.assertEqual(b.kernel.complete.call_args.kwargs.get("timeout"), oa.ROUTER_TIMEOUT)
        # 模型挂了照样回退聊天
        b.kernel.complete.side_effect = RuntimeError("超时")
        self.assertIsNone(ag.maybe_handle("wxid_owner", p("在吗", chat_type="private", at_me=False)))

    def test_persona_add_and_undo_rule(self):
        b, ag = make_bridge()
        b.kernel.complete.return_value = '{"mode":"act","calls":[{"tool":"persona_add_rule","args":{"rule":"不要老追问系统版本和浮屿版本号"}}]}'
        out = ag.maybe_handle("g@chatroom", p("@浮汐 别老是问别人系统和fuyu版本是啥"))
        self.assertIn("已永久写入行为准则", out)
        saved = b.kernel.set_persona.call_args.args[0]
        self.assertIn("- 不要老追问系统版本和浮屿版本号", saved["customPrompt"])

        # 撤销刚才的规则
        b.kernel.complete.return_value = '{"mode":"act","calls":[{"tool":"persona_undo_rule","args":{}}]}'
        out2 = ag.maybe_handle("wxid_owner", p("撤销刚才的规则", chat_type="private", at_me=False))
        self.assertIn("已恢复", out2)
        self.assertEqual(b.kernel.set_persona.call_args.args[0]["customPrompt"], "- 保持口语短句")

    def test_attach_recent_image_to_feedback(self):
        b, ag = make_bridge()
        now = int(time.time())
        b.reader.history.return_value = [
            Message(chat="g@chatroom", local_id=149, sort_seq=149, type="image", sender="wxid_u1",
                    is_self=False, create_time=now - 20, text="[图片]", source="", shard="m0", media="img123456"),
        ]
        b.images.load.return_value = (b"\xff\xd8\xff\xe0FAKEJPG", "full")
        b.kernel.complete.return_value = '{"mode":"act","calls":[{"tool":"feedback_attach_images","args":{"fb_id":0,"count":1,"upload_if_issue":true}}]}'
        out = ag.maybe_handle("g@chatroom", p("@浮汐 把这个截图补上"))
        self.assertIn("已把 1 张新截图补到 FB-7", out)
        self.assertEqual(b.feedback.get(7)["images"], ["img123456.jpg"])

    def test_issue_fix_requires_confirmation_then_executes(self):
        b, ag = make_bridge()
        b.kernel.complete.return_value = '{"mode":"act","calls":[{"tool":"issue_fix","args":{"fb_id":7,"target":"mac","mode":"fg"}}]}'
        prev = ag.maybe_handle("wxid_owner", p("把日历需求开个 issue 让 mac 前台修", chat_type="private", at_me=False))
        self.assertIn("【预览】", prev)
        self.assertIn("Mac 前台修复", prev)
        self.assertEqual(b.gh_calls, [])

        # 回复「好」直接执行，无需再调路由器模型
        b.kernel.complete.reset_mock()
        res = ag.maybe_handle("wxid_owner", p("好", chat_type="private", at_me=False))
        b.kernel.complete.assert_not_called()
        self.assertIn("FB-7 → issue #1255", res)
        self.assertIn("fix-mac", b.gh_calls[0][2]["labels"])
        self.assertIn("fix-fg", b.gh_calls[0][2]["labels"])

    def test_setting_set_and_faq_add(self):
        b, ag = make_bridge()
        b.kernel.complete.return_value = '{"mode":"act","calls":[{"tool":"setting_set","args":{"key":"fuyu_feedback_pct","value":"80"}}]}'
        out = ag.maybe_handle("wxid_owner", p("反馈兜底概率调到80", chat_type="private", at_me=False))
        self.assertIn("已修改「反馈兜底概率」→ 80", out)
        self.assertEqual(b.cfg.get("fuyu_feedback_pct"), 80)

        b.kernel.complete.return_value = '{"mode":"act","calls":[{"tool":"kb_faq_add","args":{"q":"怎么关开机自启","a":"在设置-常规里关闭"}}]}'
        out2 = ag.maybe_handle("wxid_owner", p("记住有人问怎么关开机自启就在设置-常规里关闭", chat_type="private", at_me=False))
        self.assertIn("已记入知识库常见问答", out2)
        self.assertEqual(len(b.knowledge.faq_list()), 1)

    def test_issue_fix_matches_query_instead_of_latest_unrelated(self):
        b, ag = make_bridge()
        # 新增一条更新时间更晚的无关反馈 FB-9（反重力）
        b.feedback.items.append({
            "id": 9, "category": "question", "title": "弹窗点允许后回到Antigravity再确认是否正常",
            "detail": "反重力审批 hook", "platform": "未知", "status": "new",
            "first_seen": time.time() - 5, "last_seen": time.time() - 1, "count": 1,
            "reporters": [{"wxid": "wxid_u1", "name": "群友A"}], "quotes": ["16:06 群友A：反重力"],
            "issue": None, "issue_score": 0, "chats": ["g@chatroom"],
        })
        b.kernel.complete.return_value = '{"mode":"act","calls":[{"tool":"issue_fix","args":{"fb_id":0,"query":"日历","target":"mac","mode":"fg"}}]}'
        prev = ag.maybe_handle("g@chatroom", p("@浮汐 把刚才那个日历需求开个 issue 让 mac 前台修"))
        self.assertIn("日历支持国际节日", prev)
        self.assertIn("FB-7", prev)
        self.assertNotIn("Antigravity", prev)

        # 关键词不匹配任何反馈时不乱抓最新一条
        b.kernel.complete.return_value = '{"mode":"act","calls":[{"tool":"issue_fix","args":{"fb_id":0,"query":"蓝牙耳机","target":"mac","mode":"fg"}}]}'
        miss = ag.maybe_handle("g@chatroom", p("@浮汐 把蓝牙耳机那个开 issue"))
        self.assertIn("没找到和「蓝牙耳机」匹配的反馈", miss)

    def test_router_returns_chat_falls_through(self):
        b, ag = make_bridge()
        b.kernel.complete.return_value = '{"mode":"chat"}'
        self.assertIsNone(ag.maybe_handle("g@chatroom", p("@浮汐 你分析下这个截图的问题原因")))


class RemoteRepoTest(unittest.TestCase):
    """12-07 #R5：主人在群里「@浮汐 - Fuxi 我觉得现在的设置菜单……」，句首的 Fuxi 是称呼，任务是浮屿的设置菜单，却开在了 TixXin/Fuxi。"""

    def test_clean_text_drops_whole_group_card_mention(self):
        for text in ("@浮汐 - Fuxi 我觉得现在的设置菜单 选项太多", "@浮汐 - Fuxi 我觉得现在的设置菜单 选项太多"):
            for names in (["浮汐", "浮汐 - Fuxi"], ["浮汐 - Fuxi", "浮汐"], ["浮汐"]):
                with self.subTest(text=text, names=names):
                    self.assertEqual(oa.OwnerAgent._clean_text({"text": text, "self_names": names}),
                                     "我觉得现在的设置菜单 选项太多")
        # 换行保留：「好\n（引用……）」第一行还要单独认
        self.assertEqual(oa.OwnerAgent._clean_text({"text": "@浮汐 好\n（引用 你 的消息：x）", "self_names": ["浮汐"]}),
                         "好\n（引用 你 的消息：x）")

    def test_dispatch_repo_ignores_vocative(self):
        b, ag = make_bridge()
        cases = {
            "- Fuxi 我觉得现在的设置菜单 选项太多 另外把 frp 在 mac 上部署": "TixXin/Fuyu",
            "Fuxi，设置菜单太乱了 让 mac 重新设计": "TixXin/Fuyu",
            "浮汐 帮我让 mac 改下托盘菜单": "TixXin/Fuyu",
            "让 mac 调研分析然后开发插件系统的首页小组件功能": "TixXin/Fuyu",
            "让 mac 改下浮汐的群发逻辑": "TixXin/Fuxi",
            "让 mac 审下插件市场新上架的 PR": "TixXin/fuyu-plugins",
        }
        for text, repo in cases.items():
            with self.subTest(text=text):
                self.assertEqual(ag._dispatch_repo(text), repo)

    def test_write_intent_words(self):
        for text in ("把托管机房服务器上搭建的 frp 在 mac 上部署", "调研分析然后开发首页小组件", "审完没问题就合并",
                     "装上 frpc 配好开机自启", "改完提交推送"):
            with self.subTest(text=text):
                self.assertTrue(oa.wants_write(text))
        for text in ("让 mac 看下 #1580 这个 PR", "看下 #1580 能不能合并", "查下这个报错是什么原因"):
            with self.subTest(text=text):
                self.assertFalse(oa.wants_write(text))

    def test_router_prompt_rules_and_examples(self):
        import json
        sysp = oa.ROUTER_SYSTEM
        self.assertIn("句首的「Fuxi」「浮汐」「- Fuxi」是主人在叫你", sysp)
        self.assertIn("浮屿（Fuyu）的功能——设置、岛、待办、插件系统", sysp)
        self.assertIn("remote_followup", oa.TOOLS)
        self.assertEqual(oa.TOOL_TITLES["remote_followup"], "远程会话")

        def example(marker):
            line = next(ln for ln in sysp.splitlines() if marker in ln)
            return json.loads(line.split("→ ", 1)[1])["calls"][0]

        r5 = example("Fuxi 我觉得现在的设置菜单")
        self.assertEqual(r5["tool"], "remote_start")
        self.assertEqual(r5["args"]["repo"], "TixXin/Fuyu")
        self.assertFalse(r5["args"]["readonly"])
        r4 = example("claude fable5.2 xhigh")
        self.assertEqual((r4["args"]["model"], r4["args"]["effort"]), ("claude-fable-5-2", "xhigh"))
        r3 = example("开发插件系统的首页小组件功能")
        self.assertEqual(r3["args"]["repo"], "TixXin/Fuyu")
        self.assertFalse(r3["args"]["readonly"])
        self.assertEqual(example("再加一套极简风的")["tool"], "remote_followup")


if __name__ == "__main__":
    unittest.main()


class QuickReplyTest(unittest.TestCase):
    """私聊短回复：「做」「按你推荐来」对应最近等你回的分诊卡；远程会话开着时「发 beta」「合并」和新卡片的回复不再被转给电脑。
    2026-12-04/06 真实对话：「按你推荐来」「做」都没接住，要重打 /做 编号；「发 beta」被只读会话接走跑了 6 分钟。"""

    def setUp(self):
        self.b, self.a = make_bridge()
        now = time.time()
        self.card = {"source": "github", "id": 1516, "autopilot": {"stage": "triaged", "gate": "propose", "notified_at": now - 60}}
        ap = mock.Mock()
        ap.awaiting.return_value = [self.card]
        ap.card_at.side_effect = lambda it: it["autopilot"]["notified_at"]
        ap.approve.side_effect = lambda ref, go=True: f"{'做' if go else '别做'}:{ref}"
        ap.mode.return_value = "beta"
        ap.meta = {}
        self.b.autopilot = ap
        self.b.remote = mock.Mock()
        self.b.remote.has_active.return_value = False
        self.b.remote.active_info.return_value = {"id": "R2", "target": "mac", "repo": "TixXin/Fuyu"}
        self.b.remote.named.return_value = False
        self.b.remote.said.return_value = ""
        self.b.remote.handle_private_message.return_value = "已发给 MAC（#R2）继续执行…"

    def dm(self, text):
        return self.a.maybe_handle("wxid_owner", p(text, chat_type="private", at_me=False))

    def session_spoke_last(self):
        """浮汐发给主人的上一条是 #R2 的回复：主人接着说的话归会话。"""
        self.b._last_out = {"wxid_owner": (time.time(), "remote:R2")}

    def test_go_binds_to_the_only_waiting_card(self):
        self.assertEqual(self.dm("做"), "做:#1516")
        self.assertEqual(self.dm("按你推荐来"), "做:#1516")
        self.assertEqual(self.dm("别做"), "别做:#1516")
        self.assertEqual(self.dm("做 56"), "做:56")
        self.b.kernel.complete.assert_not_called()

    def test_several_cards_are_listed(self):
        now = time.time()
        other = {"source": "fb", "id": 57, "autopilot": {"notified_at": now - 30}}
        self.b.autopilot.awaiting.return_value = [other, self.card]
        with mock.patch("fuxi_bridge.autopilot.item_code", side_effect=lambda it: f"X-{it['id']}"), \
             mock.patch("fuxi_bridge.autopilot.item_cmd_ref", side_effect=lambda it: str(it["id"])):
            out = self.dm("按你推荐来")
        self.assertIn("等你回的卡有 2 张：X-57、X-1516", out)
        self.assertIn("「做 57」", out)
        self.b.autopilot.approve.assert_not_called()

    def test_handoff_reply_starts_the_matching_item(self):
        """12-07 20:34：主人回【浮屿群求助】「建任务」，路由调 issue_open 没编号，什么也没建。"""
        ap = self.b.autopilot
        ap.approve.side_effect = lambda ref, go=True, note=None: f"已开工 {ref}（{note}）"
        self.assertIn("最近 6 小时没有群求助", self.a._handoff_task())
        self.b.last_handoff = {"at": time.time() - 60, "chat": "g@chatroom", "sender": "wxid_u1", "name": "群友A",
                               "q": "日历能加上国际节日吗", "mids": []}
        out = self.dm("建任务")
        self.assertIn("FB-7「日历支持国际节日」：已开工 7", out)
        self.assertIn("建任务", ap.approve.call_args.kwargs["note"])
        self.b.kernel.complete.assert_not_called()
        self.b.last_handoff["at"] = time.time() - 7 * 3600
        self.assertIn("最近 6 小时没有群求助", self.a._handoff_task())

    def test_handoff_unclassified_message_classifies_first(self):
        self.b.last_handoff = {"at": time.time() - 60, "chat": "g@chatroom", "sender": "wxid_zz", "name": "群友B",
                               "q": "托盘图标点了没反应", "mids": []}
        with mock.patch.object(self.b.feedback, "classify", return_value="") as cl:
            out = self.a._handoff_task()
        cl.assert_called_once()
        self.assertIn("还没整理成反馈条目", out)
        self.b.autopilot.approve.assert_not_called()
        with mock.patch.object(self.b.feedback, "classify", return_value=""):
            self.assertIn("还没整理成反馈条目", self.a._exec("wxid_owner", "handoff_task", {}))
        self.assertIn("handoff_task", oa.TOOLS)

    def test_hand_to_orca_by_number_last_handoff_or_newest(self):
        """「建任务 让 orca 做」「交给 orca」：不调模型，按编号 / 最近群求助 / 最新新反馈交给 Orca。"""
        ap = self.b.autopilot
        ap.approve.side_effect = lambda ref, go=True, note=None, route="": f"{route}:{ref}"
        self.assertEqual(self.dm("交给 orca FB-80"), "orca:FB-80")
        self.assertEqual(self.dm("把 80 交给 Orca 修"), "orca:80")
        self.assertIn("orca:7", self.dm("交给 orca"))          # 没群求助：最新一条新反馈 FB-7
        self.b.last_handoff = {"at": time.time() - 60, "chat": "g@chatroom", "sender": "wxid_u1", "name": "群友A",
                               "q": "日历能加上国际节日吗", "mids": []}
        out = self.dm("建任务 让 orca 做")
        self.assertIn("FB-7「日历支持国际节日」：orca:7", out)
        self.assertIn("orca", ap.approve.call_args.kwargs["note"])
        # 群里 @ 浮汐说也接
        self.assertEqual(self.a.maybe_handle("g@chatroom", p("@浮汐 交给 orca 80")), "orca:80")
        self.b.kernel.complete.assert_not_called()
        self.assertIn("handoff_orca", oa.TOOLS)
        self.assertEqual(self.a._exec("wxid_owner", "handoff_orca", {"ref": "GH-1623"}), "orca:GH-1623")
        self.b.feedback.items[0]["status"] = "known"
        self.b.last_handoff = {}
        self.assertIn("最近没有新的群反馈", self.a._handoff_orca())

    def test_no_card_falls_through_to_router(self):
        self.b.autopilot.awaiting.return_value = []
        self.b.kernel.complete.return_value = '{"mode":"chat"}'
        self.assertIsNone(self.dm("做"))
        self.b.kernel.complete.assert_called_once()

    def test_remote_session_keeps_its_own_follow_ups(self):
        r = self.b.remote
        r.has_active.return_value = True
        r.last_reply_at.return_value = time.time()          # 会话刚回过话，比卡片新
        self.session_spoke_last()
        self.assertEqual(self.dm("按你推荐来"), "已发给 MAC（#R2）继续执行…")
        self.assertEqual(self.dm("再看下第二条"), "已发给 MAC（#R2）继续执行…")
        self.b.autopilot.approve.assert_not_called()
        # 卡片比会话最近一次回话新：回卡片
        r.last_reply_at.return_value = time.time() - 600
        self.assertEqual(self.dm("做"), "做:#1516")

    def test_ship_beta_is_never_sent_to_remote_session(self):
        r = self.b.remote
        r.has_active.return_value = True
        r.last_reply_at.return_value = time.time()
        out = self.dm("发 beta")
        self.assertIn("【确认】立即排一班 beta", out)
        self.b.autopilot.request_beta.return_value = "好，已排入立即发 beta 车次"
        r.last_reply_at.return_value = time.time() - 1      # 确认比会话回话新
        self.assertEqual(self.dm("好"), "好，已排入立即发 beta 车次")
        r.handle_private_message.assert_not_called()

    def test_confirm_older_than_remote_reply_goes_to_remote(self):
        self.a.pending["wxid_owner"] = {"at": time.time() - 120, "desc": "x", "fn": lambda: "bridge"}
        r = self.b.remote
        r.has_active.return_value = True
        r.last_reply_at.return_value = time.time() - 10     # 会话在确认之后又问了一句
        self.session_spoke_last()
        self.assertEqual(self.dm("好"), "已发给 MAC（#R2）继续执行…")

    def test_remote_session_does_not_swallow_replies_to_other_messages(self):
        # 12-07 15:01:58 浮汐私发了统管的审批意见（API /send），主人 15:02 回「做」，被转进了 #R5
        r = self.b.remote
        r.has_active.return_value = True
        r.last_reply_at.return_value = time.time()
        self.b._last_out = {"wxid_owner": (time.time(), "")}
        self.b.kernel.complete.return_value = '{"mode":"chat"}'
        self.assertIsNone(self.dm("好的 就这么办"))
        r.handle_private_message.assert_not_called()
        ctx = self.b.kernel.complete.call_args.args[1]
        self.assertIn("进行中的远程会话：#R2", ctx)
        # 路由判断是给会话的：remote_followup 转过去，回执记在会话名下
        self.b.kernel.complete.return_value = '{"mode":"act","calls":[{"tool":"remote_followup","args":{}}]}'
        self.assertEqual(self.dm("方案再加一套极简风的"), "已发给 MAC（#R2）继续执行…")
        r.handle_private_message.assert_called_once()
        self.assertEqual(r.handle_private_message.call_args.args[0], "方案再加一套极简风的")
        self.assertEqual(self.a.reply_origin("wxid_owner"), "remote:R2")
        # 点名会话：不问路由
        self.b.kernel.complete.reset_mock()
        r.named.return_value = True
        self.assertEqual(self.dm("#R2 预览页用浏览器打开"), "已发给 MAC（#R2）继续执行…")
        self.b.kernel.complete.assert_not_called()
