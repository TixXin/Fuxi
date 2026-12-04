"""反馈自动驾驶（服务器侧）：领活队列、回写结果、私聊卡片、/做 /别做 /autopilot。"""

import os
import tempfile
import time
import unittest

from fuxi_bridge import autopilot as ap_mod
from fuxi_bridge import control, handlers, settings
from fuxi_bridge import feedback as fb

NOW = time.mktime((2026, 12, 4, 12, 0, 0, 0, 0, -1))


def item(iid=51, **kw):
    base = {"id": iid, "category": "suggestion", "title": "右键菜单风格不搭且没有暗黑模式", "detail": "",
            "platform": "", "status": "new", "first_seen": NOW - 3600, "last_seen": NOW - 3600, "count": 1,
            "reporters": [{"wxid": "u1", "name": "小明"}], "quotes": ["04:54 小明：右键风格有点不搭"],
            "issue": None, "chats": ["g@chatroom"]}
    return {**base, **kw}


class FakeBridge:
    def __init__(self, items):
        d = tempfile.mkdtemp()
        self.cfg = settings.Settings(os.path.join(d, "settings.json"), {})
        self.feedback = fb.Feedback(os.path.join(d, "feedback"), complete=None, fuyu=None)
        self.feedback.items = items
        self.sent = []
        self.fuyu = type("F", (), {"repo": "TixXin/Fuyu"})()
        self.autopilot = ap_mod.Autopilot(self, os.path.join(d, "autopilot.json"))

    def notify_owner(self, text):
        self.sent.append(text)
        return True


TRIAGE = {"kind": "ux", "decision": "propose", "risk": "low", "effort": "S", "confidence": 0.8,
          "product_call": True, "reason": "菜单配色要你定", "plan": ["菜单跟随暗色主题", "加回归截图"],
          "reply_draft": "记下了", "extra": "x" * 5000}


class QueueTest(unittest.TestCase):
    def test_new_items_need_triage_questions_and_old_ones_do_not(self):
        b = FakeBridge([item(51), item(50, category="question"), item(49, last_seen=NOW - 5 * 86400),
                        item(48, status="fixed")])
        q = b.autopilot.queue(NOW)
        self.assertEqual(q["mode"], "triage")
        self.assertEqual([r["id"] for r in q["triage"]], [51])
        self.assertEqual(q["work"], [])
        self.assertIn(".github/", q["deny_paths"])

    def test_off_mode_hands_out_nothing(self):
        b = FakeBridge([item()])
        b.cfg.set("autopilot_mode", "off")
        self.assertEqual(b.autopilot.queue(NOW)["triage"], [])

    def test_reopened_after_triage_is_triaged_again(self):
        it = item(status="reopened", reopened_at=NOW - 60, autopilot={"triaged_at": NOW - 7200, "stage": "triaged"})
        self.assertEqual([r["id"] for r in FakeBridge([it]).autopilot.queue(NOW)["triage"]], [51])


