"""浮汐智能度升级单元测试：内部文档过滤、目录选文档、@自己识别（含 Calm/浮汐 - Fuxi）、
群聊轻量分诊与主人活跃让贤、私聊 care 连续未回复退避、浮屿截图视觉提示词。"""

import collections
import os
import tempfile
import time
import unittest
from unittest import mock

from fuxi_bridge import assist, care, events, knowledge as kn, settings
from fuxi_bridge.app import Bridge
from fuxi_bridge.messages import Message
from fuxi_bridge.replying import FUYU_VISION_PROMPT


INTERNAL_DOC = """# 应用内更新

## 检查与安装流程

在设置 → 关于里点检查更新，下载完成后重启即可完成升级。

## 签名密钥

### Mac 本机自动读取

Mac 上的 ~/.tauri/fuyu/release.json 配置 keychainService，执行 pnpm release 自动签名。

```bash
# 默认：直连 GitHub，海外用户最稳
node scripts/release/make-latest-json.mjs --base-url https://ghfast.top/x
```
"""

COMMUNITY_DOC = """# 交流群

### 浮汐每晚自动换（默认）

服务器 .env 的 FUXI_GITHUB_QR_TOKEN 授权本仓库，文件传输助手里发 /换码 看状态。
"""


class KnowledgeFilterAndCatalogTest(unittest.TestCase):
    def test_internal_files_and_sections_excluded(self):
        self.assertNotIn("docs/features/community.md", kn.pick(["README.md", "docs/features/community.md", "docs/features/updater.md"]))
        self.assertEqual(kn.chunk_file("docs/features/community.md", COMMUNITY_DOC), [])
        chunks = kn.chunk_file("docs/features/updater.md", INTERNAL_DOC)
        titles = [c.title for c in chunks]
        self.assertEqual(titles, ["应用内更新 › 检查与安装流程"])
        full = "\n".join(c.text for c in chunks)
        self.assertNotIn("keychainService", full)
        self.assertNotIn("pnpm release", full)
        self.assertNotIn("默认：直连 GitHub", full)

    def test_catalog_and_fetch_keys(self):
        k = object.__new__(kn.Knowledge)
        c1 = kn.Chunk("docs/features/shortcuts.md", "快捷键 › 全局快捷键", "在设置 → 快捷键中可以配置全局展开面板快捷键。")
        c2 = kn.Chunk("docs/features/wechat.md", "微信提醒 › 显示消息摘要", "打开「显示联系人和消息摘要」即可看到发送人和内容。")
        c3 = kn.Chunk("local/faq", "常见问答 · 支持 Linux 吗", "问：支持 Linux 吗\n答：暂不支持。")
        k.index = kn.Index([c1, c2, c3])
        cat = k.catalog()
        self.assertEqual(len(cat), 3)
        keys = [key for key, _ in cat if key.startswith("src:docs/features/shortcuts")]
        got = k.fetch_catalog_keys(keys, query="全局快捷键")
        self.assertEqual(got, [c1])


class SelfMentionAndPayloadTest(unittest.TestCase):
    def _bridge(self):
        b = object.__new__(Bridge)
        b.self_wxid = "wxid_bot"
        b.extra_names = ["浮汐", "fuxi"]
        b.masters = ["wxid_owner"]
        b.names_cache = {"g@chatroom": "浮屿用户交流群", "wxid_owner": "煜哥", "wxid_u1": "Lucifer"}
        b.reader = mock.Mock()
        b.reader.self_names.return_value = ["浮汐 - Fuxi"]
        b.reader.member_name.return_value = "浮汐 - Fuxi"
        return b

    def test_old_nickname_at_via_xml_not_treated_as_other(self):
        b = self._bridge()
        m = Message(
            chat="g@chatroom", local_id=1, sort_seq=1, type="text",
            sender="wxid_u1", is_self=False, create_time=int(time.time()),
            text="@Calm 出现了一个新问题，截图自动隐藏了",
            source="<msgsource><atuserlist>wxid_bot</atuserlist></msgsource>",
            shard="message_0.db",
        )
        p = b._payload("g@chatroom", [m])
        self.assertTrue(p["at_me"])
        self.assertFalse(p["at_other"])
        self.assertIn("Calm", p["self_names"])

    def test_strip_self_mentions_removes_display_card_and_case(self):
        self.assertEqual(assist.strip_self_mentions("@浮汐 - Fuxi\u2005谢谢", ["浮汐", "fuxi"]), "谢谢")
        self.assertEqual(assist.strip_self_mentions("@Fuxi 你好", ["浮汐", "fuxi"]), "你好")
        self.assertEqual(assist.strip_self_mentions("@浮汐 - Fuxi", ["浮汐", "fuxi"]), "")


