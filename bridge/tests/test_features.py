"""P1：appmsg 解析、引用 payload、文件传输助手遥控、搜索提速。全部用合成数据。"""

import collections
import os
import tempfile
import unittest
from unittest import mock

import numpy as np

from fuxi_bridge import care, control, fuyu, messages, settings, timing
from fuxi_bridge.allow import AllowList
from fuxi_bridge.app import Bridge
from fuxi_bridge.messages import Message, parse_appmsg
from fuxi_bridge.sender import Sender, section_name, title_crop

SELF = "wxid_self"


def appmsg(inner: str, atype: str, title: str = "") -> str:
    return (f'<?xml version="1.0"?>\n<msg><appmsg appid="" sdkver="0"><title>{title}</title>'
            f"<des></des><type>{atype}</type>{inner}</appmsg><fromusername>x</fromusername></msg>")


class AppMsgTest(unittest.TestCase):
    def test_quote_text(self):
        xml = appmsg("<refermsg><type>1</type><svrid>1</svrid><fromusr>g@chatroom</fromusr>"
                     "<chatusr>wxid_a</chatusr><displayname>小明</displayname>"
                     "<content>明天几点集合</content></refermsg>", "57", "八点吧")
        r = parse_appmsg(xml)
        self.assertEqual(r["kind"], "quote")
        self.assertEqual(r["text"], "八点吧")
        self.assertEqual(r["quote"], {"sender": "wxid_a", "name": "小明", "text": "明天几点集合"})

    def test_quote_of_image_and_nested_share(self):
        img = appmsg("<refermsg><type>3</type><chatusr>wxid_a</chatusr><content>&lt;msg&gt;&lt;img/&gt;"
                     "&lt;/msg&gt;</content></refermsg>", "57", "这是啥")
        self.assertEqual(parse_appmsg(img)["quote"]["text"], "[图片]")
        nested = "&lt;msg&gt;&lt;appmsg&gt;&lt;title&gt;某篇文章&lt;/title&gt;&lt;/appmsg&gt;&lt;/msg&gt;"
        share = appmsg(f"<refermsg><type>49</type><chatusr>wxid_a</chatusr><content>{nested}</content>"
                       "</refermsg>", "57", "看看")
        self.assertEqual(parse_appmsg(share)["quote"]["text"], "[分享] 某篇文章")

    def test_link_file_pat_and_skips(self):
        link = parse_appmsg(appmsg("<url>https://example.com/a</url>", "5", "标题"))
        self.assertEqual(link["kind"], "link")
        self.assertIn("https://example.com/a", link["text"])
        f = parse_appmsg(appmsg("<appattach><totallen>2048</totallen></appattach>", "6", "a.pdf"))
        self.assertEqual(f["text"], "[文件] a.pdf（2 KB）")
        pat = parse_appmsg(appmsg("<patinfo><pattedusername>wxid_self</pattedusername></patinfo>", "62",
                                  '"小明" 拍了拍我'))
        self.assertEqual((pat["kind"], pat["patted"]), ("pat", "wxid_self"))
        self.assertIsNone(parse_appmsg(appmsg("", "2000", "转账")))  # 转账不交给模型
        self.assertIsNone(parse_appmsg("not xml"))
        self.assertIsNone(parse_appmsg("<msg><appmsg><type>5"))      # 截断的 XML

    def test_group_prefix_is_stripped_before_parse(self):
        # poll() 会先剥掉「wxid:\n」前缀；quote 里被引用的文本也可能带前缀
        xml = appmsg("<refermsg><type>1</type><chatusr>wxid_a</chatusr>"
                     "<content>wxid_a:\n原话</content></refermsg>", "57", "回复")
        self.assertEqual(parse_appmsg(xml)["quote"]["text"], "原话")


def msg(**kw) -> Message:
    base = dict(chat="g@chatroom", local_id=1, sort_seq=1, type="text", sender="wxid_a", is_self=False,
                create_time=0, text="", source="", shard="message_0.db")
    return Message(**(base | kw))


def bare_bridge() -> Bridge:
    b = object.__new__(Bridge)
    b.self_wxid = SELF
    b.vision_mode = b.voice_mode = "off"
    b.extra_names = ["鲸鲸"]
    b.names_cache = {"wxid_a": "小明", "g@chatroom": "测试群", SELF: "我"}
    b.reader = mock.Mock(self_names=lambda: [])
    b.cfg = settings.Settings(os.path.join(tempfile.mkdtemp(), "settings.json"), {})
    return b


class MediaTest(unittest.TestCase):
    def test_placeholders(self):
        pm = messages.parse_media
        self.assertEqual(pm("image", '<?xml version="1.0"?><msg><img aeskey="x"/></msg>'), "[图片]")
        self.assertEqual(pm("voice", '<msg><voicemsg voicelength="4600" length="9"/></msg>'), "[语音 5秒]")
        self.assertEqual(pm("voice", "坏数据"), "[语音]")
        self.assertEqual(pm("video", '<msg><videomsg playlength="12"/></msg>'), "[视频 12秒]")
        self.assertEqual(pm("emoji", '<msg><emoji md5="a"/></msg>'), "[动画表情]")
        self.assertEqual(pm("location", '<msg><location x="1" poiname="西湖" label="杭州市西湖区"/></msg>'),
                         "[位置] 西湖 杭州市西湖区")
        self.assertEqual(pm("card", '<?xml version="1.0"?>\n<msg username="wxid_c" nickname="小红"/>'), "[名片] 小红")

    def test_private_chat_sender_prefix(self):
        # 私聊里自己发的图片内容也带「wxid:\n」前缀
        self.assertEqual(messages.parse_media("voice", 'wxid_a:\n<msg><voicemsg voicelength="900"/></msg>'),
                         "[语音 1秒]")

    def test_media_is_accepted(self):
        from fuxi_bridge import app
        for k in ("image", "voice", "emoji"):
            self.assertIn(k, app.ACCEPT_TYPES)


