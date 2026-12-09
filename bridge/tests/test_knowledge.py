"""产品助手：挑文件、切段、检索阈值、增量同步、群里被 @ 时附资料或转人工。合成数据。"""

import collections
import json
import os
import tempfile
import time
import unittest
from unittest import mock

from fuxi_bridge import events
from fuxi_bridge import knowledge as kn
from fuxi_bridge import settings

FEATURE = """# 截图

浮屿内置的区域截图：冻结屏幕、选区或选中窗口、标注，然后复制、保存、贴到屏幕上。

## 贴图

按 F3 把截图贴到屏幕上，贴图可以拖动、缩放、旋转，双击关闭。
"""

RELEASE = """## 关于这个版本

**下载**：[Windows](https://x/a.exe)。安装包没有代码签名，Windows SmartScreen 提示"未知发布者"时，点「更多信息 → 仍要运行」。

## 更新内容

### 剪贴板

- **剪贴板管理视图**：可以多选、一次删掉多条。历史条数上限从 200 提到 500。
- **收藏网页链接**：复制网址后岛上弹出「已复制链接」卡片。

## What's New

- **Clipboard manager**: multi-select.
"""


class PickChunkTest(unittest.TestCase):
    def test_pick(self):
        paths = ["README.md", "docs/privacy.md", "docs/features/screenshot.md", "docs/features/sub/x.md", "src/a.ts",
                 "docs/releases/v0.3.8.md", "docs/releases/v0.3.9-beta.1.md", "docs/releases/v0.3.9.md",
                 "docs/releases/v0.3.10-beta.1.md", "docs/releases/README.md"]
        got = kn.pick(paths)
        self.assertEqual(got[:3], ["README.md", "docs/privacy.md", "docs/features/screenshot.md"])
        # 正式版全要；测试版只要比最新正式版新的
        self.assertEqual(got[3:], ["docs/releases/v0.3.10-beta.1.md", "docs/releases/v0.3.9.md", "docs/releases/v0.3.8.md"])

    def test_feature_sections(self):
        cs = kn.chunk_file("docs/features/screenshot.md", FEATURE)
        self.assertEqual([c.title for c in cs], ["截图", "截图 › 贴图"])

    def test_release_items_and_about(self):
        cs = kn.chunk_file("docs/releases/v0.3.9.md", RELEASE)
        self.assertEqual([c.title for c in cs], ["v0.3.9 · 剪贴板 · 剪贴板管理视图", "v0.3.9 · 剪贴板 · 收藏网页链接"])
        self.assertNotIn("Clipboard", "".join(c.text for c in cs))       # 英文段不要
        about = kn.chunk_file("docs/releases/v0.3.9.md", RELEASE, about=True)
        self.assertEqual(about[-1].title, "v0.3.9 下载、安装和升级")
        self.assertIn("未知发布者", about[-1].text)
        self.assertEqual(kn.latest_stable(["docs/releases/v0.3.9.md", "docs/releases/v0.3.10-beta.1.md",
                                           "docs/releases/v0.3.8.md"]), "docs/releases/v0.3.9.md")


class SearchTest(unittest.TestCase):
    def setUp(self):
        k = object.__new__(kn.Knowledge)
        chunks = kn.chunk_file("docs/features/screenshot.md", FEATURE) + kn.chunk_file("docs/releases/v0.3.9.md", RELEASE, True)
        filler = [kn.Chunk("x", f"其他功能{i}", f"待办事项第{i}条，日历提醒会议，音乐歌词同步，翻译窗口快捷键") for i in range(30)]
        k.index = kn.Index(chunks + filler)
        self.k = k

    def test_relevant_and_irrelevant(self):
        self.assertEqual(self.k.search("截图怎么贴到屏幕上")[0].title, "截图 › 贴图")
        self.assertIn("未知发布者", self.k.search("Windows 提示未知发布者怎么办")[0].text)
        self.assertEqual(self.k.search("今天晚上吃什么"), [])
        self.assertEqual(self.k.search("你好"), [])

    def test_synonym_and_per_candidate_coverage(self):
        k = object.__new__(kn.Knowledge)
        mac_doc = kn.Chunk(
            "docs/features/macos-install.md",
            "在 Mac 上安装浮屿 › 第一次打开",
            "系统会提示无法验证这个应用，点完成，去系统设置里点仍要打开，或者执行 xattr -dr com.apple.quarantine /Applications/Fuyu.app",
        )
        # 故意放一篇只匹配了「Mac」的低覆盖文档，检验不会一票否决后面的真正命中
        noisy = kn.Chunk("docs/features/other.md", "Mac 权限", "在 Mac 上需要开几个权限")
        filler = [kn.Chunk("x", f"其他功能{i}", f"待办事项第{i}条，日历提醒会议，音乐歌词同步") for i in range(30)]
        k.index = kn.Index([mac_doc, noisy] + filler)
        hits = k.search("Mac 提示已损坏打不开怎么办")
        self.assertTrue(hits)
        self.assertEqual(hits[0].title, mac_doc.title)

    def test_empty_heading_and_faq_pick(self):
        cs = kn.chunk_file("docs/features/a.md", "# 总标题\n\n## ![img](x.png)\n\n正文内容需要超过二十个字符才能通过切段函数的最小长度门槛")
        self.assertEqual(cs[0].title, "总标题")
        self.assertIn("docs/faq.md", kn.pick(["README.md", "docs/faq.md"]))

    def test_local_faq_crud_and_search(self):
        root = tempfile.mkdtemp()
        k = kn.Knowledge(root, "o/r")
        self.assertEqual(k.faq_list(), [])
        items = k.faq_save("支持 Linux 吗", "目前只支持 Windows 10/11 和 macOS 15+（Apple Silicon），暂不支持 Linux。")
        self.assertEqual(len(items), 1)
        fid = items[0]["id"]
        # 重启后仍在索引里，且能被搜到
        k2 = kn.Knowledge(root, "o/r")
        k2.floor = 1.0
        self.assertEqual(k2.search("支持 Linux 吗")[0].source, "local/faq")
        # 修改与删除
        items = k2.faq_save("支持 Linux 系统吗", "暂不支持 Linux，支持 Win 和 Mac。", fid=fid)
        self.assertEqual(items[0]["q"], "支持 Linux 系统吗")
        self.assertEqual(k2.faq_delete(fid), [])
        with self.assertRaises(ValueError):
            k2.faq_delete(fid)

    def test_is_question(self):
        self.assertTrue(kn.is_question("这个能关掉吗"))
        self.assertTrue(kn.is_question("怎么设置"))
        self.assertFalse(kn.is_question("哈哈哈哈"))


