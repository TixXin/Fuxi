"""用户群里什么时候开口（2026-12-07 浮屿用户交流群下午复盘）：主人让浮汐答 / 主人没顾上就接、不是对她说的不乱插话、
版本发布时刻和首页组件的资料、不说重复话。群聊内容是照着当天的记录改写的合成数据。"""

import collections
import os
import tempfile
import time
import unittest
from unittest import mock

from fuxi_bridge import assist, events, grouptalk, settings, timing
from fuxi_bridge import knowledge as kn
from fuxi_bridge.app import Bridge
from fuxi_bridge.fuyu import Fuyu, when
from fuxi_bridge.messages import Message

G = "g@chatroom"
NOW = time.time()
OWNER, YUN, LI, LU, JUN = "wxid_owner", "wxid_yun", "wxid_li", "wxid_lu", "wxid_jun"


def msg(text, sender=YUN, t=NOW, n=1, mtype="text", quote=None, source="", self_=False, media=""):
    return Message(chat=G, local_id=n, sort_seq=n, type=mtype, sender=sender, is_self=self_, create_time=int(t),
                   text=text, source=source, shard="m0", quote=quote or {}, media=media)


def bridge():
    b = object.__new__(Bridge)
    b.cfg = settings.Settings(os.path.join(tempfile.mkdtemp(), "s.json"), {})
    b.cfg.set("assistant_groups", "浮屿用户交流群")
    b.cfg.set("owner_notify_hours", "")
    b.cfg.set("fuyu_qa_delay", 0)
    b.self_wxid = "wxid_bot"
    b.masters = [OWNER]
    b.names_cache = {G: "浮屿用户交流群", OWNER: "煜哥 - tixxin", YUN: "小云", LI: "小李", LU: "小路", JUN: "小俊"}
    b.self_names = lambda chat: ["浮汐 - Fuxi", "浮汐"]
    k = object.__new__(kn.Knowledge)
    k.index = kn.Index([kn.Chunk("x", f"其他{i}", f"待办日历音乐歌词第{i}条") for i in range(20)] + kn.builtin_chunks())
    k.floor = 3.0
    b.knowledge = k
    b.fuyu = mock.Mock(latest=mock.Mock(return_value=None), find=mock.Mock(return_value=[]),
                       version_brief=mock.Mock(return_value=""), release_times=mock.Mock(return_value=""))
    b.kernel = mock.Mock()
    b.handoffs = collections.deque(maxlen=50)
    b.events = events.Events()
    b.send = mock.Mock(return_value=mock.Mock(ok=True))
    b.pool = mock.Mock()
    b.memo = mock.Mock()
    b.reader = mock.Mock()
    b.reader.member_name.return_value = ""
    b.paused = False
    return b


def payload(text, sender=YUN, at=False, msg_id="g:m0:9", mids=None, **kw):
    return {"chat_type": "group", "text": text, "at_me": at, "reply_to_bot": False, "self_names": ["浮汐 - Fuxi", "浮汐"],
            "senderName": {YUN: "小云", LI: "小李", LU: "小路", JUN: "小俊", OWNER: "煜哥"}.get(sender, "群友"),
            "sender_id": sender, "user_id": sender, "msg_id": msg_id, "_mids": mids or [], **kw}


YUN_ASK = msg("本地装的插件咋不能运行了？", t=NOW - 61, n=1)
YUN_IMG = msg("[图片]", t=NOW - 60, n=2, mtype="image", media="a" * 32)


