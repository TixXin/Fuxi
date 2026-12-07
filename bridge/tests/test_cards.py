import os
import tempfile
import unittest
from unittest import mock

from fuxi_bridge import cards, control
from fuxi_bridge.app import Bridge
from fuxi_bridge.owner_agent import TOOL_TITLES, TOOLS, OwnerAgent
from fuxi_bridge.sending import SendJob

LONG = "结论：可以合并。后面是细节。\n\n## 现在的情况\n" + "\n".join(f"- 第 {i} 条 `a.py` 的 **改动**" for i in range(12)) + "\n\n↩"


def make_bridge(fail_image=False):
    b = object.__new__(Bridge)
    b.cards_dir = tempfile.mkdtemp()
    b.names_cache = {"wxid_owner": "煜哥"}
    b.sent = []

    def send(job: SendJob):
        job.ok = not (fail_image and job.image)
        job.error = "" if job.ok else "paste failed"
        b.sent.append(job)
        return job

    b.send = send
    return b


class CardsTest(unittest.TestCase):
    def test_worthy_thresholds(self):
        self.assertTrue(cards.worthy(LONG))
        self.assertTrue(cards.worthy("字" * 600))
        self.assertFalse(cards.worthy("好的，已完成。\n\n✓"))
        self.assertFalse(cards.worthy(""))

    def test_summary_and_sections(self):
        self.assertEqual(cards.summary(LONG), "结论：可以合并。")
        self.assertEqual(cards.summary("## 标题\n内容"), "标题")
        self.assertEqual(cards.summary("↩"), "")
        secs = cards.sections("**小标题**\n- `**x**` 和 **粗**\n  - 子项\n| a | b |\n|---|---|\n```\ncode\n```\n↩")
        kinds = [k for k, _ in secs[0]["body"]]
        self.assertEqual(kinds, ["h4", "li0", "li1", "row", "pre"])
        self.assertEqual(secs[0]["body"][1][1], "**x** 和 粗")

    @unittest.skipUnless(cards._font_path(), "没有中文字体")
    def test_render_png(self):
        png = cards.render(LONG, "主人助手", "2026-12-06 21:00", "浮汐", "fuxi-bridge")
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertIsNone(cards.render("字\n" * 3000 + "- x\n" * 2000, "主人助手"))

    @unittest.skipUnless(cards._font_path(), "没有中文字体")
    def test_closing_punctuation_never_starts_a_line(self):
        text = "有问题或想法随时在群里说，@我也行，我 24 小时在线，都会整理给作者。"
        full = cards._font(27).getlength(text)
        lines = cards._wrap(text, 27, int(full - cards._font(27).getlength("。") / 2))
        self.assertEqual(len(lines), 1, "只差一个句号：挂在行尾，不单独起一行")
        for w in range(200, 900, 37):
            self.assertTrue(all(ln[0] not in cards.NO_LINE_START for ln in cards._wrap(text * 3, 27, w * 2)))

    def test_owner_reply_sends_card_then_summary(self):
        b = make_bridge()
        with mock.patch.object(cards, "render", return_value=b"\x89PNG\r\n\x1a\nxx"):
            out = b._card_reply("wxid_owner", LONG)
        self.assertEqual(out, "结论：可以合并。")
        self.assertEqual(len(b.sent), 1)
        self.assertTrue(os.path.exists(b.sent[0].image))
        self.assertEqual(b.sent[0].source, "control")

    def test_short_or_failed_card_keeps_text(self):
        b = make_bridge()
        self.assertEqual(b._card_reply("wxid_owner", "好的"), "好的")
        self.assertEqual(b._card_reply("g@chatroom", LONG), LONG)
        with mock.patch.object(cards, "render", return_value=None):
            self.assertEqual(b._card_reply("wxid_owner", LONG), LONG)
        with mock.patch.object(cards, "render", side_effect=RuntimeError("boom")):
            self.assertEqual(b._card_reply("wxid_owner", LONG), LONG)
        self.assertEqual(b.sent, [])
        b = make_bridge(fail_image=True)
        with mock.patch.object(cards, "render", return_value=b"\x89PNG\r\n\x1a\nxx"):
            self.assertEqual(b._card_reply("wxid_owner", LONG), LONG)

    def test_title_follows_content(self):
        self.assertEqual(cards.title(LONG), "现在的情况")
        self.assertEqual(cards.title("## 结论\n- a\n## 待合并的 PR\n- b"), "待合并的 PR")
        fb = "最近 7 天的反馈（/fb 编号 看详情，/fix 编号 [mac|win] [fg] 修复，/ignore 编号）：\nFB-61 [建议] x"
        self.assertEqual(cards.title(fb), "最近 7 天的反馈")
        self.assertEqual(cards.title("（你在「群」@ 我的，结果私聊给你）\n自动驾驶：在修 2 个"), "自动驾驶")
        self.assertEqual(cards.title("这是一段特别特别长的第一句话没有任何标点所以不像标题"), "浮汐")
        self.assertEqual(cards.summary(fb), "", "只是引出列表的表头：卡片里有了，不单发")

    def test_card_uses_given_title(self):
        b = make_bridge()
        with mock.patch.object(cards, "render", return_value=b"\x89PNG\r\n\x1a\nxx") as r:
            b._card_reply("wxid_owner", LONG, "群反馈")
            self.assertEqual(r.call_args[0][1], "群反馈")
            b._card_reply("wxid_owner", LONG)
            self.assertEqual(r.call_args[0][1], "现在的情况")
            self.assertNotIn("主人助手", [c[0][1] for c in r.call_args_list])

    def test_command_titles(self):
        self.assertEqual(control.title_of("/fb"), "群反馈")
        self.assertEqual(control.title_of("/反馈 FB-61"), "FB-61")
        self.assertEqual(control.title_of("/fb 61"), "FB-61")
        self.assertEqual(control.title_of("/fb 摘要"), "反馈摘要")
        self.assertEqual(control.title_of("/自动驾驶"), "自动驾驶")
        self.assertEqual(control.title_of("/暂停"), "")
        self.assertEqual(control.title_of(""), "")
        self.assertTrue(set(control.TITLES) <= set(control.COMMANDS.values()))

    def test_long_command_reply_goes_out_as_card(self):
        b = make_bridge()
        b._control_hashes = []
        b.control = mock.Mock()
        b.control.handle.return_value = LONG
        with mock.patch.object(cards, "render", return_value=b"\x89PNG\r\n\x1a\nxx") as r:
            b._run_command("/fb", reply_to="wxid_owner")
        self.assertEqual(r.call_args[0][1], "群反馈")
        self.assertEqual([bool(j.image) for j in b.sent], [True, False])
        self.assertEqual(b.sent[1].text, "结论：可以合并。")
        b = make_bridge()
        b._control_hashes = []
        b.control = mock.Mock()
        b.control.handle.return_value = "已暂停"
        b._run_command("/暂停", reply_to="wxid_owner")
        self.assertEqual([j.text for j in b.sent], ["已暂停"])

    def test_list_header_is_not_sent_alone_after_the_card(self):
        """12-07 13:22「看看群反馈」：发完卡片又单发了一行「最近 7 天的反馈（/fb 编号 看详情…）：」。"""
        listing = ("最近 7 天的反馈（/fb 编号 看详情，/fix 编号 [mac|win] [fg] 修复，/ignore 编号）：\n"
                   + "\n".join(f"FB-{60 + i} [问题] 第 {i} 条：岛收起后弹出的选项窗口没跟着收起 → issue #{1500 + i}" for i in range(16)))
        b = make_bridge()
        with mock.patch.object(cards, "render", return_value=b"\x89PNG\r\n\x1a\nxx"):
            out = b._card_reply("wxid_owner", listing, "群反馈")
        self.assertTrue(cards.nothing_more(out))
        b = make_bridge()
        b._control_hashes = []
        b.control = mock.Mock()
        b.control.handle.return_value = listing
        with mock.patch.object(cards, "render", return_value=b"\x89PNG\r\n\x1a\nxx"):
            b._run_command("/fb", reply_to="wxid_owner")
        self.assertEqual([bool(j.image) for j in b.sent], [True], "只发卡片")
        # 画不出卡片：整段文字照发
        b = make_bridge()
        b._control_hashes = []
        b.control = mock.Mock()
        b.control.handle.return_value = listing
        with mock.patch.object(cards, "render", return_value=None):
            b._run_command("/fb", reply_to="wxid_owner")
        self.assertEqual([j.text for j in b.sent], [listing])
        self.assertFalse(cards.nothing_more("反馈群：浮屿用户交流群；68 条（待处理 9）"))

    def test_owner_agent_tool_titles(self):
        self.assertTrue(set(TOOL_TITLES) <= set(TOOLS))
        a = object.__new__(OwnerAgent)
        self.assertEqual(a.card_title("wxid_owner"), "")
        a._card_titles = {"wxid_owner": "群反馈"}
        self.assertEqual(a.card_title("wxid_owner"), "群反馈")
        self.assertEqual(a.card_title("wxid_owner"), "")

    def test_save_keeps_recent(self):
        d = tempfile.mkdtemp()
        for _ in range(5):
            cards.save(d, "owner", b"x", keep=3)
        self.assertLessEqual(len(os.listdir(d)), 3)


if __name__ == "__main__":
    unittest.main()
