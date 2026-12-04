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
    def __init__(self, items, gh_issues=None, gh_fixes=None, feedback_groups=None):
        d = tempfile.mkdtemp()
        self.cfg = settings.Settings(os.path.join(d, "settings.json"), {})
        self.feedback = fb.Feedback(os.path.join(d, "feedback"), complete=None, fuyu=None)
        self.feedback.items = items
        self.sent = []
        self.sent_jobs = []
        self._feedback_groups = set(feedback_groups or ())
        if self._feedback_groups:
            self.cfg.set("feedback_groups", sorted(self._feedback_groups))
        _fixes = dict(gh_fixes or {})
        _issues = {int(i["number"]): i for i in (gh_issues or [])}
        self.fuyu = type("F", (), {
            "repo": "TixXin/Fuyu",
            "issues": _issues,
            "fixes_for": staticmethod(lambda num: list(_fixes.get(int(num), []))),
        })()
        self.autopilot = ap_mod.Autopilot(self, os.path.join(d, "autopilot.json"))
        self.autopilot.sync_send = True
        self.send_ok = True

    def is_feedback_group(self, chat):
        return chat in self._feedback_groups

    def notify_owner(self, text, now=None):
        self.sent.append(text)
        return True

    def owner_chat(self):
        return "wxid_me"

    def send(self, job):
        job.ok = self.send_ok
        job.error = "" if self.send_ok else "微信掉线"
        if self.send_ok:
            self.sent.append(job.text)
            self.sent_jobs.append(job)
        return job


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
        self.assertIn("回 /做 51 开工，1 分钟没回复就按推荐方案自动开工", b.sent[-1])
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


class OutboxTest(unittest.TestCase):
    def test_failed_send_is_kept_and_retried_when_mac_polls(self):
        b = FakeBridge([item()])
        b.cfg.set("autopilot_auto_go", 0)
        b.send_ok = False
        b.autopilot.record(51, {"event": "triage", "triage": TRIAGE, "gate": "propose"}, now=NOW)
        self.assertEqual(b.sent, [])
        self.assertEqual(len(b.feedback.get(51)["autopilot"]["outbox"]), 1)
        b.send_ok = True
        b.autopilot.queue(NOW + 30)
        self.assertEqual(b.sent, [], "60 秒内不急着补发")
        b.autopilot.queue(NOW + 120)
        self.assertIn("FB-51 分诊：先问你", b.sent[-1])
        ap = b.feedback.get(51)["autopilot"]
        self.assertEqual(ap["outbox"], [])
        self.assertTrue(ap["notified_at"])
        b.autopilot.queue(NOW + 300)
        self.assertEqual(len(b.sent), 1, "送达后不重发")

    def test_card_triaged_before_outbox_existed_is_resent_once(self):
        it = item(autopilot={"stage": "triaged", "gate": "propose", "triage": TRIAGE, "triaged_at": NOW - 600})
        b = FakeBridge([it])
        b.cfg.set("autopilot_auto_go", 0)
        b.autopilot.queue(NOW)
        self.assertEqual(b.sent, [])
        b.autopilot.queue(NOW + 120)
        self.assertEqual(len(b.sent), 1)
        b.autopilot.queue(NOW + 400)
        self.assertEqual(len(b.sent), 1)

    def test_outside_notify_hours_goes_to_the_owner_queue(self):
        b = FakeBridge([item()])
        b.cfg.set("owner_notify_hours", "09:00-10:00")
        b.autopilot.record(51, {"event": "stuck", "reason": "复现不了"}, now=NOW)
        self.assertIn("没修成", b.sent[-1])
        self.assertEqual(b.feedback.get(51)["autopilot"]["outbox"], [])


