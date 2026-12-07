import os
import tempfile
import unittest
from unittest import mock

from fuxi_bridge import cards
from fuxi_bridge.app import Bridge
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

    def test_save_keeps_recent(self):
        d = tempfile.mkdtemp()
        for _ in range(5):
            cards.save(d, "owner", b"x", keep=3)
        self.assertLessEqual(len(os.listdir(d)), 3)


if __name__ == "__main__":
    unittest.main()