class RecordTest(unittest.TestCase):
    def test_triage_is_cleaned_stored_and_sent_as_card(self):
        b = FakeBridge([item()])
        ap = b.autopilot.record(51, {"event": "triage", "triage": TRIAGE, "gate": "propose"}, now=NOW)
        self.assertNotIn("extra", ap["triage"])
        self.assertEqual(ap["gate"], "propose")
        self.assertEqual(b.autopilot.queue(NOW)["triage"], [])
        card = b.sent[-1]
        self.assertIn("FB-51 分诊：先问你", card)
        self.assertIn("涉及取舍", card)
        self.assertIn("/做 51", card)
        self.assertIn("1. 菜单跟随暗色主题", card)

    def test_gate_override_is_explained(self):
        b = FakeBridge([item()])
        b.autopilot.record(51, {"event": "triage", "triage": {**TRIAGE, "decision": "auto_fix"}, "gate": "propose",
                                "gate_why": ["涉及设计取舍"]}, now=NOW)
        self.assertIn("规则拦下：涉及设计取舍", b.sent[-1])

    def test_auto_fix_waits_for_pr_mode(self):
        b = FakeBridge([item()])
        b.autopilot.record(51, {"event": "triage", "triage": {**TRIAGE, "decision": "auto_fix"}, "gate": "auto_fix"},
                           now=NOW)
        self.assertIn("回 /做 51 才开工", b.sent[-1])
        self.assertEqual(b.autopilot.queue(NOW)["work"], [])
        b.cfg.set("autopilot_mode", "pr")
        self.assertEqual([r["id"] for r in b.autopilot.queue(NOW)["work"]], [51])

    def test_start_pr_stuck(self):
        b = FakeBridge([item(), item(52)])
        b.autopilot.record(51, {"event": "start", "branch": "autopilot/fb-51"}, now=NOW)
        it = b.feedback.get(51)
        self.assertEqual(it["status"], "in_progress")
        self.assertEqual(it["claimed_by"], "autopilot")
        self.assertEqual(b.autopilot.started_today(NOW), 1)
        b.autopilot.record(51, {"event": "pr", "pr": 1440, "url": "https://x/1440", "review": "approve"}, now=NOW)
        self.assertEqual(it["agent_pr"], 1440)
        self.assertIn("draft PR #1440", b.sent[-1])
        b.autopilot.record(52, {"event": "start"}, now=NOW)
        b.autopilot.record(52, {"event": "stuck", "reason": "复现不了"}, now=NOW)
        self.assertEqual(b.feedback.get(52)["status"], "new")
        self.assertIn("没修成：复现不了", b.sent[-1])

    def test_stale_run_can_be_picked_up_again(self):
        it = item(status="in_progress", autopilot={"stage": "running", "started_at": NOW - 4 * 3600})
        self.assertEqual([r["id"] for r in FakeBridge([it]).autopilot.queue(NOW)["work"]], [51])

    def test_unknown_event(self):
        with self.assertRaises(ValueError):
            FakeBridge([item()]).autopilot.record(51, {"event": "merge"})


class CommandTest(unittest.TestCase):
    def test_approve_and_reject(self):
        b = FakeBridge([item()])
        self.assertIn("排上了", b.autopilot.approve("FB-51 菜单用系统色", go=True))
        self.assertEqual(b.feedback.get(51)["autopilot"]["note"], "菜单用系统色")
        self.assertEqual([r["id"] for r in b.autopilot.queue(NOW)["work"]], [51])
        self.assertIn("不自动处理", b.autopilot.approve("51", go=False))
        self.assertEqual(b.autopilot.queue(NOW)["work"], [])

    def test_pause_resume_mode(self):
        b = FakeBridge([item()])
        b.autopilot.command("模式 pr")
        self.assertEqual(b.cfg.get("autopilot_mode"), "pr")
        b.autopilot.command("暂停")
        self.assertEqual(b.cfg.get("autopilot_mode"), "off")
        self.assertIn("先 /autopilot 恢复", b.autopilot.approve("51"))
        self.assertIn("分诊并自动出 PR", b.autopilot.command("恢复"))
        self.assertIn("自动驾驶：分诊并自动出 PR", b.autopilot.command(""))

    def test_commands_registered(self):
        for c in ("/autopilot", "/自动驾驶", "/做", "/别做"):
            self.assertIn(c, control.COMMANDS)
            self.assertTrue(hasattr(control.Control, control.COMMANDS[c]))


class HandlerTest(unittest.TestCase):
    def test_row_carries_autopilot_and_errors_map(self):
        b = FakeBridge([item(autopilot={"gate": "propose"})])
        self.assertEqual(handlers.feedback_get(b, 51)["autopilot"], {"gate": "propose"})
        with self.assertRaises(handlers.HandlerError):
            handlers.feedback_autopilot(b, 51, "autopilot", {"event": "nope"})
        with self.assertRaises(handlers.HandlerError):
            handlers.feedback_autopilot(b, 99, "autopilot", {"event": "start"})


if __name__ == "__main__":
    unittest.main()