class RevokeTest(unittest.TestCase):
    def setUp(self):
        import hashlib
        import sqlite3
        self.tmp = tempfile.mkdtemp()
        path = os.path.join(self.tmp, "v.db")
        con = sqlite3.connect(path)
        table = "Msg_" + hashlib.md5(b"g@chatroom").hexdigest()
        con.execute(f'CREATE TABLE "{table}" (local_id, local_type, message_content, compress_content)')
        con.executemany(f'INSERT INTO "{table}" VALUES (?,?,?,?)', [
            (1, 1, "还在", None),
            (2, 10000, '<sysmsg type="revokemsg"><revokemsg><content>"小明" 撤回了一条消息</content></revokemsg></sysmsg>', None),
        ])
        con.commit()
        con.close()

        def connect(rel):
            c = sqlite3.connect(path)
            c.row_factory = sqlite3.Row
            return c
        self.reader = object.__new__(messages.MessageReader)
        self.reader.cache = mock.Mock(connect=connect)

    def test_revoked_and_missing_rows(self):
        ms = [msg(local_id=1), msg(local_id=2), msg(local_id=3)]
        self.assertEqual(self.reader.revoked(ms), {ms[1].msg_id, ms[2].msg_id})

    def dispatch(self, revoked_seq):
        b = bare_bridge()
        b.chat_locks = collections.defaultdict(__import__("threading").Lock)
        b.paused = False
        b.reader.revoked = mock.Mock(side_effect=revoked_seq)
        b.kernel = mock.Mock()
        b.kernel.webhook.return_value = {"action": "reply", "bubbles": ["好的"]}
        b.kernel.send_permission.return_value = (True, "")
        b.rate_ok = lambda chat: True
        b.first_delay = lambda text, spent: 0
        b.sent_times = collections.deque()
        b.send = mock.Mock(return_value=mock.Mock(ok=True, t_sent=None))
        tr = timing.Trace(0, 0)
        return b, tr

    def test_revoked_before_kernel_is_dropped(self):
        m1, m2 = msg(local_id=1, text="你好"), msg(local_id=2, text="骂人的话")
        b, tr = self.dispatch([{m2.msg_id}, set()])
        b._dispatch_traced("g@chatroom", [m1, m2], tr)
        self.assertEqual(b.kernel.webhook.call_args[0][0]["text"], "你好")
        b.send.assert_called_once()

    def test_all_revoked_skips_kernel(self):
        m = msg(local_id=1, text="发错了")
        b, tr = self.dispatch([{m.msg_id}])
        b._dispatch_traced("g@chatroom", [m], tr)
        b.kernel.webhook.assert_not_called()

    def test_revoked_while_thinking_cancels_reply(self):
        m = msg(local_id=1, text="发错了")
        b, tr = self.dispatch([set(), {m.msg_id}])
        b._dispatch_traced("g@chatroom", [m], tr)
        b.kernel.webhook.assert_called_once()
        b.send.assert_not_called()


class PayloadTest(unittest.TestCase):
    def test_quote_of_bot_sets_reply_to_bot(self):
        b = bare_bridge()
        m = msg(type="quote", text="真的吗", quote={"sender": SELF, "name": "鲸鲸", "text": "我会飞"})
        p = b._payload("g@chatroom", [m])
        self.assertTrue(p["reply_to_bot"])
        self.assertEqual(p["text"], "真的吗\n（引用 你 的消息：我会飞）")
        self.assertFalse(p["at_me"])

    def test_at_only_counts_own_words(self):
        b = bare_bridge()
        m = msg(type="quote", text="哈哈", quote={"sender": "wxid_b", "name": "小红", "text": "@鲸鲸 你好"})
        p = b._payload("g@chatroom", [m])
        self.assertFalse(p["at_me"])
        self.assertFalse(p["reply_to_bot"])
        self.assertEqual(p["mentioned_names"], [])
        self.assertIn("引用 小红 的消息", p["text"])

    def test_pat_me_is_at_me(self):
        b = bare_bridge()
        p = b._payload("g@chatroom", [msg(type="pat", text="[拍一拍] 小明 拍了拍我", patted=SELF)])
        self.assertTrue(p["at_me"])

    def test_other_at_sets_at_other_and_mentioned_names(self):
        b = bare_bridge()
        b.names_cache["wxid_b"] = "小红"
        m = msg(text="@小红\u2005你看一下", source="<msgsource><atuserlist>wxid_b</atuserlist></msgsource>")
        p = b._payload("g@chatroom", [m])
        self.assertFalse(p["at_me"])
        self.assertTrue(p["at_other"])
        self.assertIn("小红", p["mentioned_names"])

    def test_blind_media_in_group_skips_kernel(self):
        b = bare_bridge()
        b.chat_locks = collections.defaultdict(__import__("threading").Lock)
        b.paused = False
        b.reader.revoked = mock.Mock(return_value=set())
        b.kernel = mock.Mock()
        b.kernel.webhook.return_value = {"action": "ignore"}
        tr = timing.Trace(0, 0)
        # 群里纯 [图片]（未看图）且未 @ → 直接跳过内核，不盲猜
        b._dispatch_traced("g@chatroom", [msg(type="image", text="[图片]")], tr)
        b.kernel.webhook.assert_not_called()
        self.assertIn("纯媒体", tr.reason)
        # 看懂了的图片（带图片内容）→ 正常进内核
        b._dispatch_traced("g@chatroom", [msg(type="image", text="[图片]（图片内容：一只猫）")], timing.Trace(0, 0))
        b.kernel.webhook.assert_called_once()
        # 私聊里的 [图片] → 正常进内核
        b.kernel.webhook.reset_mock()
        b._dispatch_traced("wxid_a", [msg(chat="wxid_a", type="image", text="[图片]")], timing.Trace(0, 0))
        b.kernel.webhook.assert_called_once()
        # 群里图片 + 文字同批 → 正常进内核
        b.kernel.webhook.reset_mock()
        b._dispatch_traced("g@chatroom", [msg(local_id=1, type="image", text="[图片]"), msg(local_id=2, text="看看这个")], timing.Trace(0, 0))
        b.kernel.webhook.assert_called_once()

    def test_split_by_sender_and_at_me_scoped_to_mine(self):
        b = bare_bridge()
        b.names_cache["wxid_b"] = "小红"
        m1 = msg(local_id=1, sender="wxid_a", text="@鲸鲸 怎么贴图", source="<msgsource><atuserlist>wxid_self</atuserlist></msgsource>")
        m2 = msg(local_id=2, sender="wxid_b", text="哈哈哈")
        m3 = msg(local_id=3, sender="wxid_a", text="急用")
        chunks = b._split_by_sender([m1, m2, m3])
        self.assertEqual([[m.local_id for m in c] for c in chunks], [[1, 3], [2]])
        # 即便未拆分，_payload 也不应把前一个人的 @ 错算到最后发言人头上
        p = b._payload("g@chatroom", [m1, m2])
        self.assertFalse(p["at_me"])
        self.assertEqual(p["text"], "哈哈哈")


class ControlTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        b = object.__new__(Bridge)
        b.self_wxid = SELF
        b.halted, b.quiet, b.started = "", "", 0
        b.paused_path = os.path.join(d, "paused")
        b.paused = False
        b.names_cache = {"wxid_a": "小明", "filehelper": "文件传输助手"}
        b.allowlist = AllowList(os.path.join(d, "allow.txt"), "filehelper")
        b.reader = mock.Mock()
        b.reader.find_chats.side_effect = lambda n: (
            [{"username": "wxid_a", "name": "小明", "remark": ""}] if n == "小明"
            else [{"username": "x1", "name": "重名", "remark": ""}, {"username": "x2", "name": "重名", "remark": ""}]
            if n == "重名" else [])
        b.sender = mock.Mock()
        b.sender.open_stats.return_value = {"n": 3, "p50": 1.4, "max": 1.9, "last": 1.2}
        b.problems = lambda: []
        b.latency = timing.LatencyStats()
        b.care_on = False
        b.vision_mode = b.voice_mode = "off"
        b.cfg = settings.Settings(os.path.join(d, "settings.json"), {})
        b.fuyu = fuyu.Fuyu(os.path.join(d, "fuyu"), token="", http=lambda *a: None)
        b.fixflow = mock.Mock()
        b.fixflow.gh.ready = False
        self.b, self.c = b, control.Control(b)

    def test_only_self_in_filehelper(self):
        self.assertTrue(control.is_command(msg(chat="filehelper", is_self=True, text="/状态"), SELF))
        self.assertFalse(control.is_command(msg(chat="filehelper", is_self=False, text="/状态"), SELF))
        self.assertFalse(control.is_command(msg(chat="wxid_a", is_self=True, text="/状态"), SELF))
        self.assertFalse(control.is_command(msg(chat="filehelper", is_self=True, text="/状态栏怎么调"), SELF))
        self.assertFalse(control.is_command(msg(chat="filehelper", is_self=True, text="随便聊"), SELF))

    def test_owner_commands_in_private_and_group(self):
        owners = ["wxid_owner"]
        names = ["浮汐", "fuxi"]
        # 主人在私聊发指令 / 在群里发指令（含英文指令 & 大小写不敏感 & @浮汐 前缀）
        self.assertTrue(control.is_command(msg(chat="wxid_owner", sender="wxid_owner", is_self=False, text="/反馈"), SELF, owners, names))
        self.assertTrue(control.is_command(msg(chat="g@chatroom", sender="wxid_owner", is_self=False, text="/fb FB-1"), SELF, owners, names))
        self.assertTrue(control.is_command(msg(chat="g@chatroom", sender="wxid_owner", is_self=False, text="/FIX 1 mac fg"), SELF, owners, names))
        self.assertTrue(control.is_command(msg(chat="g@chatroom", sender="wxid_owner", is_self=False, text="@浮汐 /issue 1"), SELF, owners, names))
        self.assertEqual(control.extract_command("@浮汐\u2005/issue 1", names), "/issue 1")
        # 非主人群友 / 非主人私聊发指令无效
        self.assertFalse(control.is_command(msg(chat="g@chatroom", sender="wxid_u1", is_self=False, text="/反馈"), SELF, owners, names))
        self.assertFalse(control.is_command(msg(chat="wxid_u1", sender="wxid_u1", is_self=False, text="/状态"), SELF, owners, names))
        # _run_command 哪里发的回哪里
        self.b.control = self.c
        self.b.send = mock.Mock(return_value=mock.Mock(error=""))
        self.b._run_command("/名单", "g@chatroom")
        self.assertEqual(self.b.send.call_args.args[0].chat, "g@chatroom")
        self.b._run_command("/名单", "wxid_owner")
        self.assertEqual(self.b.send.call_args.args[0].chat, "wxid_owner")

    def test_pause_resume_persist(self):
        self.b.halted = "测试熔断"
        self.c.handle("/暂停")
        self.assertTrue(self.b.paused and os.path.exists(self.b.paused_path))
        out = self.c.handle("/恢复")
        self.assertFalse(self.b.paused or os.path.exists(self.b.paused_path))
        self.assertEqual(self.b.halted, "")
        self.assertIn("测试熔断", out)

    def test_allow_deny(self):
        self.assertIn("已允许「小明」", self.c.handle("/允许 小明"))
        self.assertIn("wxid_a", self.b.allowlist.items)
        self.assertIn("已在白名单", self.c.handle("/允许 小明"))
        self.assertIn("匹配到 2 个", self.c.handle("/允许 重名"))
        self.assertIn("没找到", self.c.handle("/允许 不存在"))
        self.assertIn("已禁止", self.c.handle("/禁止 小明"))
        self.assertEqual(self.b.allowlist.items, ["filehelper"])

    def test_status_and_help(self):
        self.assertIn("中位 1.4 秒", self.c.handle("/状态"))
        self.assertIn("/测试", self.c.handle("/帮助"))

    def test_knowledge_faq_commands(self):
        from fuxi_bridge import knowledge as kn
        self.b.knowledge = kn.Knowledge(tempfile.mkdtemp(), "o/r")
        self.assertIn("还没有自定义常见问答", self.c.handle("/资料 问答"))
        self.assertIn("用法：", self.c.handle("/资料 记 没有分隔符"))
        self.assertIn("已记下常见问答 #1", self.c.handle("/资料 记 支持 Linux 吗 | 暂不支持 Linux"))
        self.assertIn("#1 支持 Linux 吗", self.c.handle("/资料 问答"))
        self.assertIn("已删除常见问答 #1", self.c.handle("/资料 删 1"))
        self.assertIn("还没有自定义常见问答", self.c.handle("/资料 问答"))


class CareTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        b = object.__new__(Bridge)
        b.halted, b.paused, b.pending, b.care_on = "", False, {}, True
        b.in_quiet_hours = lambda: False
        b.names_cache = {"wxid_m": "主人"}
        b.allowlist = AllowList(os.path.join(d, "allow.txt"), "wxid_m,filehelper")
        b.reader = mock.Mock()
        b.reader.sessions.return_value = [{"username": "wxid_old", "last_timestamp": 0}]
        b.kernel = mock.Mock()
        b.kernel.config.return_value = {"care": {"quietAfterMinutes": 20}}
        b.kernel.care_due.return_value = {"due": True, "target": {"wxid": "wxid_m"}}
        b.kernel.send_permission.return_value = (True, "")
        b.kernel.care_text.return_value = {"text": "在干啥呢"}
        b.send = mock.Mock(return_value=mock.Mock(ok=True))
        b.sender = mock.Mock()
        b.sender.window_state.return_value = "ok"
        self.b, self.path = b, os.path.join(d, "care.json")
        self.c = care.Care(b, self.path)

    def test_sends_records_and_persists(self):
        self.assertEqual(self.c.tick(), "sent")
        self.assertEqual(self.b.send.call_args[0][0].text, "在干啥呢")
        self.b.kernel.care_sent.assert_called_once()
        self.assertEqual(care.Care(self.b, self.path).sent_today, 1)
        # 第二次把上次时间和今天次数交给内核判断
        self.c.tick()
        last, n, _ = self.b.kernel.care_due.call_args[0]
        self.assertGreater(last, 0)
        self.assertEqual(n, 1)

    def test_active_chats_are_reported_and_rechecked(self):
        now = __import__("time").time()
        self.b.reader.sessions.side_effect = [[{"username": "wxid_x", "last_timestamp": now}],
                                              [{"username": "wxid_m", "last_timestamp": now}]]
        self.assertEqual(self.c.tick(), "生成期间对方来了消息")
        self.assertEqual(self.b.kernel.care_due.call_args[0][2], ["wxid_x"])
        self.b.send.assert_not_called()

    def test_gates(self):
        self.b.kernel.care_due.return_value = {"due": False, "reason": "too_soon", "waitMinutes": 30}
        self.assertEqual(self.c.tick(), "离上次太近（还要 30 分钟）")
        self.b.kernel.care_due.return_value = {"due": True, "target": {"wxid": "wxid_z"}}
        self.assertIn("不在白名单", self.c.tick())
        self.b.paused = True
        self.assertEqual(self.c.tick(), "已暂停")
        self.b.send.assert_not_called()
        self.assertIn("当前不发：已暂停", self.c.brief())

    def test_window_not_ok_skips_without_kernel_or_model(self):
        self.b.sender.window_state.return_value = "login"
        for _ in range(5):
            self.assertEqual(self.c.tick(), "微信待登录")
        self.b.kernel.care_due.assert_not_called()
        self.b.kernel.care_text.assert_not_called()
        self.b.send.assert_not_called()
        self.b.sender.window_state.side_effect = RuntimeError("xdotool 挂了")
        self.assertIn("微信窗口异常", self.c.tick())
        self.b.kernel.care_text.assert_not_called()
        # 恢复登录后照常发
        self.b.sender.window_state.side_effect = None
        self.b.sender.window_state.return_value = "ok"
        self.assertEqual(self.c.tick(), "sent")

    def test_send_failure_backs_off_instead_of_regenerating_every_minute(self):
        self.b.send.return_value = mock.Mock(ok=False, error="找不到微信主窗口，放弃发送")
        self.assertIn("发送失败", self.c.tick())
        for _ in range(10):
            self.assertIn("退避中", self.c.tick())
        self.assertEqual(self.b.kernel.care_text.call_count, 1)
        # 退避到期后再试一次；连续失败退避翻倍
        self.c.retry_at = 0
        self.assertIn("发送失败", self.c.tick())
        self.assertGreater(self.c.retry_at - __import__("time").time(), 1100)
        self.assertEqual(self.b.kernel.care_text.call_count, 2)
        # 当天失败到上限后今天不再试
        self.c.retry_at = 0
        self.c.tick()
        self.c.retry_at = 0
        self.assertIn("明天再试", self.c.tick())
        self.assertEqual(self.b.kernel.care_text.call_count, 3)
        # 手动 /care 不受退避限制
        self.b.send.return_value = mock.Mock(ok=True)
        self.assertEqual(self.c.tick(manual=True), "sent")
        self.assertEqual((self.c.fails, self.c.retry_at), (0, 0.0))

    def test_ignored_care_backs_off_even_when_owner_sends_commands(self):
        """主人天天发 /命令、回卡片，但对搭话本身连着 3 条没接：降到每天最多一条；接了一句就恢复。"""
        import time as _t
        from fuxi_bridge.messages import Message
        now = _t.time()
        self.c.sent_at = [now - 3 * 86400, now - 2 * 86400, now - 3600]
        hist = [
            Message("wxid_m", 1, 1, "text", "wxid_m", False, int(now - 3 * 86400 + 600), "/状态", "", "m0"),
            Message("wxid_m", 2, 2, "text", "wxid_m", False, int(now - 2 * 86400 + 300), "/做 51", "", "m0"),
            Message("wxid_m", 3, 3, "text", "wxid_m", False, int(now - 86400), "合并", "", "m0"),   # 不在任何搭话的半小时内
        ]
        self.b.reader.history.return_value = hist
        self.assertEqual(self.c._ignored_streak("wxid_m"), 3)
        self.assertIn("降到每天最多一条", self.c.tick())
        self.b.kernel.care_text.assert_not_called()
        # 一天后可以再发一条
        self.c.sent_at[-1] = now - 86400 - 60
        self.assertEqual(self.c.tick(), "sent")
        self.assertEqual(len(self.c.sent_at), 4)
        self.assertEqual(care.Care(self.b, self.path).sent_at[-1], self.c.sent_at[-1], "搭话时间要存盘")
        # 接了一句（不是命令）就清零
        hist.append(Message("wxid_m", 4, 4, "text", "wxid_m", False, int(self.c.sent_at[-1] + 120), "刚忙完", "", "m0"))
        self.assertEqual(self.c._ignored_streak("wxid_m"), 0)

    def test_relogin_clears_backoff(self):
        self.b.send.return_value = mock.Mock(ok=False, error="放弃发送")
        self.c.tick()
        self.assertIn("退避中", self.c.tick())
        self.b.sender.window_state.return_value = "login"
        self.assertEqual(self.c.tick(), "微信待登录")
        self.b.sender.window_state.return_value = "ok"
        self.b.send.return_value = mock.Mock(ok=True)
        self.assertEqual(self.c.tick(), "sent")


class StickerTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.d, "stickers", "开心"))
        self.file = os.path.join(self.d, "stickers", "开心", "a.gif")
        open(self.file, "wb").write(b"GIF89a....")
        b = bare_bridge()
        b.kernel_data = self.d
        b.paused, b.halted = False, ""
        b.rate_ok = lambda chat: True
        b.sent_times = collections.deque()
        b.kernel = mock.Mock()
        b.kernel.sticker_claim.return_value = {"id": "s1", "path": "/app/data/stickers/开心/a.gif"}
        b.send = mock.Mock(return_value=mock.Mock(ok=True, verified=True, error="", t_sent=None))
        self.b = b
        self.item = {"id": "s1", "path": "/app/data/stickers/开心/a.gif", "generation": 3, "chatUsername": "wxid_a"}

    def test_path_mapping(self):
        self.assertEqual(self.b._sticker_file("/app/data/stickers/开心/a.gif"), self.file)

    @mock.patch("fuxi_bridge.app.time.sleep")
    def test_send_after_text_and_ack(self, _sleep):
        self.b._send_sticker("wxid_a", self.item, delivered=True)
        self.assertEqual(self.b.send.call_args[0][0].sticker, self.file)
        self.b.kernel.sticker_ack.assert_called_once_with("s1", "confirmed", "")

    def test_cancel_when_text_not_delivered(self):
        self.b._send_sticker("wxid_a", self.item, delivered=False)
        self.b.kernel.sticker_cancel.assert_called_once_with(self.item)
        self.b.kernel.sticker_claim.assert_not_called()
        self.b.send.assert_not_called()

    def test_missing_file_acks_failed(self):
        self.b.kernel.sticker_claim.return_value = {"id": "s1", "path": "/app/data/stickers/开心/none.gif"}
        self.b._send_sticker("wxid_a", self.item, delivered=True)
        self.assertEqual(self.b.kernel.sticker_ack.call_args[0][1], "failed")
        self.b.send.assert_not_called()

    @mock.patch("fuxi_bridge.app.time.sleep")
    def test_dispatch_text_failure_cancels_sticker(self, _sleep):
        b = self.b
        b.chat_locks = collections.defaultdict(__import__("threading").Lock)
        b.reader.revoked = mock.Mock(return_value=set())
        b.kernel.webhook.return_value = {"action": "reply", "bubbles": ["好", "的"], "sticker": self.item}
        b.kernel.send_permission.return_value = (True, "")
        b.first_delay = lambda t, s: 0
        b.typing_delay = lambda t: 0
        b.send = mock.Mock(return_value=mock.Mock(ok=False, error="放弃发送", t_sent=None))
        b._dispatch_traced("wxid_a", [msg(chat="wxid_a", text="hi")], timing.Trace(0, 0))
        self.assertEqual(b.send.call_count, 1)          # 第一个气泡失败，后面的不再发
        b.kernel.sticker_cancel.assert_called_once()

    def test_own_sticker_echo_is_ignored_in_filehelper(self):
        import time as _t
        b = self.b
        b.in_quiet_hours = lambda: False
        b.allowlist = AllowList(os.path.join(self.d, "allow.txt"), "filehelper")
        b.sent_hashes, b.reply_self, b.stale = collections.deque(), True, 120
        now = int(_t.time())
        b.media_sent = {"filehelper": now}
        echo = msg(chat="filehelper", sender=SELF, is_self=True, type="emoji", text="[动画表情]", create_time=now)
        self.assertFalse(b._accept(echo))
        later = msg(chat="filehelper", sender=SELF, is_self=True, type="emoji", text="[动画表情]", create_time=now + 60)
        self.assertTrue(b._accept(later))

    def test_save_helpers(self):
        self.assertEqual(control.sticker_ext(b"GIF89a..."), ".gif")
        self.assertEqual(control.sticker_ext(b"\x89PNG\r\n\x1a\nxx"), ".png")
        self.assertEqual(control.sticker_ext(b"<html>"), "")
        xml = '<msg><emoji md5="a" cdnurl="http://x/y?m=1&amp;f=2"/></msg>'
        self.assertEqual(messages.emoji_url(xml), "http://x/y?m=1&f=2")
        self.assertEqual(messages.emoji_url('<msg><emoji md5="a" len="9"/></msg>'), "")