class SmartAssistTriageTest(unittest.TestCase):
    def _bridge(self):
        b = object.__new__(Bridge)
        b.cfg = settings.Settings(os.path.join(tempfile.mkdtemp(), "s.json"), {})
        b.cfg.set("assistant_groups", "浮屿用户交流群")
        b.cfg.set("owner_notify_hours", "")
        b.cfg.set("fuyu_qa_delay", 0)
        b.names_cache = {"g@chatroom": "浮屿用户交流群", "wxid_owner": "煜哥", "wxid_u1": "zhanchen"}
        b.masters = ["wxid_owner"]
        k = object.__new__(kn.Knowledge)
        k.index = kn.Index([
            kn.Chunk("docs/features/shortcuts.md", "快捷键 › 全局快捷键", "在设置 → 快捷键中可以配置「展开/收起面板」全局快捷键。"),
            kn.Chunk("docs/features/wechat.md", "微信提醒 › 显示消息摘要", "微信开启「显示联系人和消息摘要」即可显示发送人和正文。"),
        ] + [kn.Chunk("x", f"其他{i}", f"待办日历音乐歌词第{i}条") for i in range(20)])
        k.floor = 3.0
        b.knowledge = k
        b.fuyu = mock.Mock(latest=mock.Mock(return_value=None), find=mock.Mock(return_value=[]))
        b.kernel = mock.Mock()
        b.handoffs = collections.deque(maxlen=50)
        b.events = events.Events()
        b.send = mock.Mock(return_value=mock.Mock(ok=True))
        return b

    def test_addressed_thanks_skips_kb_search(self):
        b = self._bridge()
        b.knowledge.search = mock.Mock(return_value=[])
        p = {"text": "@浮汐 - Fuxi\u2005谢谢", "at_me": True, "reply_to_bot": False,
             "self_names": ["浮汐", "fuxi"], "senderName": "阿海", "sender_id": "wxid_u2"}
        b._assist("g@chatroom", p)
        b.knowledge.search.assert_not_called()
        self.assertFalse(p.get("fuxi_context"))

    def test_owner_recently_active_yields_unaddressed_group_messages(self):
        b = self._bridge()
        b._owner_active_at = {"g@chatroom": time.time() - 30}
        p = {"text": "这个插件怎么调试呀？", "at_me": False, "reply_to_bot": False,
             "self_names": ["浮汐"], "senderName": "zhanchen", "sender_id": "wxid_u1"}
        b._assist("g@chatroom", p)
        self.assertFalse(p["at_me"])
        b.kernel.complete.assert_not_called()

    def test_triage_ignore_stops_spam(self):
        b = self._bridge()
        b.kernel.complete.return_value = '{"action":"ignore","query":"","reason":"群友闲聊"}'
        p = {"text": "我觉得这个界面风格挺好看的", "at_me": False, "reply_to_bot": False,
             "self_names": ["浮汐"], "senderName": "Lucifer", "sender_id": "wxid_u1"}
        b._assist("g@chatroom", p)
        self.assertFalse(p["at_me"])
        self.assertTrue(p.get("fuxi_assistant"))

    def test_triage_ack_feedback_forbids_dredging_stale_issues(self):
        b = self._bridge()
        b._notify_feedback = mock.Mock()
        b.kernel.complete.return_value = '{"action":"ack_feedback","query":"右键菜单 暗黑模式","reason":"全新UI反馈"}'
        p = {"text": "右键风格有点不搭，没有暗黑模式", "at_me": False, "reply_to_bot": False,
             "self_names": ["浮汐"], "senderName": "zhanchen", "sender_id": "wxid_u1"}
        with mock.patch("fuxi_bridge.assist.random.random", return_value=0.0):
            b._assist("g@chatroom", p)
        self.assertTrue(p["at_me"])
        self.assertTrue(p.get("fuxi_assistant"))
        ctx = p.get("fuxi_context", "")
        self.assertIn("不要主动翻旧账", ctx)
        self.assertIn("下个版本会做", ctx)

    def test_triage_answer_catches_unaddressed_question_even_without_fuyu_word(self):
        b = self._bridge()
        b._handoff = mock.Mock()
        # 第 1 次调分诊返回 answer，第 2 次调目录选文档返回 0（文档确实没写），依然主动接住并诚实转人工
        b.kernel.complete.side_effect = [
            '{"action":"answer","query":"插件 开发者调试方式","reason":"产品技术提问"}',
            "0",
        ]
        p = {"text": "插件有什么 开发者调试方式吗", "at_me": False, "reply_to_bot": False,
             "self_names": ["浮汐"], "senderName": "zhanchen", "sender_id": "wxid_u1"}
        with mock.patch("fuxi_bridge.assist.random.random", return_value=0.0):
            b._assist("g@chatroom", p)
        self.assertTrue(p["at_me"])
        self.assertTrue(p.get("fuxi_thinking"))
        self.assertEqual(p["text"], "插件有什么 开发者调试方式吗")
        self.assertIn("文档里暂时没写答案", p.get("fuxi_context", ""))
        b._handoff.assert_called_once()