class MergeTest(unittest.TestCase):
    def pr_item(self, b, auto=True):
        b.autopilot.record(51, {"event": "start", "branch": "autopilot/fb-51"}, now=NOW)
        b.autopilot.record(51, {"event": "pr", "pr": 1440, "url": "https://x/1440", "auto_merge": auto,
                                "why_manual": "" if auto else "这条是你批准的方案，要你看过再合"}, now=NOW)

    def test_merge_and_beta_modes_also_fix(self):
        b = FakeBridge([item(autopilot={"gate": "auto_fix", "stage": "triaged"})])
        for mode in ("merge", "beta"):
            b.cfg.set("autopilot_mode", mode)
            self.assertEqual([r["id"] for r in b.autopilot.queue(NOW)["work"]], [51])

    def test_pr_text_says_whether_auto_merge_is_on(self):
        b = FakeBridge([item()])
        self.pr_item(b, auto=True)
        self.assertIn("已开自动合并", b.sent[-1])
        b2 = FakeBridge([item()])
        self.pr_item(b2, auto=False)
        self.assertIn("回「合并」", b2.sent[-1])
        self.assertIn("要你看过再合", b2.sent[-1])

    def test_watch_then_merged_marks_fixed(self):
        b = FakeBridge([item()])
        b.cfg.set("autopilot_mode", "beta")
        self.pr_item(b)
        q = b.autopilot.queue(NOW + 60)
        self.assertEqual(q["watch"], [{"id": 51, "pr": 1440, "auto_merge": True, "ci_failed": False, "merge_go": False}])
        b.autopilot.record(51, {"event": "merged", "sha": "abc123"}, now=NOW + 600)
        it = b.feedback.get(51)
        self.assertEqual(it["status"], "fixed")
        self.assertEqual(it["agent_pr"], 1440)
        self.assertIn("随下一班 beta", b.sent[-1])
        q = b.autopilot.queue(NOW + 700)
        self.assertEqual(q["watch"], [])
        self.assertEqual(q["merged"][0]["sha"], "abc123")
        self.assertIn("已经合并", b.autopilot.approve("51"))
        self.assertIn("已合并、等发版：FB-51→#1440", b.autopilot.status(NOW + 700))

    def test_ci_failed_reported_once_and_closed_reopens(self):
        b = FakeBridge([item()])
        self.pr_item(b)
        b.autopilot.record(51, {"event": "ci_failed", "checks": "rust-windows"}, now=NOW + 60)
        self.assertIn("CI 没过：rust-windows", b.sent[-1])
        self.assertTrue(b.autopilot.queue(NOW + 120)["watch"][0]["ci_failed"])
        b.autopilot.record(51, {"event": "closed"}, now=NOW + 200)
        self.assertEqual(b.feedback.get(51)["status"], "new")
        self.assertIn("被关掉了", b.sent[-1])
        self.assertEqual(b.autopilot.queue(NOW + 300)["watch"], [])


class BetaTest(unittest.TestCase):
    def test_due_only_in_beta_mode_after_the_time_once_a_day(self):
        b = FakeBridge([item()])
        evening = NOW + 9 * 3600 + 5 * 60          # 21:05
        self.assertFalse(b.autopilot.queue(evening)["beta_due"], "不是 beta 模式")
        b.cfg.set("autopilot_mode", "beta")
        self.assertFalse(b.autopilot.queue(NOW)["beta_due"], "12:00 还没到 21:00")
        self.assertTrue(b.autopilot.queue(evening)["beta_due"])
        b.autopilot.beta({"event": "skipped", "text": "没有新修复"}, now=evening)
        self.assertFalse(b.autopilot.queue(evening + 60)["beta_due"], "今天已经决定过了")
        self.assertEqual(b.sent, [], "没修复的不发就不打扰")
        self.assertTrue(b.autopilot.queue(evening + 86400)["beta_due"], "第二天再来")

    def test_skip_with_reason_and_release_marks_items(self):
        b = FakeBridge([item()])
        b.cfg.set("autopilot_mode", "beta")
        b.autopilot.beta({"event": "skipped", "tell": True, "text": "main 上有 3 个你的提交"}, now=NOW)
        self.assertIn("今天的自动 beta 不发：main 上有 3 个你的提交", b.sent[-1])
        b.autopilot.beta({"event": "released", "tag": "v0.3.16-beta.3", "items": [51]}, now=NOW + 60)
        self.assertEqual(b.feedback.get(51)["autopilot"]["released_in"], "v0.3.16-beta.3")
        self.assertIn("自动 beta v0.3.16-beta.3 已发布，带上了 FB-51", b.sent[-1])
        self.assertIn("上一班", b.autopilot.status(NOW + 60))
        b.autopilot.beta({"event": "failed", "tag": "v0.3.16-beta.4", "text": "冒烟测试没过"}, now=NOW + 120)
        self.assertIn("没发成：冒烟测试没过", b.sent[-1])
        with self.assertRaises(ValueError):
            b.autopilot.beta({"event": "publish"})

    def test_beta_time_setting_is_validated(self):
        b = FakeBridge([item()])
        with self.assertRaises(ValueError):
            b.cfg.set("autopilot_beta_time", "晚上九点")
        b.cfg.set("autopilot_beta_time", "22:30")