class OwnerDelegatesTest(unittest.TestCase):
    """12-07 15:28 小云 问插件不能运行，主人 15:36 回「问问 ai」，浮汐一直让贤到 15:55。"""

    def test_ask_ai_takes_over_the_users_question(self):
        b = bridge()
        b.reader.history.return_value = [msg("pulse是功能向的", sender=LU, t=NOW - 900, n=0), YUN_ASK, YUN_IMG,
                                         msg("哈哈哈", sender=LU, t=NOW - 30, n=3)]   # 后面别人插的闲聊不算
        mine = msg("问问 ai", sender=OWNER, n=4)
        self.assertTrue(b._owner_delegates(G, payload("问问 ai", sender=OWNER), [mine]))
        args = b.pool.submit.call_args.args
        self.assertEqual(args[0], b._dispatch)
        self.assertEqual([m.msg_id for m in args[2]], [YUN_ASK.msg_id, YUN_IMG.msg_id])
        self.assertTrue(args[5], "按补回的方式走，内核不当成重复消息")
        b.memo.user_said.assert_called_once()   # 主人这句没进内核，补记

        # 那两条再走一遍 _assist：当成 @ 了浮汐，查资料作答，不再私聊主人「转人工」
        b._handoff = mock.Mock(wraps=b._handoff)
        b.kernel.complete.side_effect = Exception("模型不可用")
        p = payload("本地装的插件咋不能运行了？\n[图片]（图片内容：插件列表全部显示「未运行」）",
                    mids=[YUN_ASK.msg_id, YUN_IMG.msg_id])
        b._assist(G, p)
        self.assertTrue(p["at_me"])
        self.assertIn("煜哥在群里让你来回答小云刚才的问题", p["fuxi_context"])
        self.assertNotIn("_takeover", p)
        self.assertEqual(b._turn_kind(p), "takeover")
        b.send.assert_not_called()

    def test_quote_plus_bare_at_targets_the_quoted_user(self):
        b = bridge()
        b.reader.history.return_value = [msg("回退3.15了", t=NOW - 1000, n=0), YUN_ASK, YUN_IMG,
                                         msg("这个桌面管理软件还可以", sender=LU, t=NOW - 30, n=4)]
        q = {"sender": YUN, "name": "小云", "text": "本地装的插件咋不能运行了？"}
        mine = msg("@浮汐 - Fuxi ", sender=OWNER, n=5, mtype="quote", quote=q)
        self.assertTrue(b._owner_delegates(G, payload("@浮汐 - Fuxi ", sender=OWNER, at=True), [mine]))
        sent = b.pool.submit.call_args.args[2]
        self.assertEqual([m.msg_id for m in sent], [YUN_ASK.msg_id, YUN_IMG.msg_id], "从被引用的那条起，不拉 小路")

    def test_not_a_delegation(self):
        b = bridge()
        b.reader.history.return_value = [YUN_ASK, YUN_IMG]
        cases = [
            ("@浮汐 - Fuxi 调研下 pulse 这个开源文件管理软件 底层实现是什么", OWNER, True),   # 主人交代正事
            ("@浮汐 - Fuxi 让 mac 看下#1580 PR", OWNER, True),
            ("小助手回复得还挺快", OWNER, False),
            ("问问 ai", LI, False),                                                         # 不是主人
        ]
        for text, who, at in cases:
            self.assertFalse(b._owner_delegates(G, payload(text, sender=who, at=at), [msg(text, sender=who, n=7)]), text)
        b.pool.submit.assert_not_called()
        b.reader.history.return_value = [msg("哈哈哈", sender=LU, t=NOW - 60, n=0)]
        self.assertFalse(b._owner_delegates(G, payload("问问 ai", sender=OWNER), [msg("问问 ai", sender=OWNER, n=8)]),
                         "半小时内没人提问：交回给正常流程")

    def test_already_answered_is_swallowed(self):
        b = bridge()
        b.reader.history.return_value = [YUN_ASK, YUN_IMG]
        b._bot_replied = {(G, YUN): {"any": NOW - 10, "engaged": NOW - 10}}
        self.assertTrue(b._owner_delegates(G, payload("让浮汐看看", sender=OWNER), [msg("让浮汐看看", sender=OWNER, n=9)]))
        b.pool.submit.assert_not_called()