class CareBackoffAndVisionPromptTest(unittest.TestCase):
    def test_care_pauses_after_consecutive_unanswered_messages(self):
        tmp = tempfile.mkdtemp()
        b = mock.Mock()
        b.care_on, b.paused, b.halted = True, False, False
        b.in_quiet_hours.return_value = False
        b.sender.window_state.return_value = "ok"
        b.kernel.config.return_value = {"care": {"quietAfterMinutes": 20}}
        b.kernel.care_due.return_value = {"due": True, "target": {"wxid": "wxid_owner"}}
        b.reader.sessions.return_value = []
        b.pending = {}
        b.allowlist.allows.return_value = True
        b.kernel.send_permission.return_value = (True, "")
        b.name_of.return_value = "煜哥"

        now = int(time.time())
        # 最近 2 条都是自己发的主动搭话，主人没回 → 应暂停搭话
        b.reader.history.return_value = [
            Message("wxid_owner", 1, 1, "text", "wxid_owner", False, now - 7200, "早", "", "message_0.db"),
            Message("wxid_owner", 2, 2, "text", "wxid_bot", True, now - 3600, "喝水没", "", "message_0.db"),
            Message("wxid_owner", 3, 3, "text", "wxid_bot", True, now - 1800, "累不累", "", "message_0.db"),
        ]
        c = care.Care(b, os.path.join(tmp, "care.json"))
        res = c.tick()
        self.assertIn("连续 2 条未回复", res)
        b.kernel.care_text.assert_not_called()

        # 主人开口回复后 → 恢复正常搭话
        b.reader.history.return_value.append(
            Message("wxid_owner", 4, 4, "text", "wxid_owner", False, now - 1500, "刚忙完", "", "message_0.db")
        )
        b.kernel.care_text.return_value = {"text": "辛苦啦"}
        b.send.return_value = mock.Mock(ok=True)
        self.assertEqual(c.tick(), "sent")

    def test_assistant_group_uses_fuyu_vision_prompt(self):
        b = object.__new__(Bridge)
        b.cfg = settings.Settings(os.path.join(tempfile.mkdtemp(), "s.json"), {})
        b.cfg.set("assistant_groups", "浮屿用户交流群")
        b.names_cache = {"g@chatroom": "浮屿用户交流群"}
        b.images = mock.Mock()
        b.images.load.return_value = (b"\xff\xd8\xff\xd9", "full")
        b.kernel = mock.Mock()
        b.kernel.vision.return_value = "浮屿设置界面"
        out = b._recognize("g@chatroom", "image", "a" * 32)
        self.assertEqual(out, "浮屿设置界面")
        self.assertEqual(b.kernel.vision.call_args.kwargs.get("prompt"), FUYU_VISION_PROMPT)