class AutoGoTest(unittest.TestCase):
    def triaged(self, b, gate="propose", now=NOW):
        b.autopilot.record(51, {"event": "triage", "triage": TRIAGE, "gate": gate}, now=now)

    def test_unanswered_card_starts_after_a_minute(self):
        b = FakeBridge([item()])
        self.triaged(b)
        self.assertIn("1 分钟没回复就按推荐方案自动开工", b.sent[-1])
        self.assertEqual(b.autopilot.queue(NOW + 30)["work"], [], "还没到 1 分钟")
        q = b.autopilot.queue(NOW + 61)
        self.assertEqual([r["id"] for r in q["work"]], [51])
        ap = b.feedback.get(51)["autopilot"]
        self.assertTrue(ap["auto_go"])
        self.assertIn("按分诊推荐的方案做", ap["note"])
        self.assertIn("等了 1 分钟没回复，按推荐方案开工了", b.sent[-1])
        b.autopilot.queue(NOW + 120)
        self.assertEqual(sum("开工了" in t for t in b.sent), 1, "只通知一次")

    def test_reply_wins(self):
        b = FakeBridge([item()])
        self.triaged(b)
        b.autopilot.approve("51", go=False)
        self.assertEqual(b.autopilot.queue(NOW + 120)["work"], [])
        b2 = FakeBridge([item()])
        self.triaged(b2)
        b2.autopilot.approve("51 用系统色", go=True)
        b2.autopilot.queue(NOW + 120)
        self.assertEqual(b2.feedback.get(51)["autopilot"]["note"], "用系统色")
        self.assertFalse(b2.feedback.get(51)["autopilot"].get("auto_go"))

    def test_not_for_reply_or_needs_info_and_off_when_zero(self):
        b = FakeBridge([item()])
        self.triaged(b, gate="reply")
        self.assertEqual(b.autopilot.queue(NOW + 600)["work"], [])
        b2 = FakeBridge([item()])
        b2.cfg.set("autopilot_auto_go", 0)
        self.triaged(b2)
        self.assertNotIn("自动开工", b2.sent[-1])
        self.assertEqual(b2.autopilot.queue(NOW + 600)["work"], [])

    def test_triage_mode_auto_fix_also_starts(self):
        b = FakeBridge([item()])
        self.triaged(b, gate="auto_fix")
        self.assertIn("1 分钟没回复就按推荐方案自动开工", b.sent[-1])
        self.assertEqual([r["id"] for r in b.autopilot.queue(NOW + 90)["work"]], [51])

    def test_night_card_counts_from_when_it_goes_out(self):
        b = FakeBridge([item()])
        b.cfg.set("owner_notify_hours", "09:00-10:00")
        self.triaged(b)                                     # 12:00，时段外：进暂存
        ap = b.feedback.get(51)["autopilot"]
        self.assertTrue(ap["card_queued_at"])
        self.assertFalse(ap.get("notified_at"))
        self.assertEqual(b.autopilot.queue(NOW + 3600)["work"], [], "人还没看到")
        morning = NOW + 21 * 3600 + 5 * 60                  # 第二天 09:05
        self.assertEqual(b.autopilot.queue(morning)["work"], [], "刚发出去，开始计时")
        self.assertEqual([r["id"] for r in b.autopilot.queue(morning + 61)["work"]], [51])