def _pb(field: int, data: bytes) -> bytes:
    assert len(data) < 128
    return bytes([(field << 3) | 2, len(data)]) + data


class MentionTest(unittest.TestCase):
    def test_room_members(self):
        buf = (_pb(1, _pb(1, b"wxid_a") + b"\x18\x01")
               + _pb(1, _pb(1, b"wxid_b") + _pb(2, "小红在此".encode()) + b"\x18\x11"))
        self.assertEqual(messages._room_members(buf), [{1: "wxid_a"}, {1: "wxid_b", 2: "小红在此"}])
        self.assertEqual(messages._room_members(b"\x0a\x50abc"), [])   # 截断的数据不炸

    def test_popup_box(self):
        from fuxi_bridge.sender import popup_box
        h, w = 1280, 1712
        before = np.full((h, w, 3), 240, np.uint8)
        after = before.copy()
        after[925:998, 563:897] = 200          # 贴着输入框上沿的一行弹窗
        self.assertEqual(popup_box(before, after), (563, 925, 897, 998))
        after2 = before.copy()
        after2[300:500, 700:1600] = 100        # 聊天区来了新消息：太宽、离输入框太远
        self.assertIsNone(popup_box(before, after2))
        self.assertIsNone(popup_box(before, before.copy()))

    def bridge(self):
        b = bare_bridge()
        b.reader.member_name = lambda room, wxid: {"wxid_a": "小明同学"}.get(wxid, "")
        return b

    def test_mention_name_resolution(self):
        b = self.bridge()
        batch = [msg(sender="wxid_a", text="你好")]
        self.assertEqual(b._mention_name("g@chatroom", batch, "小明"), "小明同学")     # 内核用的是备注名
        self.assertEqual(b._mention_name("g@chatroom", batch, "小明同"), "小明同学")   # 被空格截断的前缀
        self.assertEqual(b._mention_name("g@chatroom", batch, "路人"), "路人")

    @mock.patch("fuxi_bridge.app.time.sleep")
    def test_dispatch_strips_text_at_and_uses_real_at(self, _sleep):
        b = self.bridge()
        b.chat_locks = collections.defaultdict(__import__("threading").Lock)
        b.paused = False
        b.reader.revoked = mock.Mock(return_value=set())
        b.kernel = mock.Mock()
        b.kernel.webhook.return_value = {"action": "reply", "bubbles": ["@小明 别闹了", "真的"], "mention": "小明"}
        b.kernel.send_permission.return_value = (True, "")
        b.rate_ok = lambda chat: True
        b.first_delay = lambda t, s: 0
        b.typing_delay = lambda t: 0
        b.sent_times = collections.deque()
        b.send = mock.Mock(return_value=mock.Mock(ok=True, t_sent=None))
        b._dispatch_traced("g@chatroom", [msg(sender="wxid_a", text="哈哈")], timing.Trace(0, 0))
        first, second = (c[0][0] for c in b.send.call_args_list)
        self.assertEqual((first.text, first.at), ("别闹了", "小明同学"))
        self.assertEqual((second.text, second.at), ("真的", ""))

    def test_verify_accepts_real_at(self):
        b = bare_bridge()
        b.reader.self_sent_since = lambda chat, t0: [("text", "@小明同学\u2005别闹了")]
        job = __import__("fuxi_bridge.app", fromlist=["SendJob"]).SendJob(chat="g@chatroom", text="别闹了", at="小明同学")
        self.assertTrue(b._verify(job, 0, wait=0.5))