class OwnerLateTest(unittest.TestCase):
    """主人在群里，群友报问题（没 @ 谁）：先让开，owner_wait_min 分钟主人没回这位群友就接。"""

    def _yield(self, b, text="本地装的插件咋不能运行了？\n[图片]（图片内容：插件列表）", sender=YUN):
        b._owner_active_at = {G: time.time() - 30}
        p = payload(text, sender=sender, _msg_ts=YUN_IMG.create_time)
        with mock.patch("fuxi_bridge.grouptalk.threading.Timer") as timer:
            b._assist(G, p)
        self.assertFalse(p["at_me"])
        return timer

    def test_waits_then_takes_over_when_owner_silent(self):
        b = bridge()
        timer = self._yield(b)
        timer.assert_called_once()
        self.assertAlmostEqual(timer.call_args.args[0], YUN_IMG.create_time + 8 * 60 - time.time(), delta=5)
        b.reader.history.return_value = [YUN_ASK, YUN_IMG, msg("这个桌面管理软件还可以", sender=LU, t=NOW - 30, n=3),
                                         msg("开源的", sender=OWNER, t=NOW - 20, n=4)]   # 主人在跟 小路 聊
        b.kernel.complete.return_value = '{"action":"answer","query":"本地插件 不能运行","reason":"浮屿插件问题"}'
        self.assertTrue(b._owner_wait_fire(G, YUN))
        self.assertEqual([m.msg_id for m in b.pool.submit.call_args.args[2]], [YUN_ASK.msg_id, YUN_IMG.msg_id])
        p = payload("本地装的插件咋不能运行了？", mids=[YUN_ASK.msg_id])
        b.kernel.complete.side_effect = Exception("模型不可用")
        b._assist(G, p)
        self.assertTrue(p["at_me"])
        self.assertIn("8 分钟没顾上回他", p["fuxi_context"])

    def test_no_takeover_when_owner_answered(self):
        for reply in (msg("我让排查下看看", sender=OWNER, t=NOW - 10, n=5, mtype="quote", quote={"sender": YUN}),
                      msg("@小云 你用的哪个版本", sender=OWNER, t=NOW - 10, n=5),
                      msg("这个是已知问题，下个 beta 修", sender=OWNER, t=NOW - 10, n=5)):   # 紧接着他说的
            b = bridge()
            self._yield(b)
            b.reader.history.return_value = [YUN_ASK, YUN_IMG, reply]
            self.assertFalse(b._owner_wait_fire(G, YUN), reply.text)
            b.pool.submit.assert_not_called()

    def test_ask_ai_is_not_an_answer_and_triage_can_veto(self):
        b = bridge()
        self._yield(b)
        b.reader.history.return_value = [YUN_ASK, YUN_IMG, msg("问问 ai", sender=OWNER, t=NOW - 10, n=5)]
        b.kernel.complete.return_value = '{"action":"ignore","query":"","reason":"闲聊"}'
        self.assertFalse(b._owner_wait_fire(G, YUN), "分诊说不是浮屿的问题就不接")
        b.pool.submit.assert_not_called()

    def test_only_problem_reports_wait(self):
        b = bridge()
        self._yield(b, text="我没遇到过卡顿", sender=LU).assert_not_called()
        b.cfg.set("owner_wait_min", 0)
        self._yield(b).assert_not_called()