class SilenceMergeTest(unittest.TestCase):
    def pr(self, b, auto=False, now=NOW):
        b.autopilot.record(51, {"event": "start", "branch": "autopilot/fb-51"}, now=now)
        b.autopilot.record(51, {"event": "pr", "pr": 1454, "url": "https://x/1454", "auto_merge": auto,
                                "why_manual": "" if auto else "这条是你批准的方案，要你看过再合"}, now=now)

    def watch(self, b, now):
        return b.autopilot.queue(now)["watch"][0]

    def test_unanswered_pr_notice_turns_on_auto_merge(self):
        b = FakeBridge([item()])
        self.pr(b)
        self.assertIn("1 分钟没回复就开自动合并（CI 全过才合）；不想合回 /别合 51", b.sent[-1])
        self.assertFalse(self.watch(b, NOW + 30)["merge_go"])
        self.assertTrue(self.watch(b, NOW + 61)["merge_go"])
        b.autopilot.record(51, {"event": "auto_merge_on"}, now=NOW + 90)
        w = self.watch(b, NOW + 120)
        self.assertTrue(w["auto_merge"])
        self.assertFalse(w["merge_go"])
        self.assertIn("开了自动合并", b.sent[-1])

    def test_hold_and_reject_stop_it(self):
        b = FakeBridge([item()])
        self.pr(b)
        self.assertIn("不自动合并", b.autopilot.hold_merge("51"))
        self.assertFalse(self.watch(b, NOW + 120)["merge_go"])
        b2 = FakeBridge([item()])
        self.pr(b2)
        b2.autopilot.approve("51", go=False)
        self.assertFalse(self.watch(b2, NOW + 120)["merge_go"])
        self.assertIn("现在没有等合并的 PR", FakeBridge([item()]).autopilot.hold_merge("51"))
        self.assertIn("/别合", control.COMMANDS)

    def test_already_auto_merging_or_disabled(self):
        b = FakeBridge([item()])
        self.pr(b, auto=True)
        self.assertNotIn("/别合", b.sent[-1])
        self.assertFalse(self.watch(b, NOW + 120)["merge_go"])
        b2 = FakeBridge([item()])
        b2.cfg.set("autopilot_merge_wait", 0)
        self.pr(b2)
        self.assertFalse(self.watch(b2, NOW + 600)["merge_go"])

    def test_failure_reported_and_not_retried(self):
        b = FakeBridge([item()])
        self.pr(b)
        self.watch(b, NOW + 61)
        b.autopilot.record(51, {"event": "auto_merge_failed", "error": "仓库没开自动合并"}, now=NOW + 70)
        self.assertIn("没开成自动合并：仓库没开自动合并", b.sent[-1])
        self.assertFalse(self.watch(b, NOW + 300)["merge_go"])


class DeciderTest(unittest.TestCase):
    def triaged(self, b, verdict, choice=""):
        b.autopilot.record(51, {"event": "triage", "triage": TRIAGE, "gate": "propose",
                                "decided": {"verdict": verdict, "reason": "小改动，跟主题走", "choice": choice}}, now=NOW)

    def test_go_starts_now_with_the_chosen_option(self):
        b = FakeBridge([item()])
        self.triaged(b, "go", "只改岛屿右键菜单，托盘卡片不动")
        self.assertIn("🧠 决策 agent：开工。小改动，跟主题走", b.sent[-1])
        self.assertIn("选的方案：只改岛屿右键菜单", b.sent[-1])
        self.assertEqual([r["id"] for r in b.autopilot.queue(NOW + 1)["work"]], [51])
        self.assertEqual(b.feedback.get(51)["autopilot"]["note"], "只改岛屿右键菜单，托盘卡片不动")

    def test_skip_and_hold(self):
        b = FakeBridge([item()])
        self.triaged(b, "skip")
        self.assertIn("不做了", b.sent[-1])
        self.assertEqual(b.autopilot.queue(NOW + 600)["work"], [])
        b2 = FakeBridge([item()])
        self.triaged(b2, "hold")
        self.assertIn("这条要你定", b2.sent[-1])
        self.assertNotIn("自动开工", b2.sent[-1])
        self.assertEqual(b2.autopilot.queue(NOW + 600)["work"], [], "hold 不走 1 分钟自动开工")
        b2.autopilot.approve("51")
        self.assertEqual([r["id"] for r in b2.autopilot.queue(NOW + 601)["work"]], [51])

    def test_merge_hold_blocks_silence_merge(self):
        b = FakeBridge([item()])
        b.autopilot.record(51, {"event": "pr", "pr": 1454, "auto_merge": False, "decided_merge": "hold",
                                "decided_reason": "改动超出反馈范围"}, now=NOW)
        self.assertIn("🧠 决策 agent：要你定。改动超出反馈范围", b.sent[-1])
        self.assertNotIn("/别合", b.sent[-1])
        self.assertFalse(b.autopilot.queue(NOW + 300)["watch"][0]["merge_go"])