class SpeedTest(unittest.TestCase):
    def test_section_name_tolerates_icon_noise(self):
        names = Sender.SECTIONS_ALL
        self.assertEqual(section_name("君群聊", names), "群聊")            # 线上实测的误识别
        self.assertEqual(section_name("聊天记录", names), "聊天记录")
        self.assertEqual(section_name("六搜索网络结果膚", names), "搜索网络结果")
        self.assertEqual(section_name("功能", names), "功能")
        self.assertEqual(section_name("浮屿用户交流群", names), "")        # 结果行不是分区标题
        self.assertEqual(section_name("某某群聊天群", names), "")          # 分区名不在开头附近

    def test_title_crop_drops_right_icons(self):
        img = np.full((70, 790, 3), 245, np.uint8)
        img[20:45, 25:190] = 30      # 标题文字
        img[25:40, 700:730] = 60     # 右侧图标
        c = title_crop(img)
        self.assertEqual(c.shape, (25 + 16, 165 + 16, 3))
        self.assertIsNone(title_crop(np.full((70, 790, 3), 245, np.uint8)))

    def _sender_with_frames(self, frames, section="功能"):
        s = object.__new__(Sender)
        seq = iter(frames)
        s._capture = lambda w: mock.Mock(search_state=lambda: next(seq))
        s._section_of = lambda shot, y: section(y) if callable(section) else section
        return s

    def _run_wait(self, s):
        with mock.patch("fuxi_bridge.sender.time.sleep", lambda x: None):
            clock = iter(i * 0.1 for i in range(1000))
            with mock.patch("fuxi_bridge.sender.time.monotonic", lambda: next(clock)):
                return s._wait_results("w", max_wait=3)

    ROW_A = {"y0": 257, "y1": 284}
    ROW_B = {"y0": 431, "y1": 458}

    def test_wait_results_waits_for_stable_frames(self):
        partial = ((335, (1,)), [self.ROW_A])
        full_ambiguous = ((1079, (1, 2)), [self.ROW_A, self.ROW_B])
        s = self._sender_with_frames([partial, partial] + [full_ambiguous] * 200)
        # 前两帧相同但还没到 RESULT_MIN，不能采信那个「唯一匹配」
        self.assertIsNone(self._run_wait(s))

    def test_wait_results_returns_when_stable(self):
        s = self._sender_with_frames([((1079, (1, 2)), [self.ROW_A])] * 50)
        self.assertEqual(self._run_wait(s), (400, 270))

    def test_chat_record_section_is_ignored(self):
        frames = [((1079, (1, 2)), [self.ROW_A, self.ROW_B])] * 50
        s = self._sender_with_frames(frames, section=lambda y: "功能" if y < 400 else "聊天记录")
        self.assertEqual(self._run_wait(s), (400, 270))
        s = self._sender_with_frames(frames, section=lambda y: "联系人" if y < 400 else "群聊")
        self.assertIsNone(self._run_wait(s))          # 两个可点击分区都有 → 不唯一
        s = self._sender_with_frames([((1079, (1,)), [self.ROW_A])] * 50, section="")
        self.assertIsNone(self._run_wait(s))          # 认不出分区 → 不点

    def test_open_errors_abort_instead_of_halt(self):
        from fuxi_bridge.sender import SendError
        s = object.__new__(Sender)
        s.open_chat = mock.Mock(side_effect=SendError("xwd 截图失败：BadMatch"))
        with self.assertRaises(SendError) as cm:
            s._open_or_abort("某群")
        self.assertIn("放弃发送", str(cm.exception))   # 桥接据此只放弃这一条，不熔断

    def test_open_stats(self):
        s = object.__new__(Sender)
        s.open_times = collections.deque([(0, 1.0, "搜索"), (0, 2.0, "搜索"), (0, 0.1, "已在会话")])
        self.assertEqual(s.open_stats(), {"n": 2, "p50": 2.0, "max": 2.0, "last": 0.1})


class SendRetryTest(unittest.TestCase):
    def _bridge(self, send_effects, verified=True):
        from fuxi_bridge.app import SendJob
        b = object.__new__(Bridge)
        b.halted, b.last_abort, b.last_send_ok = "", None, True
        b.sent_hashes = collections.deque(maxlen=10)
        b.names_cache = {"g@chatroom": "测试群"}
        b.sender = mock.Mock(last_open=0.0)
        b.sender.human_idle.return_value = None
        b.cfg = mock.Mock()
        b.cfg.get.side_effect = {"human_quiet_s": 8, "human_max_wait_s": 120}.get
        b.sender.send_text.side_effect = send_effects
        b._verify = lambda job, t0: verified
        b.RETRY_DELAY = 0
        return b, SendJob(chat="g@chatroom", text="你好")

    def _run(self, b, job):
        # 队列取完这一条后抛 StopIteration 结束 worker 的死循环
        b.sendq = mock.Mock()
        b.sendq.get.side_effect = [job, StopIteration]
        with mock.patch("fuxi_bridge.app.time.sleep", lambda x: None):
            with self.assertRaises(StopIteration):
                b._send_worker()

    def test_abort_is_retried_once_without_halt(self):
        from fuxi_bridge.sender import SendError
        b, job = self._bridge([SendError("xwd 截图失败，放弃发送"), None])
        self._run(b, job)
        self.assertTrue(job.ok and job.verified)
        self.assertEqual((job.error, b.halted), ("", ""))
        self.assertEqual(b.sender.send_text.call_count, 2)

    def test_error_after_enter_halts_and_is_not_retried(self):
        from fuxi_bridge.sender import SendError
        b, job = self._bridge([SendError("xdotool 失败"), None])
        self._run(b, job)
        self.assertTrue(b.halted)
        self.assertEqual(b.sender.send_text.call_count, 1)

    def test_verify_ignores_whitespace(self):
        from fuxi_bridge.app import _squash
        self.assertEqual(_squash("你好 \n 世界\u2005"), _squash("你好世界"))