class UnpromptedTest(unittest.TestCase):
    """不是对浮汐说的话：内核自己起意的不发，主动接话去掉没把握的句子。"""

    def test_kernel_followup_on_side_chat_is_dropped(self):
        # 15:01 主人指挥刚回过一句，小路 对小李说「你说的是哪个时钟」，内核按「你」字接了话
        b = bridge()
        b.kernel.complete.return_value = '{"action":"ignore","query":"","reason":"群友闲聊"}'
        p = payload("你说的是哪个时钟\n这个桌面管理软件的时钟吗", sender=LU)
        b._assist(G, p)
        self.assertEqual(b._turn_kind(p), "quiet")
        resp = {"action": "reply", "bubbles": ["你问的是小李说的那个桌面时钟吧。我刚才查了下，没找到他说的具体是哪款"]}
        self.assertEqual(b._guard_unsolicited(G, p, resp)["action"], "ignore")

    def test_same_user_continuing_or_naming_her_is_kept(self):
        b = bridge()
        b._note_turn(payload("@浮汐 beta7 是凌晨 1 点发的吗", sender=JUN, msg_id="g:m0:1"), "addressed")
        b._note_group_reply(G, payload("x", sender=JUN, msg_id="g:m0:1"), {"reply": "是的"})
        p = payload("凌晨1点", sender=JUN, msg_id="g:m0:2")
        b._note_turn(p, "quiet")
        resp = {"action": "reply", "bubbles": ["对，北京时间 12-07 01:00 发的"]}
        self.assertIs(b._guard_unsolicited(G, p, resp), resp)
        p2 = payload("浮汐你说呢", sender=LI, msg_id="g:m0:3")
        b._note_turn(p2, "quiet")
        self.assertIs(b._guard_unsolicited(G, p2, resp), resp)
        b.cfg.set("unprompted_guard", False)
        p3 = payload("你说的是哪个时钟", sender=LU, msg_id="g:m0:4")
        b._note_turn(p3, "quiet")
        self.assertIs(b._guard_unsolicited(G, p3, resp), resp)

    def test_proactive_reply_without_sure_info_is_dropped(self):
        # 15:17 小李问 小路 的 Pulse 能不能接管 Win+E，浮汐插话
        b = bridge()
        p = payload("设置了没生效", sender=LI)
        b._note_turn(p, "proactive")
        resp = {"action": "reply", "bubbles": [
            "Pulse 接管 Win+E 这块我手头确实没资料，不敢乱说。@小路 你说的设置是在哪一项，快捷键接管那栏？"
            "小李按你路径设了没生效，可能是被系统或其他软件占了 Win+E"]}
        self.assertEqual(b._guard_unsolicited(G, p, resp)["action"], "ignore")
        resp2 = {"action": "reply", "bubbles": ["这张图我这边只收到缩略图，看不清里面是啥。你再说下截图里是什么，或者重发一次原图？"]}
        self.assertEqual(b._guard_unsolicited(G, p, resp2)["action"], "ignore")

    def test_proactive_reply_keeps_the_useful_part(self):
        b = bridge()
        p = payload("企业微信能显示内容了吗", sender=LU)
        b._note_turn(p, "proactive")
        resp = {"action": "reply", "bubbles": ["可以了，v0.3.15 里修过，更新到 0.3.15 或之后就能看到内容。Mac 上我不确定。"]}
        out = b._guard_unsolicited(G, p, resp)
        self.assertEqual(out["bubbles"], ["可以了，v0.3.15 里修过，更新到 0.3.15 或之后就能看到内容。"])
        addressed = payload("@浮汐 这个能修吗", at=True, msg_id="g:m0:5")
        b._note_turn(addressed, "addressed")
        hedge = {"action": "reply", "bubbles": ["这个我手头没资料，先记下转给煜哥"]}
        self.assertIs(b._guard_unsolicited(G, addressed, hedge), hedge, "被 @ 的照常：查不到就说查不到")

    def test_strip_unsure(self):
        self.assertEqual(grouptalk.strip_unsure(["行，重启试试，Winkey 抢注册表的情况挺常见的"]),
                         ["行，重启试试，Winkey 抢注册表的情况挺常见的"])
        self.assertEqual(grouptalk.strip_unsure(["大概率是插件进程和 beta 版没对上。你这个是 Windows 还是 Mac？"]), [])

    def test_unrelated_feedback_list_is_not_a_hit(self):
        b = bridge()
        b.feedback = mock.Mock(items=[{"id": 1, "title": "待办归档不更新", "detail": "", "status": "new", "last_seen": NOW}])
        out, ok = b._exec_readonly_tool("list_feedback", {"query": "pulse"}, [])
        self.assertFalse(ok)
        self.assertNotIn("待办归档", out)
        self.assertIn("Pulse", assist.TRIAGE_SYSTEM)

    def test_feedback_lookup_matches_meaning_and_sender(self):
        """12-07 20:32：「顶部滚动切换」对不上字面「页头滚动切页」，浮汐说没查到、转给煜哥。"""
        from fuxi_bridge import feedback as fbm
        b = bridge()
        b.feedback = fbm.Feedback(tempfile.mkdtemp(), complete=None)
        b.feedback.items = [{"id": 70, "category": "bug", "title": "页头滚动切页时内容跳到别的页",
                             "detail": "滚动页头切换分页，内容和标签对不上", "status": "new", "first_seen": NOW - 1800,
                             "last_seen": NOW - 1800, "count": 1, "reporters": [{"wxid": "wxid_li", "name": "小李"}],
                             "quotes": [], "issue": None, "chats": [G]}]
        out, ok = b._exec_readonly_tool("list_feedback", {"query": "顶部滚动切换 内容和标签不一致"}, [], sender="wxid_li")
        self.assertTrue(ok)
        self.assertIn("FB-70", out)
        out, ok = b._exec_readonly_tool("list_feedback", {"query": "托盘图标不见了"}, [], sender="wxid_li")
        self.assertIn("FB-70", out, "这位群友一天内自己报过的也带上")
        out, ok = b._exec_readonly_tool("list_feedback", {"query": "托盘图标不见了"}, [], sender="wxid_zz")
        self.assertFalse(ok)