class SyncTest(unittest.TestCase):
    def test_incremental(self):
        root = tempfile.mkdtemp()
        k = kn.Knowledge(root, "o/r")
        listing = {"": [{"path": "README.md", "type": "file", "sha": "r1"}, {"path": "docs", "type": "dir", "sha": "d"}],
                   "docs": [{"path": "docs/privacy.md", "type": "file", "sha": "p1"}],
                   "docs/features": [{"path": "docs/features/screenshot.md", "type": "file", "sha": "a"}],
                   "docs/releases": []}
        calls = []

        def get(url, raw=False, timeout=30):
            calls.append(url)
            if raw:
                return FEATURE.encode()
            d = url.split("/contents/", 1)[1]
            return json.dumps(listing[d]).encode()
        k._get = get
        self.assertIn("3 个文件（新下载 3 个）", k.sync())
        self.assertEqual(len(calls), 4 + 3)
        self.assertIn("api.github.com/repos/o/r/git/blobs/a", calls[-1])
        calls.clear()
        k.sync()
        self.assertEqual(len(calls), 4)                     # sha 没变不再下载
        listing["docs/features"][0]["sha"] = "b"
        calls.clear()
        k.sync()
        self.assertEqual(len(calls), 5)                     # 只下变了的那个
        self.assertIn("docs__features__screenshot.md@b", os.listdir(os.path.join(root, "files")))
        self.assertNotIn("docs__features__screenshot.md@a", os.listdir(os.path.join(root, "files")))
        k2 = kn.Knowledge(root, "o/r")                      # 重启后从磁盘重建
        self.assertEqual(len(k2.index.chunks), len(k.index.chunks))
        for d in listing:
            listing[d] = []
        with self.assertRaises(RuntimeError):
            k.sync()
        self.assertIn("没找到文档", k.meta["error"])


def assist_bridge():
    from fuxi_bridge.app import Bridge
    b = object.__new__(Bridge)
    b.cfg = settings.Settings(os.path.join(tempfile.mkdtemp(), "s.json"), {})
    b.cfg.set("assistant_groups", "浮屿用户群")
    b.cfg.set("owner_notify_hours", "")
    b.names_cache = {"g@chatroom": "浮屿用户群", "h@chatroom": "别的群"}
    k = object.__new__(kn.Knowledge)
    k.index = kn.Index(kn.chunk_file("docs/features/screenshot.md", FEATURE)
                       + [kn.Chunk("x", f"其他{i}", f"待办日历音乐歌词翻译第{i}条") for i in range(30)])
    k.floor = 3.0          # 合成语料小、idf 低，分数比真实文档低
    b.knowledge = k
    b.fuyu = mock.Mock(latest=mock.Mock(return_value=None), find=mock.Mock(return_value=[]),
                       version_brief=mock.Mock(return_value="还没有同步到浮屿的版本信息"))
    b.kernel = mock.Mock()
    b.kernel.complete.side_effect = lambda system, text, n: "1" if "贴" in text.split("资料：")[0] else "0"
    b.handoffs = collections.deque(maxlen=50)
    b.events = events.Events()
    b.send = mock.Mock(return_value=mock.Mock(ok=True))
    return b


def payload(text, at=True, name="小明"):
    return {"text": text, "at_me": at, "reply_to_bot": False, "self_names": ["浮汐"], "senderName": name}