class TimingTest(unittest.TestCase):
    def test_first_delay_subtracts_model_time(self):
        text = "x" * 30                                     # 打字约 5.8~6.6 秒
        self.assertLessEqual(Bridge.first_delay(text, 10), 0.8)
        self.assertGreaterEqual(Bridge.first_delay(text, 10), 0.3)
        d = Bridge.first_delay(text, 2)
        self.assertTrue(3.8 <= d <= 4.6, d)

    def test_trace_and_stats(self):
        t = timing.Trace(msg_time=100.0, seen=100.6)
        t.add("settle", 1.5)
        t.add("kernel", 4.0)
        for i in range(2):
            t.add("typing", 2.0)
            t.add("open", 1.4 if i == 0 else 0.1)
            t.add("paste", 0.4)
            t.add("verify", 1.0)
        t.bubble_sent(110.0)
        t.bubble_sent(115.0)
        r = t.result()
        self.assertEqual((r["first"], r["total"], r["bubbles"], r["discover"]), (10.0, 15.0, 2, 0.6))
        self.assertIn("首条 10.0s", t.summary())
        st = timing.LatencyStats()
        st.add(r)
        st.add(timing.Trace(0, 0).result())   # 没发出的不计
        s = st.summary()
        self.assertEqual((s["n"], s["first"], s["typing"], s["verify"]), (1, 10.0, 2.0, 1.0))
        self.assertIn("首条中位 10.0 秒", st.brief())


if __name__ == "__main__":
    unittest.main()


class HumanWaitTest(unittest.TestCase):
    """有人在网页版微信里操作时，发送先等他停手。"""

    def _bridge(self, idles, quiet=8, max_wait=120):
        from fuxi_bridge.app import SendJob
        b = object.__new__(Bridge)
        b.names_cache = {"wxid_a": "阿青"}
        b.last_abort = None
        b.sender = mock.Mock()
        b.sender.human_idle.side_effect = idles
        b.cfg = mock.Mock()
        b.cfg.get.side_effect = {"human_quiet_s": quiet, "human_max_wait_s": max_wait}.get
        return b, SendJob(chat="wxid_a", text="你好")

    def test_waits_until_quiet(self):
        b, job = self._bridge([2.0, 5.0, 9.0])
        now = [0.0]
        with mock.patch("fuxi_bridge.app.time.monotonic", lambda: now[0]), \
             mock.patch("fuxi_bridge.app.time.sleep", lambda s: now.__setitem__(0, now[0] + s)):
            self.assertTrue(b._wait_for_human(job))
        self.assertEqual(b.sender.human_idle.call_count, 3)

    def test_nobody_or_off_sends_at_once(self):
        b, job = self._bridge([None])
        self.assertTrue(b._wait_for_human(job))
        b, job = self._bridge([0.1], quiet=0)
        self.assertTrue(b._wait_for_human(job))
        b.sender.human_idle.assert_not_called()

    def test_gives_up_after_max_wait(self):
        b, job = self._bridge(lambda: 1.0, max_wait=30)
        now = [0.0]
        with mock.patch("fuxi_bridge.app.time.monotonic", lambda: now[0]), \
             mock.patch("fuxi_bridge.app.time.sleep", lambda s: now.__setitem__(0, now[0] + s)):
            self.assertFalse(b._wait_for_human(job))
        self.assertIn("有人在用微信", job.error)
        self.assertNotIn("放弃发送", job.error)        # 不走「放弃后重试一次」

    def test_bot_own_input_is_not_human(self):
        from fuxi_bridge import sender as sender_mod
        s = object.__new__(sender_mod.Sender)
        s.display = ":1"
        with mock.patch.object(sender_mod.time, "monotonic", lambda: 100.0):
            s.last_input = 97.0
            with mock.patch.object(sender_mod, "x_idle_seconds", lambda d: 3.0):
                self.assertIsNone(s.human_idle())          # 空闲时间是 bot 自己的操作清零的
            with mock.patch.object(sender_mod, "x_idle_seconds", lambda d: 1.0):
                self.assertEqual(s.human_idle(), 1.0)      # bot 之后又有人动过
            with mock.patch.object(sender_mod, "x_idle_seconds", lambda d: None):
                self.assertIsNone(s.human_idle())          # 查不到就当没人


class SourceAskTest(unittest.TestCase):
    """AGPL：有人问 bot 的源码时直接回仓库地址。"""

    def _bridge(self, url="https://example.invalid/repo"):
        b = object.__new__(Bridge)
        b.cfg = mock.Mock()
        b.cfg.get.side_effect = {"source_url": url}.get
        return b

    def _p(self, text, group=False, at=False):
        return {"chat_type": "group" if group else "private", "text": text, "at_me": at,
                "reply_to_bot": False, "self_names": ["浮汐"]}

    def test_asks(self):
        b = self._bridge()
        self.assertTrue(b._source_asked(self._p("你的源码在哪")))
        self.assertTrue(b._source_asked(self._p("@浮汐 你开源吗", group=True, at=True)))
        self.assertFalse(b._source_asked(self._p("你开源吗", group=True)))              # 群里没叫 bot
        self.assertFalse(b._source_asked(self._p("@浮汐 浮屿开源吗", group=True, at=True)))   # 问的是浮屿
        self.assertFalse(b._source_asked(self._p("今天吃什么")))
        self.assertFalse(self._bridge("")._source_asked(self._p("源码呢")))              # 关掉了