class NoDeferTest(unittest.TestCase):
    """12-07 21:30 李斯文 @ 浮汐问 GetWindowSubclass 安装报错：浮汐回「记下了，转给煜哥看」「得煜哥对着代码和打包清单看」
    「等他那边有结论再说」。那句话没碰上带规则的关键词，内核记忆里又有以前的说法。"""

    REPLY = ["这个报错我记下了，转给煜哥看",
             "GetWindowSubclass 是 ComCtl32 v6 里的函数，清单里没声明依赖 v6 就会弹「无法找到入口」。"
             "浮屿是不是同一个原因我没法确认，得煜哥对着代码和打包清单看。\n先别急着反复重装，等他那边有结论再说"]

    def test_strip_defer_keeps_content_and_says_queued(self):
        out, changed = grouptalk.strip_defer(self.REPLY)
        self.assertTrue(changed)
        self.assertEqual(out[0], "这个报错我记下了，会自动排进处理")
        self.assertTrue(out[1].endswith("我没法确认。\n先别急着反复重装"))
        self.assertNotIn("煜哥", "".join(out))
        out, _ = grouptalk.strip_defer(["菜单那个我一并记下转给煜哥看。循环滚动我也记上了，但不替煜哥答应——得他自己掂量"])
        self.assertEqual(out, ["菜单那个我一并记下，会自动排进处理。循环滚动我也记上了"])
        self.assertEqual(grouptalk.strip_defer(["转给煜哥看看"])[0], ["已经记下了，会自动排进处理"])
        for keep in (["商务合作的事我会转告开发者"], ["这个功能还得开发一阵"], ["开发者已经修好了，下个版本发布"]):
            self.assertEqual(grouptalk.strip_defer(keep), (keep, False))

    def test_guard_applies_to_addressed_replies_in_user_group(self):
        b = bridge()
        p = payload("@浮汐 已经出现了2次安装报错了，是什么原因？", at=True)
        b._note_turn(p, "addressed")
        resp = {"action": "reply", "bubbles": list(self.REPLY)}
        out = b._guard_defer(G, p, resp)
        self.assertEqual(out["bubbles"][0], "这个报错我记下了，会自动排进处理")
        self.assertNotIn("煜哥", out["reply"])
        b.cfg.set("no_defer_guard", False)
        self.assertIs(b._guard_defer(G, p, resp), resp)
        b.cfg.set("no_defer_guard", True)
        self.assertIs(b._guard_defer("other@chatroom", p, resp), resp, "不是产品助手群不管")

    def test_rule_rides_on_every_user_group_turn(self):
        q = "已经出现了2次安装报错了，是什么原因？"
        self.assertNotRegex(q, assist.GROUP_CAP_TRIGGER_RE, "以前只有碰上这些词才带规则")
        b = bridge()
        b.kernel.complete.side_effect = Exception("模型不可用")
        p = payload(q, at=True)
        b._assist(G, p)
        self.assertIn("【群里不推给开发者】", p.get("fuxi_context") or "")