class AssistTest(unittest.TestCase):
    def test_attaches_knowledge(self):
        b = assist_bridge()
        p = payload("@浮汐 截图怎么贴到屏幕上")
        b._assist("g@chatroom", p)
        self.assertEqual(p["text"], "@浮汐 截图怎么贴到屏幕上")   # 原文保持干净，绝不污染历史
        self.assertIn("【截图 › 贴图】", p.get("fuxi_context", ""))
        self.assertIn("以下是浮屿的说明资料", p.get("fuxi_context", ""))
        self.assertTrue(p.get("fuxi_thinking"))

    def test_non_assistant_group_ignored(self):
        b = assist_bridge()
        p = payload("@浮汐 截图怎么贴")
        before = p["text"]
        b._assist("h@chatroom", p)
        self.assertEqual(p["text"], before)
        self.assertFalse(p.get("fuxi_context"))

    def test_proactive_qa_wakes_and_attaches_when_answerable(self):
        b = assist_bridge()
        p = payload("截图怎么贴到屏幕上", at=False)
        with mock.patch("fuxi_bridge.assist.random.random", return_value=0.0):
            b._assist("g@chatroom", p)
        self.assertTrue(p["at_me"])
        self.assertEqual(p["text"], "截图怎么贴到屏幕上")
        self.assertIn("【截图 › 贴图】", p.get("fuxi_context", ""))
        self.assertIn("没直接 @ 你", p.get("fuxi_context", ""))
        b.send.assert_not_called()                                    # 主动答疑不转人工

    def test_proactive_qa_stays_silent_when_unanswerable(self):
        b = assist_bridge()
        # 没提浮屿/浮汐且资料查不到：保持静默，避免误答第三方软件
        p = payload("Pulse 能导出到 Notion 吗", at=False)
        before = p["text"]
        with mock.patch("fuxi_bridge.assist.random.random", return_value=0.0):
            b._assist("g@chatroom", p)
        self.assertFalse(p["at_me"])
        self.assertEqual(p["text"], before)
        b.send.assert_not_called()

        # 明确提到浮屿/fuyu/浮汐/fuxi：即使没被 @ 且资料查不到，也要主动回应并走 fuyu_topic
        p2 = {**payload("浮屿能导出到 Notion 吗", at=False), "msg_id": "g:m0:2"}
        with mock.patch("fuxi_bridge.assist.random.random", return_value=0.0):
            b._assist("g@chatroom", p2)
        self.assertTrue(p2["at_me"])
        self.assertEqual(b._turn_kind(p2), "fuyu_topic")

    def test_proactive_explicit_fuyu_fuxi_bypasses_budget_and_triage_ignore(self):
        b = assist_bridge()
        b._talk_budget_ok = mock.Mock(return_value=False)
        b.kernel.complete.return_value = '{"action":"ignore","query":"","reason":"闲聊"}'
        for text in ("fuyu 这次更新手感真不错", "fuxi 最近好像聪明了不少", "浮屿有快捷键吗"):
            p = {**payload(text, at=False), "msg_id": f"g:m0:{hash(text)}"}
            b._assist("g@chatroom", p)
            self.assertTrue(p["at_me"], f"未 @ 但明确提 fuyu/fuxi 应该回复: {text}")
            self.assertEqual(b._turn_kind(p), "fuyu_topic")
            # unprompted_guard 不应吞掉明确提及浮屿/浮汐的诚实回复
            resp = {"action": "reply", "bubbles": ["这个我手头没资料，已经记进反馈会自动排进处理"]}
            self.assertIs(b._guard_unsolicited("g@chatroom", p, resp), resp)

    def test_proactive_colloquial_feedback_and_distinct_senders(self):
        b = assist_bridge()
        b.masters = ["wxid_owner"]
        b.names_cache["wxid_owner"] = "煜哥"
        # 口语化通知反馈（如「有个问题…能不能悬停多一会…框口太小…缩回来了」）在规则兜底/补回流里也能命中
        p1 = {**payload("卧槽 有个问题忍了很久了 收到通知能不能悬停多一会 鼠标放上去框口太小 还没仔细看就缩回来了", at=False),
              "sender_id": "wxid_u1", "_boot_catchup": True}
        with mock.patch("threading.Thread"), mock.patch("fuxi_bridge.assist.time.monotonic", return_value=1000.0):
            b._assist("g@chatroom", p1)
        self.assertTrue(p1["at_me"])
        # 30 秒后另一位群友报不同问题，不应被 120s 全群冷却误拦
        p2 = {**payload("这里也有个问题，窗口拖动卡顿", at=False), "sender_id": "wxid_u2"}
        with mock.patch("threading.Thread"), mock.patch("fuxi_bridge.assist.time.monotonic", return_value=1030.0):
            b._assist("g@chatroom", p2)
        self.assertTrue(p2["at_me"])

    def test_proactive_skips_when_talking_to_others(self):
        b = assist_bridge()
        for extra in ({"at_other": True}, {"reply_to_user_id": "wxid_b"}, {"mentioned_names": ["小红"]}):
            p = {**payload("截图怎么贴到屏幕上", at=False), **extra}
            before = p["text"]
            with mock.patch("fuxi_bridge.assist.random.random", return_value=0.0):
                b._assist("g@chatroom", p)
            self.assertFalse(p["at_me"])
            self.assertEqual(p["text"], before)

    def test_proactive_fuyu_chat_respects_probability_and_cooldown(self):
        b = assist_bridge()
        b.cfg.set("fuyu_chat_pct", 20)
        b.cfg.set("fuyu_chat_cooldown", 240)
        # 非浮屿闲聊：完全不动，交给内核走 3%
        p0 = payload("今天中午吃什么好呢", at=False)
        with mock.patch("fuxi_bridge.assist.random.random", return_value=0.0):
            b._assist("g@chatroom", p0)
        self.assertFalse(p0["at_me"])

        # 概率未命中（0.5 >= 0.20）
        p1 = payload("浮屿这次更新真好用", at=False)
        with mock.patch("fuxi_bridge.assist.random.random", return_value=0.5), \
             mock.patch("fuxi_bridge.assist.time.monotonic", return_value=1000.0):
            b._assist("g@chatroom", p1)
        self.assertFalse(p1["at_me"])

        # 概率命中（0.1 < 0.20）→ 唤醒并记录冷却
        p2 = payload("浮屿这次更新真好用", at=False)
        with mock.patch("fuxi_bridge.assist.random.random", return_value=0.1), \
             mock.patch("fuxi_bridge.assist.time.monotonic", return_value=1000.0):
            b._assist("g@chatroom", p2)
        self.assertTrue(p2["at_me"])
        self.assertIn("在聊浮屿", p2.get("fuxi_context", ""))

        # 冷却期内（+60s < 240s）不再主动插话
        p3 = payload("浮屿的灵动岛很丝滑", at=False)
        with mock.patch("fuxi_bridge.assist.random.random", return_value=0.0), \
             mock.patch("fuxi_bridge.assist.time.monotonic", return_value=1060.0):
            b._assist("g@chatroom", p3)
        self.assertFalse(p3["at_me"])

        # 冷却过后（+300s >= 240s）再次允许
        p4 = payload("浮屿的灵动岛很丝滑", at=False)
        with mock.patch("fuxi_bridge.assist.random.random", return_value=0.0), \
             mock.patch("fuxi_bridge.assist.time.monotonic", return_value=1300.0):
            b._assist("g@chatroom", p4)
        self.assertTrue(p4["at_me"])

    def test_proactive_generic_version_word_without_fuyu_ignored(self):
        b = assist_bridge()
        b.fuyu.latest.return_value = {"tag_name": "v0.3.13"}
        b.fuyu.version_brief.return_value = "浮屿最新正式版 v0.3.13"
        # 未 @ 且没提浮屿，泛泛说「微信更新了吗」不应误判为浮屿版本提问
        p = payload("微信最新版本是多少？", at=False)
        with mock.patch("fuxi_bridge.assist.random.random", return_value=0.0):
            b._assist("g@chatroom", p)
        self.assertFalse(p["at_me"])
        # 提了浮屿就触发
        p2 = payload("浮屿最新版本是多少？", at=False)
        with mock.patch("fuxi_bridge.assist.random.random", return_value=0.0):
            b._assist("g@chatroom", p2)
        self.assertTrue(p2["at_me"])
        self.assertIn("v0.3.13", p2.get("fuxi_context", ""))

    def test_proactive_respects_dismiss_silence(self):
        b = assist_bridge()
        b.masters = ["wxid_m"]
        with mock.patch("fuxi_bridge.assist.time.monotonic", return_value=1000.0):
            b._assist("g@chatroom", {**payload("@浮汐 闭嘴", at=True), "sender_id": "wxid_m"})
        # 静默期内（+60s < 600s）未 @ 的浮屿提问/闲聊都不会主动触发
        p = payload("截图怎么贴到屏幕上", at=False)
        with mock.patch("fuxi_bridge.assist.random.random", return_value=0.0), \
             mock.patch("fuxi_bridge.assist.time.monotonic", return_value=1060.0):
            b._assist("g@chatroom", p)
        self.assertFalse(p["at_me"])
        # 主人显式 @ 后解除静默
        with mock.patch("fuxi_bridge.assist.time.monotonic", return_value=1070.0):
            b._assist("g@chatroom", {**payload("@浮汐 回来吧", at=True), "sender_id": "wxid_m"})
        p2 = payload("截图怎么贴到屏幕上", at=False)
        with mock.patch("fuxi_bridge.assist.random.random", return_value=0.0), \
             mock.patch("fuxi_bridge.assist.time.monotonic", return_value=1080.0):
            b._assist("g@chatroom", p2)
        self.assertTrue(p2["at_me"])

    def test_proactive_qa_yields_when_new_message_arrives(self):
        b = assist_bridge()
        b._chat_msg_seq = {"g@chatroom": 5}
        b.paused = False
        b.cfg.set("fuyu_qa_delay", 2)
        now = [0.0]

        def fake_sleep(dt):
            now[0] += dt
            if now[0] >= 0.5:
                b._chat_msg_seq["g@chatroom"] = 6   # 等待期间群里来了新消息 → 让贤

        p = {**payload("截图怎么贴到屏幕上", at=False), "_chat_seq": 5}
        with mock.patch("fuxi_bridge.assist.random.random", return_value=0.0), \
             mock.patch("fuxi_bridge.assist.time.monotonic", lambda: now[0]), \
             mock.patch("fuxi_bridge.assist.time.sleep", fake_sleep):
            b._assist("g@chatroom", p)
        self.assertFalse(p["at_me"])

        # 等待期间没人接话 → 正常主动答疑
        b._chat_msg_seq["g@chatroom"] = 6
        now[0] = 0.0
        p2 = {**payload("截图怎么贴到屏幕上", at=False), "_chat_seq": 6}
        with mock.patch("fuxi_bridge.assist.random.random", return_value=0.0), \
             mock.patch("fuxi_bridge.assist.time.monotonic", lambda: now[0]), \
             mock.patch("fuxi_bridge.assist.time.sleep", lambda dt: now.__setitem__(0, now[0] + dt)):
            b._assist("g@chatroom", p2)
        self.assertTrue(p2["at_me"])

    def test_append_context_respects_limit_and_keeps_text_clean(self):
        from fuxi_bridge.assist import CONTEXT_LIMIT, append_context
        p = {"text": "原问题"}
        append_context(p, "资料：" + "长" * 4000)
        self.assertEqual(p["text"], "原问题")
        self.assertLessEqual(len(p["fuxi_context"]), CONTEXT_LIMIT)
        self.assertTrue(p["fuxi_context"].endswith("…"))

    def test_proactive_feedback_fallback_and_cooldown(self):
        b = assist_bridge()
        b.masters = ["wxid_owner"]
        b.names_cache["wxid_owner"] = "煜哥"
        # 群友报新 bug（没写「浮屿」、资料库也查不到）→ 兜底接住并立刻私聊通知主人
        p = {**payload("目前还有一个小问题，放到任务栏鼠标移上去色块会压暗不和谐", at=False), "sender_id": "wxid_u1"}
        with mock.patch("threading.Thread") as th, \
             mock.patch("fuxi_bridge.assist.random.random", return_value=0.0), \
             mock.patch("fuxi_bridge.assist.time.monotonic", return_value=1000.0):
            th.return_value.start = lambda: th.call_args.kwargs["target"]()
            b._assist("g@chatroom", p)
        self.assertTrue(p["at_me"])
        self.assertIn("反馈一个新问题或建议", p.get("fuxi_context", ""))
        self.assertEqual(b.send.call_count, 1)
        self.assertEqual(b.send.call_args.args[0].chat, "wxid_owner")
        self.assertIn("【浮屿群反馈】", b.send.call_args.args[0].text)
        # 120 秒内连发第二条不重复兜底
        p2 = {**payload("而且移动到任务栏还是有阴影，这一块底下", at=False), "sender_id": "wxid_u1"}
        with mock.patch("fuxi_bridge.assist.random.random", return_value=0.0), \
             mock.patch("fuxi_bridge.assist.time.monotonic", return_value=1030.0):
            b._assist("g@chatroom", p2)
        self.assertFalse(p2["at_me"])
        # 主人自己说 bug 不触发兜底
        p3 = {**payload("这里有个小问题阴影不对，我晚上修", at=False), "sender_id": "wxid_owner"}
        with mock.patch("fuxi_bridge.assist.random.random", return_value=0.0), \
             mock.patch("fuxi_bridge.assist.time.monotonic", return_value=1200.0):
            b._assist("g@chatroom", p3)
        self.assertFalse(p3["at_me"])
        # 群友只 @ 主人报 bug → 允许兜底；@ 普通群友 → 不插嘴
        p4 = {**payload("@tixxin 建议加个导出按钮", at=False), "sender_id": "wxid_u2", "at_other": True, "at_owner_only": True}
        with mock.patch("threading.Thread"), \
             mock.patch("fuxi_bridge.assist.random.random", return_value=0.0), \
             mock.patch("fuxi_bridge.assist.time.monotonic", return_value=1300.0):
            b._assist("g@chatroom", p4)
        self.assertTrue(p4["at_me"])
        p5 = {**payload("@小明 建议你重启试试", at=False), "sender_id": "wxid_u2", "at_other": True, "at_owner_only": False}
        with mock.patch("fuxi_bridge.assist.random.random", return_value=0.0), \
             mock.patch("fuxi_bridge.assist.time.monotonic", return_value=1500.0):
            b._assist("g@chatroom", p5)
        self.assertFalse(p5["at_me"])
        # 群友只 @ 主人说正事（无特定 bug 词也能接住，且避让为 10 秒）；光秃秃只 @ 不接
        # 同一位群友（u2）10 分钟内回执过一次：1700 秒时不再接，过了 10 分钟再说正事才接
        p6 = {**payload("@煜哥 - tixxin\u2005用户群的二维码过期了", at=False), "sender_id": "wxid_u2",
              "at_other": True, "at_owner_only": True}
        p6b = dict(p6)
        with mock.patch("threading.Thread"), \
             mock.patch("fuxi_bridge.assist.random.random", return_value=0.0), \
             mock.patch("fuxi_bridge.assist.time.monotonic", return_value=1700.0), \
             mock.patch.object(b, "_wait_qa_yield", return_value=False):
            b._assist("g@chatroom", p6b)
        self.assertFalse(p6b["at_me"])
        with mock.patch("threading.Thread"), \
             mock.patch("fuxi_bridge.assist.random.random", return_value=0.0), \
             mock.patch("fuxi_bridge.assist.time.monotonic", return_value=1950.0), \
             mock.patch.object(b, "_wait_qa_yield", return_value=False) as wy:
            b._assist("g@chatroom", p6)
        self.assertTrue(p6["at_me"])
        self.assertEqual(wy.call_args.args[2], 10)
        p7 = {**payload("@煜哥 - tixxin", at=False), "sender_id": "wxid_u2", "at_other": True, "at_owner_only": True}
        with mock.patch("fuxi_bridge.assist.random.random", return_value=0.0), \
             mock.patch("fuxi_bridge.assist.time.monotonic", return_value=2600.0):
            b._assist("g@chatroom", p7)
        self.assertFalse(p7["at_me"])

    def test_same_sender_followup_supplement_and_caps(self):
        b = assist_bridge()
        b.masters = ["wxid_owner"]
        # 模拟刚回复过 pdone 并反问了一句
        with mock.patch("fuxi_bridge.assist.time.monotonic", return_value=1000.0):
            b._note_group_reply(
                "g@chatroom",
                {"sender_id": "wxid_pdone", "senderName": "pdone"},
                {"reply": "我记下转给煜哥了。你是想弹窗带内容还是推一条就行？"},
            )
        # 1) 1 分钟后 pdone 认真回答浮汐刚才的反问 → 应自动续接（最多 1 轮）
        p1 = {**payload("在企微设置中已启用通知显示详情了，服务收到通知时，在岛上显示消息内容即可\n[图片]", at=False),
              "sender_id": "wxid_pdone", "senderName": "pdone"}
        with mock.patch("fuxi_bridge.assist.time.monotonic", return_value=1060.0):
            b._assist("g@chatroom", p1)
        self.assertTrue(p1["at_me"])
        self.assertTrue(p1.get("_followup_turn"))
        self.assertIn("回答你刚才的问题", p1.get("fuxi_context", ""))

        # 记下第 1 轮续接（不再反问）
        with mock.patch("fuxi_bridge.assist.time.monotonic", return_value=1065.0):
            b._note_group_reply("g@chatroom", p1, {"reply": "收到，这个细节和截图也一起记上了。"}, was_followup=True)

        # 2) 对方紧接着发「好的谢谢」或「是的」「哈哈哈哈」→ 不再强行回复
        for ack in ("好的谢谢", "是的", "哈哈哈哈"):
            p_close = {**payload(ack, at=False), "sender_id": "wxid_pdone"}
            with mock.patch("fuxi_bridge.assist.time.monotonic", return_value=1080.0):
                b._assist("g@chatroom", p_close)
            self.assertFalse(p_close["at_me"])

        # 3) 单独发一张补充截图（followup_img=True）→ 后台静默收录进反馈库，不再刷屏回复「收到截图」
        with mock.patch("fuxi_bridge.assist.time.monotonic", return_value=2000.0):
            b._note_group_reply("g@chatroom", {"sender_id": "wxid_pdone"}, {"reply": "记下了，转给煜哥。"})
        p_img = {**payload("[图片]", at=False), "sender_id": "wxid_pdone", "_followup_img": True}
        with mock.patch("fuxi_bridge.assist.time.monotonic", return_value=2020.0):
            b._assist("g@chatroom", p_img)
        self.assertFalse(p_img["at_me"])

        # 4) 超过 1 轮续接上限后不再自动续接
        with mock.patch("fuxi_bridge.assist.time.monotonic", return_value=2025.0):
            b._note_group_reply("g@chatroom", p_img, {"reply": "截图收到了？"}, was_followup=True)
        p_cap = {**payload("我还有一点想顺便补充说明一下情况", at=False), "sender_id": "wxid_pdone"}
        with mock.patch("fuxi_bridge.assist.time.monotonic", return_value=2030.0):
            b._assist("g@chatroom", p_cap)
        self.assertFalse(p_cap["at_me"])

    def test_explain_request_filters_irrelevant_docs_and_unseen_image_never_proactive_chats(self):
        b = assist_bridge()
        b._handoff = mock.Mock()
        # 不带问号的解释请求（如「截图弹窗好好解释下」）也会走 _judge 筛掉无关文档
        b.kernel.complete.side_effect = None
        b.kernel.complete.return_value = "0"
        p = payload("@浮汐 截图里这个钥匙串弹窗好好解释下")
        b._assist("g@chatroom", p)
        self.assertNotIn("【截图 › 贴图】", p.get("fuxi_context", ""))
        self.assertIn("严禁猜测编造", p.get("fuxi_context", ""))

        # 未提浮屿且带未看清 [图片] 的「这是干啥的」绝不触发浮屿闲聊主动插话
        p_img = payload("这是干啥的\n[图片]", at=False)
        with mock.patch("fuxi_bridge.assist.random.random", return_value=0.0):
            b._assist("g@chatroom", p_img)
        self.assertFalse(p_img["at_me"])

    def test_owner_notify_hours_defers_overnight_and_flushes_at_nine(self):
        b = assist_bridge()
        b.masters = ["wxid_owner"]
        b.owner_notify_path = os.path.join(tempfile.mkdtemp(), "owner_notify.json")
        b.cfg.set("owner_notify_hours", "09:00-24:00")
        day = time.mktime((2026, 11, 27, 0, 0, 0, 0, 0, -1))

        # 凌晨 02:30 和 04:15 的被动提醒暂存落盘，不立刻私聊
        self.assertFalse(b.notify_owner("【浮屿群反馈】A：凌晨报错", now=day + 2 * 3600 + 30 * 60))
        self.assertFalse(b.notify_owner("【插件市场新 PR】#8", now=day + 4 * 3600 + 15 * 60))
        b.send.assert_not_called()

        # 08:59 仍不发
        self.assertEqual(b.flush_owner_notify(now=day + 8 * 3600 + 59 * 60), 0)
        b.send.assert_not_called()

        # 09:00 到点汇总成一条私聊发给主人
        with mock.patch("threading.Thread") as th:
            th.return_value.start = lambda: th.call_args.kwargs["target"]()
            n = b.flush_owner_notify(now=day + 9 * 3600)
        self.assertEqual(n, 2)
        self.assertEqual(b.send.call_count, 1)
        job = b.send.call_args.args[0]
        self.assertEqual(job.chat, "wxid_owner")
        self.assertIn("夜间暂存提醒汇总（共 2 条）", job.text)
        self.assertIn("[02:30]", job.text)
        self.assertIn("[04:15]", job.text)

        # 白天/晚上（如 23:55）在 09:00-24:00 内立刻私发
        b.send.reset_mock()
        with mock.patch("threading.Thread") as th:
            th.return_value.start = lambda: th.call_args.kwargs["target"]()
            self.assertTrue(b.notify_owner("【浮屿群反馈】B：晚上反馈", now=day + 23 * 3600 + 55 * 60))
        self.assertEqual(b.send.call_count, 1)

    def test_private_chat_attaches_fuyu_context(self):
        b = assist_bridge()
        b.names_cache["wxid_owner"] = "煜哥"
        b.fuyu.latest.return_value = {"tag_name": "v0.3.14-beta.1"}
        b.fuyu.version_brief.return_value = "浮屿最新测试版 v0.3.14-beta.1"
        p = {**payload("浮屿现在最新版本是多少", at=False), "chat_type": "private"}
        b._assist("wxid_owner", p)
        self.assertIn("v0.3.14-beta.1", p.get("fuxi_context", ""))
        b.send.assert_not_called()                                    # 私聊不转人工

    def test_handoff_once(self):
        """12-07 起答不上只记进群反馈、不说「转给开发者」，默认也不私聊主人；设置「答不上时私聊我」开着才私聊。"""
        b = assist_bridge()
        with mock.patch("threading.Thread") as th:
            th.return_value.start = lambda: th.call_args.kwargs["target"]()
            p = payload("@浮汐 能导出到 Notion 吗")
            b._assist("g@chatroom", p)
            self.assertIn("记进群反馈", p.get("fuxi_context", ""))
            self.assertNotIn("会转给开发者", p.get("fuxi_context", ""))
            b.send.assert_not_called()
            self.assertEqual(b.last_handoff["q"], "能导出到 Notion 吗")
            b.handoffs.clear()
            b.cfg.set("handoff_dm", True)
            b._assist("g@chatroom", payload("@浮汐 能导出到 Notion 吗"))
            msg = b.send.call_args.args[0]
            self.assertEqual(msg.chat, "filehelper")
            self.assertIn("小明 在「浮屿用户群」问", msg.text)
            b._assist("g@chatroom", payload("@浮汐 那能导出到飞书吗"))   # 3 分钟内同群不重复私聊
            self.assertEqual(b.send.call_count, 1)
        p = payload("@浮汐 哈哈哈")
        b._assist("g@chatroom", p)
        self.assertEqual(p["text"], "@浮汐 哈哈哈")
        self.assertFalse(p.get("fuxi_context"))                       # 不是提问：什么都不加

    def test_owner_question_is_not_handed_back_to_owner(self):
        """主人自己在群里问资料里没有的：不私聊「群求助」给他自己，也不让浮汐说「转给开发者」。"""
        b = assist_bridge()
        b.masters = ["wxid_owner"]
        with mock.patch("threading.Thread") as th:
            th.return_value.start = lambda: th.call_args.kwargs["target"]()
            p = {**payload("@浮汐 能导出到 Notion 吗", name="煜哥"), "sender_id": "wxid_owner"}
            b._assist("g@chatroom", p)
        self.assertNotIn("会转给开发者", p.get("fuxi_context", ""))
        self.assertIn("问的是开发者本人", p.get("fuxi_context", ""))
        b.send.assert_not_called()

    def test_version_question_uses_fuyu(self):
        b = assist_bridge()
        b.fuyu.latest.return_value = {"tag_name": "v0.3.13"}
        b.fuyu.version_brief.return_value = "浮屿最新正式版 v0.3.13（2026-11-24 发布）"
        p = payload("@浮汐 现在最新版本是多少？")
        b._assist("g@chatroom", p)
        self.assertIn("浮屿最新正式版 v0.3.13", p.get("fuxi_context", ""))
        b.send.assert_not_called()                                    # 有版本信息就不转人工

    def test_bug_report_mentioning_update_still_hands_off(self):
        b = assist_bridge()
        b.fuyu.latest.return_value = {"tag_name": "v0.3.13"}
        b.fuyu.find.return_value = [(0.41, {"number": 1030})]
        with mock.patch("threading.Thread"):
            p = payload("@浮汐 更新后打不开了怎么办")
            b._assist("g@chatroom", p)
        self.assertIn("记进群反馈", p.get("fuxi_context", ""))
        self.assertEqual(len(b.handoffs), 1)

    def test_issue_number_and_bug_match(self):
        b = assist_bridge()
        b.fuyu.status.side_effect = lambda n: f"#{n} 已修复"
        p = payload("@浮汐 #1234 修了吗")
        b._assist("g@chatroom", p)
        self.assertIn("#1234 已修复", p.get("fuxi_context", ""))
        b.fuyu.find.assert_not_called()
        b.fuyu.find.return_value = [(0.59, {"number": 7}), (0.3, {"number": 8})]
        p = payload("@浮汐 全屏时提醒看不到")
        b._assist("g@chatroom", p)
        self.assertIn("#7 已修复", p.get("fuxi_context", ""))
        self.assertNotIn("#8", p.get("fuxi_context", ""))             # 低于阈值的不带
        b.fuyu.find.reset_mock()
        b._assist("g@chatroom", payload("@浮汐 怎么设置开机自启"))     # 用法问题不查 issue
        b.fuyu.find.assert_not_called()

    def test_judge_drops_unrelated_and_hands_off(self):
        b = assist_bridge()
        b.kernel.complete.side_effect = None
        b.kernel.complete.return_value = "0"
        b._handoff = mock.Mock()                 # 不能 patch threading.Thread：_judge 的线程池也用它
        p = payload("@浮汐 截图能自动上传到图床吗")
        b._assist("g@chatroom", p)
        b._handoff.assert_called_once()
        self.assertNotIn("【截图", p.get("fuxi_context", ""))
        self.assertIn("记进群反馈", p.get("fuxi_context", ""))

    def test_judge_error_keeps_hits(self):
        b = assist_bridge()
        b.kernel.complete.side_effect = RuntimeError("内核挂了")
        p = payload("@浮汐 截图怎么贴到屏幕上")
        b._assist("g@chatroom", p)
        self.assertIn("【截图 › 贴图】", p.get("fuxi_context", ""))

    def test_is_question(self):
        for q in ("翻译用的什么引擎", "剪贴板历史能保存多久", "更新后打不开了", "能导出吗"):
            self.assertTrue(kn.is_question(q), q)
        self.assertFalse(kn.is_question("哈哈哈好用"))

    def test_clean_question_words(self):
        self.assertNotIn("么用", kn.tokens(kn.clean("截图怎么用")))

    def test_bot_work_status_injected_when_asked_what_did_you_do_and_group_capability_guard(self):
        now = time.time()
        b = assist_bridge()
        b.fuyu.version_brief.return_value = "正式版 v0.3.15；测试版 v0.3.16-beta.3"
        b.feedback = mock.Mock()
        b.feedback.items = [
            {
                "id": 51, "title": "右键菜单风格不搭且没有暗黑模式", "status": "fixed",
                "first_seen": now - 3600, "last_seen": now - 3000, "issue": 1452,
                "autopilot": {"stage": "released", "pr": 1454, "released_in": "v0.3.16-beta.3",
                              "triaged_at": now - 3500, "released_at": now - 1800},
            },
            {
                "id": 52, "title": "待办支持上传图片并OCR识别", "status": "known",
                "first_seen": now - 2000, "last_seen": now - 1900, "issue": 1467,
                "autopilot": {"stage": "running", "issue": 1467, "triaged_at": now - 1800},
            },
        ]
        b.autopilot = mock.Mock()
        b.autopilot._all_gh_views.return_value = [
            {
                "source": "github", "id": 1468, "title": "是否考虑增加岛上提醒与操作功能",
                "autopilot": {"stage": "approved", "triaged_at": now - 900},
            }
        ]
        b.autopilot.ap.side_effect = lambda it: it.get("autopilot") or {}
        b.autopilot.meta = {"nightly_last": {"event": "opened", "at": now - 600, "pr_url": "https://github.com/TixXin/Fuyu/pull/1466"}}

        # 群里查岗「你今天都干了啥」：即便调研器挂了，也确定性注入真实自动驾驶战报，不触发「没找到答案」转人工
        b.kernel.complete.side_effect = RuntimeError("调研超时")
        p = payload("@浮汐 你今天都干了啥", at=True)
        b._assist("g@chatroom", p)
        ctx = p.get("fuxi_context", "")
        self.assertIn("PR #1454", ctx)
        self.assertIn("v0.3.16-beta.3", ctx)
        self.assertIn("FB-52", ctx)
        self.assertIn("GH-1468", ctx)
        self.assertIn("LESSONS.md", ctx)
        self.assertIn("严禁说「我没法直接建 issue」", ctx)
        self.assertEqual(len(b.handoffs), 0)

        # 未 @ 提及提 issue 时（如主人在群里引导「有想法可以直接在群里说 艾特 或者提 issue」），挂上保密与能力须知但不抢话
        p2 = payload("有想法可以直接在群里说 艾特 或者提 issue", at=False)
        b._assist("g@chatroom", p2)
        self.assertFalse(p2.get("at_me"))
        self.assertIn("绝对不要在公开群里透露 `/开issue`", p2.get("fuxi_context", ""))