class ReleaseNotesAndToolUseTest(unittest.TestCase):
    def test_release_notes_cleans_english_and_fetches_missing_tag_live(self):
        import json
        from fuxi_bridge.fuyu import Fuyu

        tmp = tempfile.mkdtemp()
        calls = []

        def fake_http(url, etag=""):
            calls.append(url)
            body = {
                "tag_name": "v0.3.15",
                "name": "v0.3.15",
                "published_at": "2026-12-03T14:40:00Z",
                "html_url": "https://github.com/TixXin/Fuyu/releases/tag/v0.3.15",
                "prerelease": False,
                "body": "## 关于这个版本\n下载链接略\n\n## 更新内容\n- **全局快捷键**：新增一键展开/收起面板\n- **便携模式**：支持免安装 zip 包\n\n## What's New\n- Global shortcut\n",
            }
            return 200, {}, json.dumps(body).encode("utf-8")

        fy = Fuyu(tmp, repo="TixXin/Fuyu", token="", http=fake_http)
        out = fy.release_notes("v0.3.15", fetch_missing=True)
        self.assertIn("浮屿 v0.3.15（正式版", out)
        self.assertIn("全局快捷键", out)
        self.assertIn("便携模式", out)
        self.assertNotIn("What's New", out)
        self.assertEqual(len(calls), 1)
        # 第二次直接命中本地缓存，不再请求 GitHub
        out2 = fy.release_notes("0.3.15", fetch_missing=True)
        self.assertIn("全局快捷键", out2)
        self.assertEqual(len(calls), 1)

    def test_research_readonly_introduces_new_version_from_recent_announce(self):
        from fuxi_bridge.fuyu import Fuyu

        b = SmartAssistTriageTest()._bridge()
        b.fuyu = Fuyu(tempfile.mkdtemp(), repo="TixXin/Fuyu", token="", http=lambda u, e="": (404, {}, b"{}"))
        b.fuyu.releases = [{
            "tag_name": "v0.3.15",
            "name": "v0.3.15",
            "published_at": "2026-12-03T14:40:00Z",
            "html_url": "https://github.com/TixXin/Fuyu/releases/tag/v0.3.15",
            "prerelease": False,
            "body": "## 更新内容\n- **全局快捷键**：支持一键展开和收起\n- **待办重复修复**：修复每日重复待办不刷新的问题",
        }]
        now = int(time.time())
        b.reader = mock.Mock()
        b.reader.history.return_value = [
            Message("g@chatroom", 1, 1, "text", "wxid_bot", True, now - 60,
                    "@所有人 浮屿 v0.3.15 正式版已更新\n更新说明：https://github.com/TixXin/fuyu/releases/tag/v0.3.15",
                    "", "message_0.db"),
        ]
        b.kernel.complete.return_value = '{"calls":[{"tool":"get_release_notes","args":{"tag":"v0.3.15"}}],"need_handoff":false}'
        p = {"text": "@浮汐 - Fuxi\u2005用一段话介绍下新版本", "at_me": True, "reply_to_bot": False,
             "self_names": ["浮汐", "fuxi"], "senderName": "煜哥", "sender_id": "wxid_owner"}
        b._assist("g@chatroom", p)
        self.assertEqual(p["text"], "@浮汐 - Fuxi\u2005用一段话介绍下新版本")
        ctx = p.get("fuxi_context", "")
        self.assertIn("浮屿 v0.3.15（正式版", ctx)
        self.assertIn("全局快捷键", ctx)
        self.assertIn("绝对不要答应", ctx)
        self.assertTrue(p.get("fuxi_thinking"))

    def test_research_readonly_two_round_retry_with_read_doc(self):
        b = SmartAssistTriageTest()._bridge()
        # 第 1 轮 search_docs 没命中 → 第 2 轮改调 read_doc(1) 命中快捷键文档
        b.kernel.complete.side_effect = [
            '{"calls":[{"tool":"search_docs","args":{"query":"不存在的词"}}],"need_handoff":false}',
            '{"calls":[{"tool":"read_doc","args":{"index":1}}],"need_handoff":false}',
        ]
        p = {"text": "@浮汐 怎么配置展开面板热键？", "at_me": True, "reply_to_bot": False,
             "self_names": ["浮汐"], "senderName": "小埋", "sender_id": "wxid_u1"}
        b._assist("g@chatroom", p)
        ctx = p.get("fuxi_context", "")
        self.assertIn("展开/收起面板", ctx)
        self.assertTrue(p.get("fuxi_thinking"))


if __name__ == "__main__":
    unittest.main()