class ReleaseTimeTest(unittest.TestCase):
    """16:17 小俊问 beta.7 是不是凌晨 1 点发的：浮汐说只有日期，16:20 又编「仓库 11 月中有更新」。"""

    def setUp(self):
        self.fy = Fuyu(tempfile.mkdtemp(), repo="TixXin/Fuyu", token="", http=lambda u, e="": (404, {}, b"{}"))
        self.fy.releases = [
            {"tag_name": "v0.3.16-beta.7", "published_at": "2026-12-06T17:00:27Z", "prerelease": True,
             "html_url": "https://github.com/TixXin/Fuyu/releases/tag/v0.3.16-beta.7", "body": "## 更新内容\n- 修了右键菜单"},
            {"tag_name": "v0.3.16-beta.6", "published_at": "2026-12-06T16:41:00Z", "prerelease": True,
             "html_url": "", "body": ""},
            {"tag_name": "v0.3.15", "published_at": "2026-12-03T14:40:00Z", "prerelease": False,
             "html_url": "https://github.com/TixXin/Fuyu/releases/tag/v0.3.15", "body": ""},
        ]

    def test_beijing_time(self):
        self.assertEqual(when("2026-12-06T17:00:27Z"), "2026-12-07 01:00")
        self.assertIn("北京时间 2026-12-07 01:00 发布", self.fy.release_notes("v0.3.16-beta.7", fetch_missing=False))
        self.assertIn("最新测试版 v0.3.16-beta.7（北京时间 2026-12-07 01:00 发布）", self.fy.version_brief())
        self.assertIn("- v0.3.16-beta.7（测试版）：2026-12-07 01:00", self.fy.release_times())

    def test_group_question_gets_release_times(self):
        b = bridge()
        b.fuyu = self.fy
        b.kernel.complete.return_value = '{"calls":[],"need_handoff":false}'
        p = payload("@浮汐 - Fuxi 你不是1点发布的beta7吗\n（引用 浮汐 的消息：浮屿测试版 v0.3.16-beta.7 已发布）",
                    sender=JUN, at=True)
        b._assist(G, p)
        ctx = p["fuxi_context"]
        self.assertIn("- v0.3.16-beta.7（测试版）：2026-12-07 01:00", ctx)
        self.assertIn("别编「我查了一下」", ctx)
        # 内核按接话窗口自己接的「你自己去 github 上查呀」也带上
        p2 = payload("你自己去github上查呀\n15小时前发布的beta7", sender=JUN)
        b._owner_active_at = {G: time.time() - 10}
        with mock.patch("fuxi_bridge.grouptalk.threading.Timer"):
            b._assist(G, p2)
        self.assertIn("2026-12-07 01:00", p2["fuxi_context"])
        self.assertIn("别编出处", assist.NO_PROMISE_RULE)


class HomeWidgetTest(unittest.TestCase):
    """16:11 小新问自选股能不能加首页组件，浮汐答成「煜哥刚提过还在调研」。"""

    def test_builtin_answer_is_retrievable(self):
        k = kn.Knowledge(tempfile.mkdtemp())
        hits = k.search("自选股 这个插件 能否更新支持一下首页组件添加")
        self.assertTrue(hits)
        self.assertEqual(hits[0].source, kn.BUILTIN_SOURCE)
        for fact in ("island.widget/v1", "0.3.12-beta.2", "「添加组件」", "桌面组件现在还没有"):
            self.assertIn(fact, hits[0].text)
        self.assertTrue(any(key.startswith("chunk:") for key, _ in k.catalog()))

    def test_research_backstops_with_docs(self):
        b = bridge()
        b.feedback = mock.Mock(items=[{"id": 63, "title": "插件能否作为组件添加到首页", "detail": "", "status": "new",
                                       "last_seen": NOW}])
        b.feedback.progress.return_value = "新"

        def complete(system, text, n, *a, **kw):
            if system is assist.RESEARCH_SYSTEM:
                return '{"calls":[{"tool":"list_feedback","args":{"query":"首页"}}],"need_handoff":false}'
            return "1"   # 资料筛选：第 1 段能答
        b.kernel.complete.side_effect = complete
        p = payload("@浮汐 - Fuxi @煜哥 - tixxin 大佬 自选股 这个插件 能否更新支持一下首页组件添加", sender="wxid_xin", at=True)
        b._assist(G, p)
        ctx = p["fuxi_context"]
        self.assertIn("search_docs（补查文档）", ctx)
        self.assertIn("island.widget/v1", ctx)
        self.assertIn("要做 / 在调研」的是还没有的新东西", ctx)