class BootCatchupTest(unittest.TestCase):
    def _bridge(self, tmp):
        from fuxi_bridge.allow import AllowList
        from fuxi_bridge.messages import Message

        b = assist_bridge()
        b.self_wxid = "wxid_bot"
        b.extra_names = ["浮汐"]
        b.masters = ["wxid_owner"]
        b.paused = False
        b.quiet = ""
        b.boot_catchup_min = 60
        b.catchup_path = os.path.join(tmp, "boot_catchup.json")
        b.pending_boot = ["g@chatroom", "wxid_p1"]
        b._chat_msg_seq = {}
        b.names_cache.update({"wxid_p1": "小王", "wxid_owner": "煜哥", "wxid_u1": "小路", "wxid_u2": "路人"})
        b.allowlist = AllowList(os.path.join(tmp, "allow.txt"), "g@chatroom, wxid_p1, wxid_p2")
        b.reader = mock.Mock()
        b.reader.watermarks = {}
        b.reader.self_names.return_value = ["浮汐"]
        b._revoked = lambda ms: set()
        b.is_feedback_group = lambda c: False
        b.pool = mock.Mock()
        self.Message = Message
        return b

    def _msg(self, chat, seq, text, sender="wxid_u1", is_self=False, mtype="text", source="", age=1200):
        return self.Message(
            chat=chat, local_id=seq, sort_seq=seq, type=mtype,
            sender=sender, is_self=is_self, create_time=int(time.time() - age),
            text=text, source=source, shard="message_0.db",
        )

    def test_group_feedback_and_private_catchup_and_dedup(self):
        tmp = tempfile.mkdtemp()
        b = self._bridge(tmp)
        now = int(time.time())
        b.reader.sessions.return_value = [
            {"username": "g@chatroom", "last_timestamp": now - 600},
            {"username": "wxid_p1", "last_timestamp": now - 300},
            {"username": "wxid_p2", "last_timestamp": now - 300},
            {"username": "filehelper", "last_timestamp": now - 60},
        ]
        # 群里：小路 报 bug + @主人（无人回复），路人发了句闲聊「哈哈哈」
        g_hist = [
            self._msg("g@chatroom", 10, "早上的公告", sender="wxid_bot", is_self=True, age=3000),
            self._msg("g@chatroom", 11, "哈哈哈", sender="wxid_u2", age=1500),
            self._msg("g@chatroom", 12, "目前还有一个小问题，放到任务栏旁边色块会压暗", sender="wxid_u1", age=1200),
            self._msg("g@chatroom", 13, "@tixxin", sender="wxid_u1",
                      source="<atuserlist>wxid_owner</atuserlist>", age=1190),
            self._msg("g@chatroom", 14, "而且移动到任务栏还是有阴影", sender="wxid_u1", age=1100),
        ]
        # 私聊 p1：对方发消息后 bot 还没回；私聊 p2：bot 已经回过了
        p1_hist = [self._msg("wxid_p1", 20, "在吗帮我看看", sender="wxid_p1", age=300)]
        p2_hist = [
            self._msg("wxid_p2", 30, "早", sender="wxid_p2", age=400),
            self._msg("wxid_p2", 31, "早呀", sender="wxid_bot", is_self=True, age=390),
        ]
        b.reader.history.side_effect = lambda c, s: {"g@chatroom": g_hist, "wxid_p1": p1_hist, "wxid_p2": p2_hist}[c]

        with mock.patch.dict(os.environ, {"FUXI_BUILD": "v1"}):
            n = b._boot_catchup()
        self.assertEqual(n, 2)
        dispatched = [(call.args[1], [m.sort_seq for m in call.args[2]], call.args[5])
                      for call in b.pool.submit.call_args_list]
        self.assertEqual(dispatched, [
            ("g@chatroom", [12, 13, 14], True),   # 路人闲聊不补回，小路 反馈补回
            ("wxid_p1", [20], True),              # 未回私聊补回，已回私聊 p2 跳过
        ])
        self.assertEqual(b.pending_boot, [])      # 已从 pending_boot 移出防重复

        # 同版本再次重启：去重不再重复提交
        b.pool.submit.reset_mock()
        with mock.patch.dict(os.environ, {"FUXI_BUILD": "v1"}):
            self.assertEqual(b._boot_catchup(), 0)
        b.pool.submit.assert_not_called()

        # 升级新版本重启（若仍没人回复）：允许重新评估一次
        with mock.patch.dict(os.environ, {"FUXI_BUILD": "v2"}):
            self.assertEqual(b._boot_catchup(), 2)

    def test_owner_replied_or_disabled_skips_catchup(self):
        tmp = tempfile.mkdtemp()
        b = self._bridge(tmp)
        now = int(time.time())
        b.reader.sessions.return_value = [{"username": "g@chatroom", "last_timestamp": now - 100}]
        b.reader.history.return_value = [
            self._msg("g@chatroom", 10, "任务栏有个小问题有阴影", sender="wxid_u1", age=600),
            self._msg("g@chatroom", 11, "收到我今晚修", sender="wxid_owner", age=300),
        ]
        self.assertEqual(b._boot_catchup(), 0)
        b.pool.submit.assert_not_called()

        # boot_catchup_min = 0 关闭补回
        b.boot_catchup_min = 0
        self.assertEqual(b._boot_catchup(), 0)

    def test_owner_at_bot_is_not_a_reply(self):
        # 掉线期间：群友报 bug @主人，主人随后 @她「你怎么不回」→ 两段都要补回
        tmp = tempfile.mkdtemp()
        b = self._bridge(tmp)
        now = int(time.time())
        b.reader.sessions.return_value = [{"username": "g@chatroom", "last_timestamp": now - 100}]
        b.reader.history.return_value = [
            self._msg("g@chatroom", 10, "钉钉日历又无法同步了，但是没报错提示", sender="wxid_u1", age=900),
            self._msg("g@chatroom", 11, "@浮汐 你怎么不回", sender="wxid_owner", age=600),
        ]
        self.assertEqual(b._boot_catchup(), 2)
        self.assertEqual([[m.sort_seq for m in c.args[2]] for c in b.pool.submit.call_args_list], [[10], [11]])

    def test_outage_catchup_looks_back_given_minutes(self):
        # 掉线 6 小时后恢复：回看 minutes 分钟，不受「重启补回分钟」限制
        tmp = tempfile.mkdtemp()
        b = self._bridge(tmp)
        now = int(time.time())
        b.reader.sessions.return_value = [{"username": "g@chatroom", "last_timestamp": now - 100}]
        b.reader.history.return_value = [
            self._msg("g@chatroom", 10, "@浮汐 日历同步不了怎么办", sender="wxid_u1",
                      source="<atuserlist>wxid_bot</atuserlist>", age=5 * 3600)]
        self.assertEqual(b._boot_catchup(minutes=400, label="异常补回"), 1)
        since = b.reader.history.call_args.args[1]
        self.assertAlmostEqual(since, now - 400 * 60, delta=5)

    def test_outage_catchup_not_fooled_by_welcome(self):
        # 12-07 复盘：掉线时群友 @ 浮汐，恢复后正常轮询当过期跳过；浮汐接着在群里欢迎了新人，
        # 补回把欢迎当成「回过了」，那条 @ 一直没回。跳过过的消息只有主人后来说话才算有人回了。
        tmp = tempfile.mkdtemp()
        b = self._bridge(tmp)
        b.stale = 120
        b.sent_hashes, b.media_sent, b.reply_self = set(), {}, False
        b.in_quiet_hours = lambda: False
        now = int(time.time())
        at = self._msg("g@chatroom", 908, "@浮汐 弹出的选项窗口没跟着收起，能修吗", sender="wxid_u1",
                       source="<atuserlist>wxid_bot</atuserlist>", age=3300)
        chat = self._msg("g@chatroom", 909, "蒸蒸日上啊", sender="wxid_u2", age=3250)
        self.assertFalse(b._accept(at))
        self.assertFalse(b._accept(chat))
        self.assertIn(at.msg_id, b.stale_skipped)
        hist = [at, chat,
                self._msg("g@chatroom", 910, "@小新 欢迎新朋友！", sender="wxid_bot", is_self=True, age=60),
                self._msg("g@chatroom", 911, "@浮汐 插件能加到首页吗", sender="wxid_u3",
                          source="<atuserlist>wxid_bot</atuserlist>", age=30),
                self._msg("g@chatroom", 912, "插件开独立窗口的接口有", sender="wxid_bot", is_self=True, age=20)]
        b.reader.sessions.return_value = [{"username": "g@chatroom", "last_timestamp": now - 20}]
        b.reader.history.return_value = hist
        self.assertEqual(b._boot_catchup(minutes=60, label="异常补回"), 1)
        self.assertEqual([[m.sort_seq for m in c.args[2]] for c in b.pool.submit.call_args_list], [[908]])
        self.assertEqual(b.stale_skipped, {}, "补过的不再记着")
        self.assertEqual(b._boot_catchup(minutes=60, label="异常补回"), 0)

        # 主人在那条后面回过了：不补
        b2 = self._bridge(tempfile.mkdtemp())
        b2.stale_skipped = {at.msg_id: now}
        b2.reader.sessions.return_value = [{"username": "g@chatroom", "last_timestamp": now - 20}]
        b2.reader.history.return_value = [at, self._msg("g@chatroom", 913, "这个我看下", sender="wxid_owner", age=600),
                                          hist[2]]
        self.assertEqual(b2._boot_catchup(minutes=60, label="异常补回"), 0)

    def test_manual_replay_picks_given_messages(self):
        # POST /catchup：主人点名补哪几条，不看浮汐后来说没说过话；自己的话、找不到的不补
        b = self._bridge(tempfile.mkdtemp())
        at = self._msg("g@chatroom", 908, "@浮汐 弹窗没跟着收起", sender="wxid_u1", age=3300)
        bot = self._msg("g@chatroom", 910, "欢迎新朋友", sender="wxid_bot", is_self=True, age=60)
        b.reader.history.return_value = [at, bot]
        self.assertEqual(b.replay("g@chatroom", [at.msg_id, bot.msg_id, "nope"]), 1)
        call = b.pool.submit.call_args
        self.assertEqual(([m.sort_seq for m in call.args[2]], call.args[5]), ([908], True))
        self.assertEqual(b.replay("g@chatroom", []), 0)


if __name__ == "__main__":
    unittest.main()