class CiRepairTest(unittest.TestCase):
    def pr(self, b):
        b.autopilot.record(51, {"event": "pr", "pr": 1454, "auto_merge": True}, now=NOW)

    def test_failure_queues_a_repair_and_rounds_are_capped(self):
        b = FakeBridge([item()])
        self.pr(b)
        b.autopilot.record(51, {"event": "ci_failed", "checks": "regression (2/3)"}, now=NOW + 60)
        self.assertIn("Mac 自动处理第 1 轮", b.sent[-1])
        self.assertEqual([r["id"] for r in b.autopilot.queue(NOW + 70)["work"]], [51])
        b.autopilot.record(51, {"event": "ci_fix_start"}, now=NOW + 80)
        self.assertEqual(b.autopilot.queue(NOW + 90)["work"], [], "在修就不再派")
        b.autopilot.record(51, {"event": "ci_rerun", "reason": "浏览器没启动，和改动无关"}, now=NOW + 100)
        self.assertIn("CI 第 1 轮：重跑了失败的任务", b.sent[-1])
        self.assertFalse(b.autopilot.queue(NOW + 110)["watch"][0]["ci_failed"], "清掉后才能再报")
        b.autopilot.record(51, {"event": "ci_failed", "checks": "frontend"}, now=NOW + 200)
        b.autopilot.record(51, {"event": "ci_fix_start"}, now=NOW + 210)
        b.autopilot.record(51, {"event": "ci_fix_pushed", "reason": "快照跟着改"}, now=NOW + 220)
        self.assertIn("CI 第 2 轮：改了代码推到同一个 PR", b.sent[-1])
        b.autopilot.record(51, {"event": "ci_failed", "checks": "frontend"}, now=NOW + 300)
        self.assertIn("已经自动处理 2 轮还没过", b.sent[-1])
        self.assertEqual(b.autopilot.queue(NOW + 310)["work"], [])

    def test_gave_up_and_stale_fix_is_picked_again(self):
        b = FakeBridge([item()])
        self.pr(b)
        b.autopilot.record(51, {"event": "ci_failed", "checks": "rust"}, now=NOW)
        b.autopilot.record(51, {"event": "ci_fix_start"}, now=NOW + 10)
        self.assertEqual([r["id"] for r in b.autopilot.queue(NOW + 4 * 3600)["work"]], [51], "修到一半断了")
        b.autopilot.record(51, {"event": "ci_gave_up", "reason": "方案本身不对"}, now=NOW + 4 * 3600)
        self.assertIn("CI 不自动修了：方案本身不对", b.sent[-1])
        self.assertEqual(b.autopilot.queue(NOW + 5 * 3600)["work"], [])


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


def gh_issue(num=1234, **kw):
    base = {
        "number": num,
        "title": "深色模式下设置页分割线看不清",
        "body": "在 macOS 深色模式下，设置页分割线对比度太低",
        "state": "open",
        "labels": ["bug"],
        "user": "alice",
        "created_at": "2026-12-03T10:00:00Z",
        "updated_at": "2026-12-03T10:00:00Z",
        "html_url": f"https://github.com/TixXin/Fuyu/issues/{num}",
        "comments": 0,
    }
    return {**base, **kw}