class RepeatTest(unittest.TestCase):
    """16:17:39、16:17:47、16:17:56 三条都在说「查不到几点发的」。"""

    SAID = ["具体几点发的我这边查不到，只有日期记录，就是今天",
            "你也是检查更新提示「已是最新」吗？还是更新时间对不上？说下你现在版本号，我去对一下"]
    THIRD = ("凌晨1点发的这个我确实查不到，我这边只有日期没记具体时刻。"
             "你那边检查更新提示「已是最新」的话，beta.7 就是当前最高的，没更新的版本了，不是卡住")

    def test_drop_repeats(self):
        out = grouptalk.drop_repeats([self.THIRD], self.SAID)
        self.assertEqual(out, ["你那边检查更新提示「已是最新」的话，beta.7 就是当前最高的，没更新的版本了，不是卡住"])
        self.assertEqual(grouptalk.drop_repeats(["具体几点发的我这边查不到，只有日期记录"], self.SAID), [])
        fresh = ["页头滚动切页会跳这个我记下了。你手上有能稳定复现的切法吗？"]
        self.assertEqual(grouptalk.drop_repeats(fresh, self.SAID), fresh)
        self.assertEqual(grouptalk.drop_repeats(["好的", "好的"], []), ["好的", "好的"], "太短的不比")

    def _deliver(self, b, chat, bubbles, source=None):
        tr = timing.Trace(time.time(), time.time())
        resp = {"action": "reply", "bubbles": bubbles, **({"source": source} if source else {})}
        with mock.patch("fuxi_bridge.replying.time.sleep", lambda s: None):
            return b._deliver(chat, [msg("x", sender=JUN)], resp, tr, time.monotonic()), tr

    def test_deliver_skips_what_she_just_said(self):
        b = bridge()
        b.kernel.send_permission.return_value = (True, "")
        b.rate_ok = lambda chat: True
        b.sent_times = collections.deque(maxlen=50)
        b._revoked = lambda batch: set()
        b.send = mock.Mock(return_value=mock.Mock(ok=True, t_sent=0))
        self.assertTrue(self._deliver(b, G, self.SAID)[0])
        ok, tr = self._deliver(b, G, [self.THIRD])
        self.assertTrue(ok)
        self.assertNotIn("查不到", b.send.call_args.args[0].text)
        ok, tr = self._deliver(b, G, ["具体几点发的我这边查不到，只有日期记录，就是今天"])
        self.assertFalse(ok)
        self.assertEqual(tr.reason, "和浮汐刚说过的话重复，不再发")
        n = b.send.call_count
        self._deliver(b, G, ["好，私聊你了"], source="owner-agent")
        self._deliver(b, G, ["好，私聊你了"], source="owner-agent")
        self._deliver(b, "wxid_jun", [self.SAID[0]])
        self.assertEqual(b.send.call_count, n + 3, "主人助手的回执、私聊不查重复")
        b.said_log = grouptalk.SaidLog()
        b.said_log.add(G, self.SAID[0], now=time.time() - 61)
        self.assertTrue(self._deliver(b, G, [self.SAID[0]])[0], "60 秒前说的不算")


if __name__ == "__main__":
    unittest.main()