class GitHubIssueTest(unittest.TestCase):
    def test_gh_issues_enter_triage_queue_and_filters_apply(self):
        issues = [
            gh_issue(1234),
            gh_issue(1235, labels=["from-wechat"]),
            gh_issue(1236, labels=["wontfix"]),
            gh_issue(1237, labels=["fixed-in-beta"]),
            gh_issue(1238, user="dependabot[bot]"),
            gh_issue(1239, created_at="2026-11-01T00:00:00Z", updated_at="2026-11-01T00:00:00Z"),
            gh_issue(1240),  # 已有 FB-51 关联
            gh_issue(1241),  # 已有 PR
            gh_issue(1242, state="closed"),
            gh_issue(1243, user="TixXin"),
            gh_issue(1244, user="tixxin"),
        ]
        b = FakeBridge(
            [item(51, issue=1240, status="fixed")],
            gh_issues=issues,
            gh_fixes={1241: [{"number": 1500, "state": "open"}]},
        )
        q = b.autopilot.queue(NOW)
        self.assertEqual([(r["source"], r["id"]) for r in q["triage"]], [("github", 1234)])
        self.assertEqual(q["triage"][0]["code"], "GH-1234")
        b.cfg.set("autopilot_github_issues", False)
        self.assertEqual(b.autopilot.queue(NOW)["triage"], [])

    def test_gh_full_lifecycle_and_owner_commands(self):
        b = FakeBridge([item(51)], gh_issues=[gh_issue(1234)])
        b.cfg.set("autopilot_mode", "beta")
        b.autopilot.record_gh(1234, {"event": "triage", "triage": TRIAGE, "gate": "propose"}, now=NOW)
        self.assertIn("GH-1234 分诊：先问你", b.sent[-1])
        self.assertIn("/做 #1234", b.sent[-1])
        b.autopilot.record_gh(1234, {"event": "gh_replied"}, now=NOW + 5)
        self.assertTrue(b.autopilot.get_gh(1234)["autopilot"]["gh_replied"])

        reply = b.autopilot.approve("#1234 用柔和边框色", go=True)
        self.assertIn("GH-1234", reply)
        q = b.autopilot.queue(NOW + 10)
        self.assertEqual([(r["source"], r["id"]) for r in q["work"]], [("github", 1234)])
        self.assertEqual(b.autopilot.get_gh(1234)["autopilot"]["note"], "用柔和边框色")

        b.autopilot.record_gh(1234, {"event": "start", "branch": "autopilot/gh-1234"}, now=NOW + 20)
        self.assertEqual(b.autopilot.started_today(NOW + 20), 1)
        b.autopilot.record_gh(1234, {"event": "pr", "pr": 1501, "url": "https://x/1501",
                                     "auto_merge": False, "reviewed_sha": "sha1111"}, now=NOW + 30)
        w = b.autopilot.queue(NOW + 40)["watch"][0]
        self.assertEqual(w["source"], "github")
        self.assertEqual(w["id"], 1234)
        self.assertEqual(w["reviewed_sha"], "sha1111")

        self.assertIn("GH-1234", b.autopilot.hold_merge("GH-1234"))
        self.assertFalse(b.autopilot.queue(NOW + 200)["watch"][0]["merge_go"])

        b.autopilot.record_gh(1234, {"event": "ci_fix_pushed", "reviewed_sha": "sha2222", "reason": "修单测"},
                              now=NOW + 210)
        self.assertEqual(b.autopilot.queue(NOW + 220)["watch"][0]["reviewed_sha"], "sha2222")

        b.autopilot.record_gh(1234, {"event": "merged", "sha": "merge999"}, now=NOW + 300)
        q = b.autopilot.queue(NOW + 310)
        self.assertEqual(q["watch"], [])
        self.assertEqual(q["merged"][0], {
            "id": 1234,
            "source": "github",
            "issue": 1234,
            "pr": 1501,
            "sha": "merge999",
            "title": "深色模式下设置页分割线看不清",
        })
        self.assertIn("GH-1234→#1501", b.autopilot.status(NOW + 310))

        b.autopilot.beta({"event": "released", "tag": "v0.3.16-beta.3", "items": [51], "gh_items": [1234]},
                         now=NOW + 400)
        self.assertEqual(b.feedback.get(51)["autopilot"]["released_in"], "v0.3.16-beta.3")
        self.assertEqual(b.autopilot.get_gh(1234)["autopilot"]["released_in"], "v0.3.16-beta.3")
        self.assertIn("FB-51、GH-1234", b.sent[-1])

    def test_beta_release_notifies_wechat_feedback_group_and_respects_toggle(self):
        b = FakeBridge([item(51)], feedback_groups={"g@chatroom"})
        b.autopilot.beta({"event": "released", "tag": "v0.3.16-beta.3", "items": [51]}, now=NOW)
        group_jobs = [j for j in b.sent_jobs if j.chat == "g@chatroom"]
        self.assertEqual(len(group_jobs), 1)
        self.assertEqual(group_jobs[0].at, "小明")
        self.assertIn("v0.3.16-beta.3", group_jobs[0].text)
        self.assertIn("设置 → 关于 → 版本", group_jobs[0].text)
        # 同一版本不重复通知
        b.autopilot.beta({"event": "released", "tag": "v0.3.16-beta.3", "items": [51]}, now=NOW + 60)
        self.assertEqual(len([j for j in b.sent_jobs if j.chat == "g@chatroom"]), 1)

        # 关闭开关时不回群
        b2 = FakeBridge([item(51)], feedback_groups={"g@chatroom"})
        b2.cfg.set("autopilot_beta_notify", False)
        b2.autopilot.beta({"event": "released", "tag": "v0.3.16-beta.3", "items": [51]}, now=NOW)
        self.assertEqual([j for j in b2.sent_jobs if j.chat == "g@chatroom"], [])

    def test_reviewed_sha_exposed_and_updated_for_feedback_item(self):
        b = FakeBridge([item(51)])
        b.autopilot.record(51, {"event": "pr", "pr": 1440, "auto_merge": True, "reviewed_sha": "aaa111"}, now=NOW)
        self.assertEqual(b.autopilot.queue(NOW + 10)["watch"][0]["reviewed_sha"], "aaa111")
        b.autopilot.record(51, {"event": "ci_fix_pushed", "reviewed_sha": "bbb222"}, now=NOW + 20)
        self.assertEqual(b.autopilot.queue(NOW + 30)["watch"][0]["reviewed_sha"], "bbb222")


if __name__ == "__main__":
    unittest.main()
