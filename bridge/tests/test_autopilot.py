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
        self.stashed = []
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

    def notify_owner(self, text, now=None, ref=None):
        self.sent.append(text)
        self.stashed.append((text, ref))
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

    def test_held_or_invalid_feedback_retriages_when_new_evidence_arrives(self):
        it = item(
            count=1, last_seen=NOW - 700, quotes=["17:33 群友：参考 BrimDeck 动效"],
            autopilot={
                "stage": "triaged", "gate": "propose", "decided": "hold",
                "decided_reason": "描述太含糊", "triaged_at": NOW - 600,
                "triaged_count": 1, "triaged_media": 0, "triaged_quotes": 1, "triaged_last_seen": NOW - 700,
                "triage": {**TRIAGE, "valid": False},
            },
        )
        b = FakeBridge([it])
        self.assertEqual(b.autopilot.queue(NOW)["triage"], [], "没有新补充时不重复分诊")

        # 群友补充具体动效描述和仓库链接
        it["count"] = 3
        it["last_seen"] = NOW - 120
        it["quotes"].extend(["17:41 群友：边缘描线加波纹震动", "17:42 群友：https://github.com/example/repo"])
        self.assertEqual([r["id"] for r in b.autopilot.queue(NOW)["triage"]], [51])

        # 新一轮分诊写回：递增 wakeup_count，清掉旧的 hold 判定
        ap = b.autopilot.record(51, {
            "event": "triage", "triage": {**TRIAGE, "valid": True, "reason": "描述已补全"}, "gate": "propose",
        }, now=NOW)
        self.assertEqual(ap["wakeup_count"], 1)
        self.assertIsNone(ap.get("decided"))
        self.assertEqual(ap.get("decided_reason"), "")
        self.assertEqual(ap["triaged_count"], 3)
        self.assertEqual(b.autopilot.queue(NOW + 10)["triage"], [])

        # 达到唤醒上限或已被主人否决后不再重复唤醒
        it["count"] = 5
        it["last_seen"] = NOW + 60
        b.autopilot._set(it, decided="hold", wakeup_count=2)
        self.assertEqual(b.autopilot.queue(NOW + 120)["triage"], [], "超过上限不无限重跑")

        rejected = item(
            52, count=2, last_seen=NOW - 60,
            autopilot={"stage": "triaged", "gate": "needs_info", "rejected": True, "triaged_at": NOW - 600},
        )
        self.assertEqual(FakeBridge([rejected]).autopilot.queue(NOW)["triage"], [], "主人否决过的不再重分诊")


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

    def test_awaiting_lists_cards_waiting_for_owner(self):
        """「做」「按你推荐来」靠 awaiting() 找卡：先问你、还没开工、一天内发出的。"""
        b = FakeBridge([item(51), item(52), item(53)])
        b.autopilot.record(51, {"event": "triage", "triage": TRIAGE, "gate": "propose"}, now=NOW)
        b.autopilot.record(52, {"event": "triage", "triage": TRIAGE, "gate": "propose"}, now=NOW + 10)
        b.autopilot.record(53, {"event": "triage", "triage": {**TRIAGE, "decision": "auto_fix"}, "gate": "auto_fix"}, now=NOW + 20)
        ids = [it["id"] for it in b.autopilot.awaiting(NOW + 30)]
        self.assertEqual(ids, [52, 51], "直接修的不算；新的在前")
        b.autopilot.approve("52")
        self.assertEqual([it["id"] for it in b.autopilot.awaiting(NOW + 40)], [51], "批了就不再等")
        self.assertEqual(b.autopilot.awaiting(NOW + 2 * 86400), [], "过了一天不再对应")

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

    def test_release_merge_lifts_hold_and_hands_off(self):
        b = FakeBridge([item()])
        self.pr(b)
        b.autopilot.hold_merge("51")
        b.autopilot.record(51, {"event": "hands_off", "on": True, "by": "统管"}, now=NOW + 10)
        self.assertIn("放行了", b.autopilot.release_merge("51"))
        w = self.watch(b, NOW + 120)
        self.assertFalse(w.get("merge_hold"))
        self.assertFalse(w["merge_go"])
        self.assertTrue(w["auto_merge"])
        ap = b.autopilot.ap(b.feedback.get(51))
        self.assertIsNone(ap.get("hands_off"))
        self.assertFalse(ap.get("disable_auto_merge"))
        self.assertIn("现在没有等合并的 PR", FakeBridge([item()]).autopilot.release_merge("51"))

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

    def test_health_splits_reruns_from_code_fixes(self):
        b = FakeBridge([item()])
        self.pr(b)
        b.autopilot.record(51, {"event": "ci_failed", "checks": "regression"}, now=NOW + 60)
        b.autopilot.record(51, {"event": "ci_fix_start"}, now=NOW + 80)
        b.autopilot.record(51, {"event": "ci_rerun", "reason": "抖动"}, now=NOW + 100)
        h = b.autopilot.health_metrics(NOW + 200)
        self.assertEqual((h["ci_rerun_only_7d"], h["ci_code_fix_7d"]), (1, 0))
        b.autopilot.record(51, {"event": "ci_failed", "checks": "rust"}, now=NOW + 300)
        b.autopilot.record(51, {"event": "ci_fix_start"}, now=NOW + 310)
        b.autopilot.record(51, {"event": "ci_fix_pushed", "reason": "clippy"}, now=NOW + 320)
        h = b.autopilot.health_metrics(NOW + 400)
        self.assertEqual((h["ci_rerun_only_7d"], h["ci_code_fix_7d"]), (0, 1))
        for k in ("owner_override_7d", "triaged_7d", "confirm_rate_30d", "confirm_asked_30d"):
            self.assertIn(k, h)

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

    def test_same_problem_from_group_and_github_is_only_worked_once(self):
        b = FakeBridge([item(53, title="笔记隔天看不到")], gh_issues=[gh_issue(1473)])
        b.cfg.set("autopilot_mode", "beta")
        b.autopilot.record(53, {"event": "triage", "triage": {**TRIAGE, "duplicate_of": "#1473"}, "gate": "propose"},
                           now=NOW)
        b.autopilot.record_gh(1473, {"event": "triage", "triage": {**TRIAGE, "duplicate_of": "FB-53"},
                                     "gate": "propose"}, now=NOW)
        b.autopilot.approve("#1473", go=True)
        b.autopilot.approve("53", go=True)
        work = [(r["source"], r["id"]) for r in b.autopilot.queue(NOW + 10)["work"]]
        self.assertEqual(work, [("feedback", 53)])

        b.autopilot.record(53, {"event": "start", "branch": "autopilot/fb-53"}, now=NOW + 20)
        b.autopilot.record(53, {"event": "pr", "pr": 1478, "url": "https://x/1478", "auto_merge": True}, now=NOW + 30)
        self.assertEqual(b.autopilot.queue(NOW + 40)["work"], [])
        self.assertEqual(b.autopilot._dup_busy(b.autopilot.get_gh(1473)), "FB-53")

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

    def test_hand_released_beta_notifies_merged_items_once(self):
        # 12-06～12-07 beta.5～7 都是手动发的（main 上有非自动驾驶提交），修好的反馈没人回群通知
        import datetime as dt
        b = FakeBridge([item(51), item(52)], feedback_groups={"g@chatroom"})
        b.autopilot.record(51, {"event": "merged", "sha": "s1"}, now=NOW)
        b.autopilot.record(52, {"event": "merged", "sha": "s2"}, now=NOW + 7200)       # 发版之后才合并
        at = dt.datetime.fromtimestamp(NOW + 3600, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertEqual(b.autopilot.on_prerelease("v0.3.16-beta.6", at, now=NOW + 3700), [51])
        self.assertEqual(b.feedback.get(51)["autopilot"]["released_in"], "v0.3.16-beta.6")
        self.assertEqual(b.feedback.get(52)["autopilot"]["stage"], "merged", "发版后合并的等下一版")
        group = [j for j in b.sent_jobs if j.chat == "g@chatroom"]
        self.assertEqual(len(group), 1)
        self.assertIn("v0.3.16-beta.6", group[0].text)
        # 同一版 Mac 又回写 released（自动 beta 和同步撞上）：不重复通知
        b.autopilot.beta({"event": "released", "tag": "v0.3.16-beta.6", "items": [51]}, now=NOW + 3800)
        self.assertEqual(len([j for j in b.sent_jobs if j.chat == "g@chatroom"]), 1)
        self.assertEqual(b.autopilot.on_prerelease("v0.3.16", at, now=NOW + 3900), [], "正式版走毕业")
        self.assertEqual(b.autopilot.on_prerelease("v0.3.16-beta.7", at, now=NOW + 4000), [], "没有新合并的")

    def test_beta_follow_mode_stops_train_and_hands_release_to_mac(self):
        """12-07 总管定：浮屿的 beta 只由 Orca 每小时那条发，浮汐不发车，只跟进发出去的版本。"""
        import datetime as dt
        b = FakeBridge([item(51), item(52)], feedback_groups={"g@chatroom"})
        b.cfg.set("autopilot_mode", "beta")
        b.autopilot.record(51, {"event": "merged", "sha": "s1"}, now=NOW)
        b.autopilot.meta["manual_beta_due"] = True
        self.assertTrue(b.autopilot.queue(NOW + 10)["beta_due"])
        b.cfg.set("autopilot_beta_follow", True)
        q = b.autopilot.queue(NOW + 20)
        self.assertFalse(q["beta_due"])
        self.assertTrue(q["beta_follow"])
        self.assertFalse(q["checks_remote"])
        b.cfg.set("autopilot_checks_remote", True)
        self.assertTrue(b.autopilot.queue(NOW + 25)["checks_remote"])
        self.assertEqual([m["sha"] for m in q["merged"]], ["s1"])
        self.assertIn("由别处", b.autopilot.request_beta())
        at = dt.datetime.fromtimestamp(NOW + 3600, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertEqual(b.autopilot.on_prerelease("v0.3.16-beta.10", at, now=NOW + 3700), [], "交给 Mac 判断")
        self.assertEqual(b.feedback.get(51)["autopilot"]["stage"], "merged")
        b.autopilot.beta({"event": "released", "tag": "v0.3.16-beta.10", "items": [51], "external": True}, now=NOW + 3800)
        self.assertEqual(b.feedback.get(51)["autopilot"]["stage"], "released")
        self.assertEqual(len([j for j in b.sent_jobs if j.chat == "g@chatroom"]), 1, "照样回群 @ 反馈人")
        self.assertEqual(b.autopilot.queue(NOW + 3900)["beta_seen_tag"], "v0.3.16-beta.10")
        b.autopilot.beta({"event": "released", "tag": "v0.3.16-beta.11", "items": [], "external": True}, now=NOW + 4000)
        self.assertEqual(b.autopilot.queue(NOW + 4100)["beta_seen_tag"], "v0.3.16-beta.11")

    def test_hands_off_blocks_auto_rebase_and_ci_fix(self):
        """12-07 统管要给 #1621 推合并提交、修复会话也在推：守护进程别再自动 rebase、修 CI 把它们冲掉。"""
        b = FakeBridge([item(72)])
        b.cfg.set("autopilot_mode", "beta")
        b.autopilot.record(72, {"event": "pr", "pr": 1621, "url": "https://x/1621"}, now=NOW)
        b.autopilot.record(72, {"event": "hands_off", "by": "统管"}, now=NOW + 10)
        b.autopilot.record(72, {"event": "ci_failed", "checks": "lint"}, now=NOW + 20)
        b.autopilot.record(72, {"event": "conflict_detected"}, now=NOW + 30)
        ap = b.feedback.get(72)["autopilot"]
        self.assertFalse(ap.get("ci_fix_due"))
        self.assertFalse(ap.get("rebase_due"))
        self.assertIn("统管", b.autopilot.approve("72"))
        b.autopilot.record(72, {"event": "hands_off", "on": False}, now=NOW + 40)
        b.autopilot.record(72, {"event": "ci_failed", "checks": "lint"}, now=NOW + 50)
        self.assertTrue(b.feedback.get(72)["autopilot"].get("ci_fix_due"))

    def test_reviewed_sha_exposed_and_updated_for_feedback_item(self):
        b = FakeBridge([item(51)])
        b.autopilot.record(51, {"event": "pr", "pr": 1440, "auto_merge": True, "reviewed_sha": "aaa111"}, now=NOW)
        self.assertEqual(b.autopilot.queue(NOW + 10)["watch"][0]["reviewed_sha"], "aaa111")
        b.autopilot.record(51, {"event": "ci_fix_pushed", "reviewed_sha": "bbb222"}, now=NOW + 20)
        self.assertEqual(b.autopilot.queue(NOW + 30)["watch"][0]["reviewed_sha"], "bbb222")
        b.autopilot.record(51, {"event": "sha_refreshed", "reviewed_sha": "ccc333"}, now=NOW + 40)
        self.assertEqual(b.autopilot.queue(NOW + 50)["watch"][0]["reviewed_sha"], "ccc333")

    def test_media_pending_holds_triage_up_to_six_minutes_then_releases(self):
        it = item(51, first_seen=NOW - 120, last_seen=NOW - 120, images=["shot1.jpg"])
        b = FakeBridge([it])
        b.feedback.pend_media("shot1.jpg", "m1", "g@chatroom", "raw1", "image", now=NOW - 120)
        self.assertEqual(b.autopilot.queue(NOW)["triage"], [], "原图未就绪且不足 6 分钟时暂缓分诊")
        self.assertEqual([r["id"] for r in b.autopilot.queue(NOW + 300)["triage"]], [51], "超 6 分钟放行防饿死")
        # 原图提前升级完成后立即放行（关闭新反馈静默冷却，专注测媒体等待）
        b2 = FakeBridge([item(52, first_seen=NOW - 60, last_seen=NOW - 60, images=["shot2.jpg"])])
        b2.cfg.set("autopilot_triage_settle_sec", 0)
        b2.feedback.pend_media("shot2.jpg", "m2", "g@chatroom", "raw2", "image", now=NOW - 60)
        self.assertEqual(b2.autopilot.queue(NOW)["triage"], [])
        b2.feedback.media_upgraded("shot2.jpg", "shot2.jpg")
        self.assertEqual([r["id"] for r in b2.autopilot.queue(NOW)["triage"]], [52])

    def test_cross_channel_dedup_binds_matching_fb_instead_of_opening_second_pipeline(self):
        fb_it = item(60, category="bug", title="深色模式下设置页分割线看不清", detail="macOS 深色模式设置页分割线太淡")
        b = FakeBridge([fb_it], gh_issues=[gh_issue(1288, title="深色模式下设置页分割线看不清")])
        q = b.autopilot.queue(NOW)
        # 只保留 FB-60 一条进分诊，且已自动关联到 #1288
        self.assertEqual([(r["source"], r["id"]) for r in q["triage"]], [("feedback", 60)])
        self.assertEqual(b.feedback.get(60)["issue"], 1288)
        self.assertEqual(b.feedback.get(60)["status"], "new")

    def test_gh_needs_info_wakes_up_on_new_comments_and_respects_wakeup_cap(self):
        gh = gh_issue(1301, comments=0)
        b = FakeBridge([], gh_issues=[gh])
        b.autopilot.record_gh(1301, {"event": "triage", "triage": {**TRIAGE, "decision": "needs_info"},
                                     "gate": "needs_info", "comments": 0}, now=NOW)
        b.autopilot.record_gh(1301, {"event": "gh_replied", "kind": "needs_info", "comments": 1}, now=NOW + 5)
        b.fuyu.issues[1301]["comments"] = 1
        self.assertEqual(b.autopilot.queue(NOW + 10)["triage"], [], "机器人自己的追问评论不触发唤醒")

        # 提单人补充第 2 条评论 -> 自动唤醒第 1 次
        b.fuyu.issues[1301]["comments"] = 2
        self.assertEqual([r["id"] for r in b.autopilot.queue(NOW + 20)["triage"]], [1301])
        b.autopilot.record_gh(1301, {"event": "triage", "triage": {**TRIAGE, "decision": "needs_info"},
                                     "gate": "needs_info", "comments": 2}, now=NOW + 30)
        self.assertEqual(b.autopilot.get_gh(1301)["autopilot"]["wakeup_count"], 1)

        # 再次补充评论 -> 自动唤醒第 2 次
        b.fuyu.issues[1301]["comments"] = 4
        self.assertEqual([r["id"] for r in b.autopilot.queue(NOW + 40)["triage"]], [1301])
        b.autopilot.record_gh(1301, {"event": "triage", "triage": {**TRIAGE, "decision": "needs_info"},
                                     "gate": "needs_info", "comments": 4}, now=NOW + 50)
        self.assertEqual(b.autopilot.get_gh(1301)["autopilot"]["wakeup_count"], 2)

        # 超过 MAX_GH_WAKEUPS (2) 后不再无限唤醒
        b.fuyu.issues[1301]["comments"] = 6
        self.assertEqual(b.autopilot.queue(NOW + 60)["triage"], [])

    def test_gh_fixed_in_beta_followup_close_and_reopen_flows(self):
        gh = gh_issue(1305, labels=["bug", "fixed-in-beta"], comments=2)
        b = FakeBridge([], gh_issues=[gh])
        b.autopilot.record_gh(1305, {"event": "released", "tag": "v0.3.16-beta.3", "comments": 2}, now=NOW)
        self.assertEqual(b.autopilot.queue(NOW + 10)["gh_followup"], [])

        # 用户发表新评论 -> 进入 gh_followup
        b.fuyu.issues[1305]["comments"] = 3
        q = b.autopilot.queue(NOW + 20)
        self.assertEqual([r["id"] for r in q["gh_followup"]], [1305])

        # 情况 A：反馈未修好 -> reopened 重新进入分诊队列
        b.autopilot.record_gh(1305, {"event": "reopened", "comments": 3, "reason": "深色模式还是看不清"}, now=NOW + 30)
        b.fuyu.issues[1305]["labels"] = ["bug"]
        q2 = b.autopilot.queue(NOW + 40)
        self.assertEqual([r["id"] for r in q2["triage"]], [1305])
        self.assertIn("重新排入调查", b.sent[-1])

        # 情况 B：确认修好 -> gh_closed_resolved
        gh2 = gh_issue(1306, labels=["bug", "fixed-in-beta"], comments=3)
        b2 = FakeBridge([], gh_issues=[gh2])
        b2.autopilot.record_gh(1306, {"event": "released", "tag": "v0.3.16-beta.3", "comments": 2}, now=NOW)
        self.assertEqual([r["id"] for r in b2.autopilot.queue(NOW + 10)["gh_followup"]], [1306])
        b2.autopilot.record_gh(1306, {"event": "gh_closed_resolved", "comments": 4}, now=NOW + 20)
        self.assertEqual(b2.autopilot.get_gh(1306)["autopilot"]["stage"], "closed")
        self.assertIn("自动关闭 Issue", b2.sent[-1])

    def test_gh_issue_closed_at_beta_still_gets_followup_and_reopen(self):
        # 2026-12-07 起发 beta 就关 issue：关着的收到「还是不行」也要接住，重开后缓存还没同步成 open 也照样分诊
        gh = gh_issue(1307, labels=["bug", "fixed-in-beta"], comments=2, state="closed")
        b = FakeBridge([], gh_issues=[gh])
        b.autopilot.record_gh(1307, {"event": "released", "tag": "v0.3.16-beta.8", "comments": 2}, now=NOW)
        self.assertEqual(b.autopilot.queue(NOW + 10)["gh_followup"], [])
        b.fuyu.issues[1307]["comments"] = 3
        self.assertEqual([r["id"] for r in b.autopilot.queue(NOW + 20)["gh_followup"]], [1307])
        b.autopilot.record_gh(1307, {"event": "reopened", "comments": 4, "reason": "还是会收起"}, now=NOW + 30)
        b.fuyu.issues[1307]["labels"] = ["bug"]
        self.assertEqual([r["id"] for r in b.autopilot.queue(NOW + 40)["triage"]], [1307])
        # 别的原因关掉的 issue 不接
        other = FakeBridge([], gh_issues=[gh_issue(1308, labels=["bug"], comments=5, state="closed")])
        q = other.autopilot.queue(NOW)
        self.assertEqual((q["gh_followup"], q["triage"]), ([], []))

    def test_gh_external_author_daily_cap_downgrades_second_issue_until_owner_approves(self):
        b = FakeBridge([], gh_issues=[
            gh_issue(1310, user="spammer", title="第一个问题"),
            gh_issue(1311, user="spammer", title="完全无关的第二个窗口闪烁问题"),
        ])
        b.cfg.set("autopilot_mode", "pr")
        b.autopilot.record_gh(1310, {"event": "triage", "author": "spammer",
                                     "triage": {**TRIAGE, "decision": "auto_fix", "product_call": False},
                                     "gate": "auto_fix"}, now=NOW)
        # 同一作者同日第 2 单即使模型判 auto_fix + 决策判 go，也会被单作者配额拦下等人工 /做
        b.autopilot.record_gh(1311, {"event": "triage", "author": "spammer",
                                     "triage": {**TRIAGE, "decision": "auto_fix", "product_call": False},
                                     "gate": "auto_fix",
                                     "decided": {"verdict": "go", "reason": "小改动", "choice": ""}}, now=NOW + 10)
        ap2 = b.autopilot.get_gh(1311)["autopilot"]
        self.assertEqual(ap2["gate"], "propose")
        self.assertTrue(ap2["author_capped"])
        self.assertEqual(ap2["decided"], "hold")
        # 即使过 5 分钟也不走静默自动开工
        self.assertEqual([r["id"] for r in b.autopilot.queue(NOW + 300)["work"]], [1310])
        # 主人显式 /做 #1311 放行
        b.autopilot.approve("#1311", go=True)
        self.assertEqual(sorted(r["id"] for r in b.autopilot.queue(NOW + 310)["work"]), [1310, 1311])

    def test_hold_merge_queues_remote_disable_when_auto_merge_already_enabled(self):
        b = FakeBridge([item(51)])
        b.autopilot.record(51, {"event": "pr", "pr": 1499, "auto_merge": True, "reviewed_sha": "sha999"}, now=NOW)
        msg = b.autopilot.hold_merge("51")
        self.assertIn("下一轮自动关掉 GitHub 自动合并", msg)
        w = b.autopilot.queue(NOW + 10)["watch"][0]
        self.assertTrue(w["disable_auto_merge"])
        b.autopilot.record(51, {"event": "auto_merge_off"}, now=NOW + 20)
        w2 = b.autopilot.queue(NOW + 30)["watch"][0]
        self.assertFalse(w2["auto_merge"])
        self.assertNotIn("disable_auto_merge", w2)
        self.assertTrue(w2["merge_hold"], "守护进程靠它在 GitHub 上被重开时再关掉")
        self.assertIn("已关掉 GitHub 自动合并（合并拦着）", b.sent[-1])

    def test_watch_row_carries_merge_hold_only_when_held(self):
        b = FakeBridge([item(51)])
        b.autopilot.record(51, {"event": "pr", "pr": 1499, "auto_merge": True, "reviewed_sha": "sha999"}, now=NOW)
        self.assertNotIn("merge_hold", b.autopilot.queue(NOW + 10)["watch"][0])
        b.autopilot.approve("51", go=False)
        self.assertTrue(b.autopilot.queue(NOW + 20)["watch"][0]["merge_hold"], "/别做 也算拦着")


class V3AndV4FactoryTest(unittest.TestCase):
    def test_v3_conflict_auto_rebase_and_visual_preview_dm(self):
        import base64
        b = FakeBridge([item(51)])
        b.cfg.set("autopilot_mode", "merge")
        tiny_png = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode("ascii")
        b.autopilot.record(51, {
            "event": "pr", "pr": 1601, "url": "https://x/1601", "auto_merge": True,
            "reviewed_sha": "sha_a",
            "visual_url": "https://raw.githubusercontent.com/TixXin/Fuyu/feedback-assets/issues/vis.png",
            "visual_base64": tiny_png,
        }, now=NOW)
        self.assertIn("视觉对比（左 main / 右 PR）", b.sent[-1])
        self.assertTrue(any(j.image for j in b.sent_jobs), "应向主人发送视觉对比预览图")

        # 检测到冲突 -> 排入第 1 轮自动 Rebase
        b.autopilot.record(51, {"event": "conflict_detected"}, now=NOW + 10)
        q = b.autopilot.queue(NOW + 15)
        self.assertEqual([r["id"] for r in q["work"]], [51])
        self.assertTrue(q["watch"][0]["conflict_pending"])

        b.autopilot.record(51, {"event": "rebase_start"}, now=NOW + 20)
        self.assertEqual(b.autopilot.queue(NOW + 25)["work"], [], "Rebase 进行中不重复派单")
        b.autopilot.record(51, {"event": "rebased", "reviewed_sha": "sha_rebased"}, now=NOW + 30)
        w = b.autopilot.queue(NOW + 35)["watch"][0]
        self.assertEqual(w["reviewed_sha"], "sha_rebased")
        self.assertNotIn("conflict_pending", w)

        # 第 2 次再冲突超过 REBASE_MAX=1 -> 自动转人工 merge_hold
        b.autopilot.record(51, {"event": "conflict_detected"}, now=NOW + 40)
        self.assertEqual(b.autopilot.queue(NOW + 45)["work"], [])
        self.assertTrue(b.feedback.get(51)["autopilot"]["merge_hold"])

    def test_v3_post_beta_sync_injects_kernel_memo(self):
        b = FakeBridge([item(51)], feedback_groups={"g@chatroom"})
        b.cfg.set("assistant_groups", ["g@chatroom"])
        memo_calls = []
        b.memo = type("Memo", (), {"bot_sent": staticmethod(lambda chat, text="", source="": memo_calls.append((chat, text, source)))})()
        b.autopilot.beta({"event": "released", "tag": "v0.3.16-beta.4", "prev_tag": "v0.3.16-beta.3",
                          "items": [51], "text": "- 修复深色边框"}, now=NOW)
        deadline = time.time() + 2.0
        while not memo_calls and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(any(c == "g@chatroom" and "v0.3.16-beta.4" in t for c, t, _ in memo_calls))

    def test_v4_slop_meter_and_module_cooldown_freeze(self):
        it1 = item(71, status="reopened", reopened_at=NOW - 1000, autopilot={
            "pr": 1610, "finished_at": NOW - 7200, "released_at": NOW - 3600, "reopened_at": NOW - 1000,
            "ci_rounds": 1, "triage": {"files": ["src/features/tray/TrayMenu.tsx"]},
        })
        it2 = item(72, status="reopened", reopened_at=NOW - 500, autopilot={
            "pr": 1611, "finished_at": NOW - 7000, "released_at": NOW - 3500, "reopened_at": NOW - 500,
            "ci_rounds": 0, "triage": {"files": ["src/features/tray/trayIcon.ts"]},
        })
        b = FakeBridge([it1, it2])
        q = b.autopilot.queue(NOW)
        self.assertIn("src/features/tray", q["cooled_modules"])
        self.assertEqual(q["health"]["ci_first_pass_rate_7d"], 0.5)
        self.assertEqual(q["health"]["slop_rate_7d"], 1.0)
        st = b.autopilot.status(NOW)
        self.assertIn("Slop Meter", st)
        self.assertIn("src/features/tray", st)

    def test_v4_auto_yank_sentinel_and_manual_yank_resume_commands(self):
        for cmd in ("/撤回beta", "/恢复beta"):
            self.assertIn(cmd, control.COMMANDS)

        b = FakeBridge([item(51)])
        b.cfg.set("autopilot_mode", "beta")
        b.autopilot.beta({"event": "released", "tag": "v0.3.16-beta.4", "prev_tag": "v0.3.16-beta.3",
                          "items": [51]}, now=NOW)
        self.assertIsNone(b.autopilot.queue(NOW + 60)["yank_due"], "无崩溃报告时不触发撤回")

        # 只有 1 位用户报告闪退 -> 尚不触发自动撤回（防个例误伤）
        b.feedback.items.append(item(80, title="更新完直接闪退打不开", last_seen=NOW + 120,
                                     reporters=[{"wxid": "u_crash_1", "name": "甲"}]))
        self.assertIsNone(b.autopilot.queue(NOW + 130)["yank_due"])

        # 第 2 位独立用户也在 GitHub 报白屏崩溃 -> 立即触发 yank_due！
        b.fuyu.issues[1700] = gh_issue(1700, user="bob", title="beta.4 启动白屏崩溃",
                                       updated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW + 180)))
        yank_req = b.autopilot.queue(NOW + 200)["yank_due"]
        self.assertIsNotNone(yank_req)
        self.assertEqual(yank_req["bad_tag"], "v0.3.16-beta.4")
        self.assertEqual(yank_req["good_tag"], "v0.3.16-beta.3")
        self.assertEqual(yank_req["reporter_count"], 2)

        # 守护进程执行撤回回写 yanked -> 自动降级为 pr 模式并告警
        b.autopilot.beta({"event": "yanked", "bad_tag": "v0.3.16-beta.4", "good_tag": "v0.3.16-beta.3",
                          "text": "2 位用户确认更新后启动闪退"}, now=NOW + 220)
        self.assertEqual(b.cfg.get("autopilot_mode"), "pr")
        self.assertIn("紧急止损", b.sent[-1])
        self.assertIsNone(b.autopilot.queue(NOW + 230)["yank_due"], "单版本幂等只撤一次")

        # 主人发 /恢复beta 恢复原模式
        res = b.autopilot.resume_beta()
        self.assertEqual(b.cfg.get("autopilot_mode"), "beta")
        self.assertIn("自动合并并自动发 beta", res)

        # 主人手动 /撤回beta
        res2 = b.autopilot.request_yank("0.3.16-beta.2", now=NOW + 300)
        self.assertIn("v0.3.16-beta.2", res2)
        self.assertEqual(b.autopilot.queue(NOW + 310)["yank_due"]["good_tag"], "v0.3.16-beta.2")

    def test_v4_urgent_fast_track_beta_and_stable_graduation(self):
        b = FakeBridge([item(51, issue=1401)], gh_issues=[gh_issue(1402)])
        b.cfg.set("autopilot_mode", "beta")
        # 中午 12:00（远早于 21:00），但合入了一条 severity=high 的 bug 修复 -> 立即触发加急 beta_due！
        b.autopilot.record(51, {"event": "triage", "triage": {**TRIAGE, "kind": "bug", "severity": "high"},
                                "gate": "auto_fix"}, now=NOW)
        b.autopilot.record(51, {"event": "merged", "sha": "urgent_sha"}, now=NOW + 10)
        self.assertTrue(b.autopilot.queue(NOW + 20)["beta_due"], "高危崩溃修复合入不等 21:00 直接发加急车")

        # 若因 main 有主人未发提交而 skipped，不应消耗今晚 21:00 的常规车次名额
        b.autopilot.beta({"event": "skipped", "text": "main 上有主人的提交"}, now=NOW + 30)
        self.assertFalse(b.autopilot.queue(NOW + 40)["beta_due"], "同一条不重复死循环触发加急")
        evening = NOW + 9 * 3600 + 10 * 60   # 21:10
        self.assertTrue(b.autopilot.queue(evening)["beta_due"], "晚间常规车次仍正常触发")

        # 发布测试版后，再发布正式版 v0.3.16 -> 自动毕业关单
        b.autopilot.record_gh(1402, {"event": "released", "tag": "v0.3.16-beta.4"}, now=evening + 60)
        b.autopilot.record(51, {"event": "released", "tag": "v0.3.16-beta.4"}, now=evening + 60)
        cnt = b.autopilot.on_stable_release("v0.3.16", now=evening + 3600)
        self.assertEqual(cnt, 2)
        self.assertEqual(b.feedback.get(51)["fixed_in"], "v0.3.16")
        grad = b.autopilot.queue(evening + 3610)["graduate_due"]
        self.assertEqual(grad["tag"], "v0.3.16")
        self.assertEqual(sorted(x["issue"] for x in grad["items"]), [1401, 1402])
        b.autopilot.record_graduate({"tag": "v0.3.16", "closed_issues": [1401, 1402]}, now=evening + 3620)
        self.assertIsNone(b.autopilot.queue(evening + 3630)["graduate_due"])
        self.assertEqual(b.autopilot.get_gh(1402)["autopilot"]["stage"], "closed")

    def test_v4_nightly_review_and_plugin_routing_card(self):
        b = FakeBridge([item(91, issue=1801), item(92)])
        b.cfg.set("autopilot_mode", "beta")
        # 插件分流卡片展示
        b.autopilot.record(92, {"event": "triage", "triage": {**TRIAGE, "kind": "feature", "route": "official-plugin"},
                                "gate": "propose"}, now=NOW)
        self.assertIn("浮屿 v3 插件扩展", b.sent[-1])

        # 构造一条卡死案例 + 一条返工案例
        b.autopilot.record(91, {"event": "stuck", "reason": "多屏 DPI 无法在无头环境复现"}, now=NOW + 60)
        b.autopilot.record(92, {"event": "pr", "pr": 1802, "auto_merge": False}, now=NOW + 70)
        b.autopilot.record(92, {"event": "ci_failed", "checks": "lint"}, now=NOW + 80)
        b.autopilot.record(92, {"event": "ci_fix_start"}, now=NOW + 90)

        night = time.mktime((2026, 12, 5, 3, 35, 0, 0, 0, -1))
        self.assertTrue(b.autopilot.queue(night)["nightly_due"])
        mat = b.autopilot.nightly_material(night)
        self.assertEqual([x["code"] for x in mat["impossible"]], ["FB-91"])
        self.assertEqual([x["code"] for x in mat["friction"]], ["FB-92"])

        b.autopilot.record_nightly({
            "event": "opened",
            "pr_url": "https://github.com/TixXin/Fuyu/pull/1805",
            "lessons_changed": 1,
            "archived_codes": ["FB-91"],
            "promotions": ["- **[style]** 零注释规则 *(Seen 3×, 2026-12-05)*。"],
            "summary": "沉淀 1 条样式防呆教训",
        }, now=night + 30)
        self.assertFalse(b.autopilot.queue(night + 60)["nightly_due"], "当天只跑一次夜审")
        self.assertEqual(b.autopilot.nightly_material(night + 60)["impossible"], [], "已归档条目不重复入池")
        self.assertIn("累计触发 ≥ 3 次", b.sent[-1])

    def test_auth_hold_rolls_back_without_burning_slot_and_reapprove_keeps_note(self):
        b = FakeBridge([item(52, issue=1467)])
        b.cfg.set("autopilot_mode", "beta")
        b.autopilot.record(52, {"event": "triage", "triage": {**TRIAGE, "kind": "feature", "effort": "L"},
                                "gate": "propose"}, now=NOW)
        b.autopilot.approve("52 开工 从各个方面考虑用户体验")
        b.autopilot.record(52, {"event": "start", "branch": "autopilot/fb-52"}, now=NOW + 10)
        self.assertEqual(b.autopilot.started_today(NOW + 20), 1)

        # 登录态临时失效触发 auth_hold：应自动放回 approved 队列、保留说明且释放今日配额
        b.autopilot.record(52, {"event": "auth_hold", "reason": "authentication timed out"}, now=NOW + 30)
        ap = b.feedback.get(52)["autopilot"]
        self.assertEqual(ap["stage"], "approved")
        self.assertTrue(ap["go"])
        self.assertEqual(ap["note"], "开工 从各个方面考虑用户体验")
        self.assertEqual(b.autopilot.started_today(NOW + 40), 0)
        self.assertEqual([w["id"] for w in b.autopilot.queue(NOW + 40)["work"]], [52])

        # 若曾 stuck 后再次发 /做 52（未重复带说明），应保留之前写好的详细说明并清空旧 started_at
        b.autopilot.record(52, {"event": "start", "branch": "autopilot/fb-52"}, now=NOW + 50)
        b.autopilot.record(52, {"event": "stuck", "reason": "临时网络异常"}, now=NOW + 60)
        self.assertEqual(b.autopilot.started_today(NOW + 70), 1)
        b.autopilot.approve("52")
        ap2 = b.feedback.get(52)["autopilot"]
        self.assertEqual(ap2["stage"], "approved")
        self.assertEqual(ap2["note"], "开工 从各个方面考虑用户体验")
        self.assertEqual(b.autopilot.started_today(NOW + 80), 0)

        b.autopilot.beta({"event": "auth_needed", "text": "fuxiauto 未登录"}, now=NOW + 90)
        self.assertIn("暂停领活", b.sent[-1])

        # retry_hold 静默重排（不发「没修成」打扰主人，2 分钟冷却后自动回 work 队列）
        sent_before = len(b.sent)
        b.autopilot.record(52, {"event": "start", "branch": "autopilot/fb-52"}, now=NOW + 100)
        b.autopilot.record(52, {"event": "retry_hold", "reason": "单页帧计时偶发抖动"}, now=NOW + 110)
        self.assertEqual(len(b.sent), sent_before, "静默自愈重排严禁给主人发『没修成』私聊")
        self.assertEqual(b.feedback.get(52)["autopilot"]["auto_retries"], 1)
        self.assertEqual(b.autopilot.queue(NOW + 150)["work"], [], "冷却期内暂缓领活")
        self.assertEqual([w["id"] for w in b.autopilot.queue(NOW + 250)["work"]], [52], "冷却结束后自动重回队列")

    def test_24h_dual_beta_slots_batch_trigger_manual_ship_and_cycle_telemetry(self):
        b = FakeBridge([item(61), item(62), item(63)])
        b.cfg.set("autopilot_mode", "beta")
        b.cfg.set("autopilot_beta_time", "12:30,21:00")
        b.cfg.set("autopilot_beta_batch", 2)

        t_1210 = time.mktime((2026, 12, 5, 12, 10, 0, 0, 0, -1))
        t_1235 = time.mktime((2026, 12, 5, 12, 35, 0, 0, 0, -1))
        t_1400 = time.mktime((2026, 12, 5, 14, 0, 0, 0, 0, -1))
        t_2105 = time.mktime((2026, 12, 5, 21, 5, 0, 0, 0, -1))

        # 1. 双班定时发车：12:10 未到 -> 12:35 午间班触发 -> 14:00 不重复 -> 21:05 晚间班再次触发
        self.assertFalse(b.autopilot.queue(t_1210)["beta_due"])
        self.assertTrue(b.autopilot.queue(t_1235)["beta_due"])
        b.autopilot.beta({"event": "skipped", "text": "暂无合并"}, now=t_1235)
        self.assertFalse(b.autopilot.queue(t_1400)["beta_due"])
        self.assertTrue(b.autopilot.queue(t_2105)["beta_due"])
        b.autopilot.beta({"event": "skipped", "text": "暂无合并"}, now=t_2105)

        # 2. 攒单满 2 条自动发车（满 3h 冷却后不等定时点） + 阶段耗时遥测入库
        t_next = t_2105 + 4 * 3600
        for iid, sec, rnd in ((61, 1800, 1), (62, 2400, 2)):
            b.autopilot.record(iid, {"event": "pr", "pr": 1500 + iid, "url": f"https://x/{iid}",
                                     "metrics": {"total_sec": sec, "rounds": rnd, "prod_lines": 80}}, now=t_next)
            b.autopilot.record(iid, {"event": "merged", "sha": f"sha{iid}"}, now=t_next + 60)
        q_batch = b.autopilot.queue(t_next + 120)
        self.assertTrue(q_batch["beta_due"], "攒满 2 条合并且过冷却期应立即触发自动 beta")
        hm = q_batch["health"]
        self.assertEqual(hm["prs_24h"], 2)
        self.assertEqual(hm["merged_24h"], 2)
        self.assertEqual(hm["avg_cycle_min_7d"], 35.0)
        self.assertEqual(hm["avg_rounds_7d"], 1.5)
        self.assertIn("均耗时 35.0m", b.autopilot.status(t_next + 120))

        # 3. 主人私聊 /发beta 手动强制发车
        b.autopilot.beta({"event": "released", "tag": "v0.3.16-beta.5", "items": [61, 62], "duration_sec": 920}, now=t_next + 300)
        self.assertFalse(b.autopilot.queue(t_next + 400)["beta_due"])
        ctl = control.Control(b)
        reply = ctl.autopilot_ship_beta("")
        self.assertIn("立即发 beta", reply)
        q_manual = b.autopilot.queue(t_next + 410)
        self.assertTrue(q_manual["beta_due"])
        self.assertTrue(q_manual["beta_force"])

    def test_cross_channel_same_issue_coalesces_in_flight_and_syncs_merge_for_dual_beta_notify(self):
        b = FakeBridge([item(54, title="美化桌面下浮屿置顶无法与外层边界对齐", issue=1475)], gh_issues=[
            gh_issue(1474, user="ext_user", title="Windows 使用 MyDockFinder 时岛屿无法贴到屏幕最顶边"),
        ])
        b.cfg.set("autopilot_mode", "beta")
        # FB-54 先开工进入 running
        b.autopilot.record(54, {"event": "triage", "triage": {**TRIAGE, "decision": "auto_fix", "product_call": False},
                                "gate": "auto_fix"}, now=NOW)
        b.autopilot.record(54, {"event": "start", "branch": "autopilot/fb-54"}, now=NOW + 10)
        b.autopilot.record(54, {"event": "pr", "pr": 1476, "url": "https://x/1476", "auto_merge": True}, now=NOW + 20)

        # 随后 GH-1474 分诊在 reason 中识别出「与 FB-54 为同一问题」-> 自动并轨为 coalesced，不进待修队列，也不留等你拍板
        b.autopilot.record_gh(1474, {
            "event": "triage",
            "author": "ext_user",
            "triage": {**TRIAGE, "reason": "现象与代码根因完全对上（并与近期待处理群反馈 FB-54 为同一问题）"},
            "gate": "propose",
            "decided": {"verdict": "go", "reason": "可做", "choice": "加开关"},
        }, now=NOW + 30)
        ap_gh = b.autopilot.get_gh(1474)["autopilot"]
        self.assertEqual(ap_gh["stage"], "coalesced")
        self.assertEqual(ap_gh["coalesced_to"], "FB-54")
        self.assertEqual(b.autopilot.queue(NOW + 120)["work"], [], "已并轨条目不应重复派发开工")

        # 当 FB-54 的 PR #1476 合并时，GH-1474 自动同步为 merged 并共享同一 merge_sha，随下一班 beta 双端通知
        b.autopilot.record(54, {"event": "merged", "sha": "780ccf43"}, now=NOW + 200)
        ap_gh_merged = b.autopilot.get_gh(1474)["autopilot"]
        self.assertEqual(ap_gh_merged["stage"], "merged")
        self.assertEqual(ap_gh_merged["pr"], 1476)
        self.assertEqual(ap_gh_merged["merge_sha"], "780ccf43")
        merged_rows = b.autopilot.queue(NOW + 210)["merged"]
        self.assertEqual(sorted((r["source"], r["id"], r["issue"]) for r in merged_rows),
                         [("feedback", 54, 1475), ("github", 1474, 1474)])




if __name__ == "__main__":
    unittest.main()


class QuotaTest(unittest.TestCase):
    def test_quota_report_status_and_ample_cap(self):
        b = FakeBridge([item()])
        b.cfg.set("autopilot_daily_cap", 15)
        b.cfg.set("autopilot_cap_ample", 30)
        self.assertEqual(b.autopilot.daily_cap(NOW), 15)
        self.assertEqual(b.autopilot.queue(NOW)["daily_cap_ample"], 30)
        b.autopilot.record_quota({"pools": {"gemini": {"pct": 88, "reset": NOW + 3600}, "claude": {"pct": 26}},
                                  "holds": {"claude": NOW + 7200}, "ample": True,
                                  "routes": {"triage": "gemini-4-neon-high", "impl": "gemini-4-carbon-high"}}, now=NOW)
        self.assertEqual(b.autopilot.daily_cap(NOW + 60), 30)
        self.assertEqual(b.autopilot.daily_cap(NOW + 7200), 15, "Mac 超过一小时没报就不放宽")
        brief = b.autopilot.quota_brief(NOW + 60)
        self.assertIn("Gemini 88%、Claude/GPT 26%", brief)
        self.assertIn("Claude/GPT 冷却到", brief)
        self.assertIn("实现走 gemini-4-carbon-high", brief)
        b.autopilot.record_quota({"pools": {"gemini": {"pct": 88}}, "ample": True}, now=time.time())
        self.assertIn("今天开工 0/30", b.autopilot.status())
        b.cfg.set("autopilot_cap_ample", 5)
        self.assertEqual(b.autopilot.daily_cap(NOW + 60), 15, "放宽值比平时小不生效")

    def test_quota_hold_requeues_like_auth_hold(self):
        b = FakeBridge([item(52, issue=1467)])
        b.cfg.set("autopilot_mode", "beta")
        b.autopilot.record(52, {"event": "triage", "triage": {**TRIAGE, "kind": "feature", "effort": "L"},
                                "gate": "propose"}, now=NOW)
        b.autopilot.approve("52")
        b.autopilot.record(52, {"event": "start", "branch": "autopilot/fb-52"}, now=NOW + 10)
        b.autopilot.record(52, {"event": "quota_hold", "reason": "agy 额度用完"}, now=NOW + 30)
        self.assertEqual(b.feedback.get(52)["autopilot"]["stage"], "approved")
        self.assertEqual(b.autopilot.started_today(NOW + 40), 0)


    def test_interrupted_requeues_running_only(self):
        """12-07 守护进程重装打断了 FB-65 / FB-70，要等 3 小时才被当成卡住放回队列；现在重启时立即放回。"""
        b = FakeBridge([item(52), item(53)])
        b.cfg.set("autopilot_mode", "beta")
        for iid in (52, 53):
            b.autopilot.record(iid, {"event": "triage", "triage": TRIAGE, "gate": "auto_fix"}, now=NOW)
            b.autopilot.approve(str(iid))
            b.autopilot.record(iid, {"event": "start", "branch": f"autopilot/fb-{iid}"}, now=NOW + 10)
        b.autopilot.record(53, {"event": "pr", "pr": 1460, "url": "https://x/1460", "review": "approve"}, now=NOW + 20)
        b.autopilot.record(52, {"event": "interrupted"}, now=NOW + 30)
        b.autopilot.record(53, {"event": "interrupted"}, now=NOW + 30)
        ap52, ap53 = b.feedback.get(52)["autopilot"], b.feedback.get(53)["autopilot"]
        self.assertEqual((ap52["stage"], ap52["go"]), ("approved", True))
        self.assertEqual(b.feedback.get(52)["status"], "new")
        self.assertEqual(ap53["stage"], "pr", "已出 PR 的不动")
        self.assertEqual(ap53["pr"], 1460)
        self.assertEqual(b.autopilot.started_today(NOW + 40), 1, "放回的不占今天的开工数")

class BatchCardTest(unittest.TestCase):
    def bridge(self, mode="auto"):
        b = FakeBridge([item(51), item(52), item(53)])
        b.cfg.set("autopilot_dm_mode", mode)
        b.cfg.set("autopilot_batch_at", 3)
        b.cfg.set("owner_notify_hours", "")
        return b

    def test_quiet_sends_each_then_batches_when_busy(self):
        b = self.bridge()
        ap = b.autopilot
        it = b.feedback.get(51)
        for k in range(3):
            ap._notify(it, f"🤖 FB-51 第 {k} 条", NOW + k, kind="info")
        self.assertEqual(len(b.sent), 3, "量少时每条都私聊")
        self.assertTrue(ap.batching(NOW + 10))
        ap._notify(it, "🤖 FB-51 CI 第 2 轮：重跑了", NOW + 10, kind="info")
        self.assertEqual(len(b.sent), 3, "攒卡时进展不私聊")
        self.assertEqual(it["autopilot"]["notified_at"], NOW + 10)
        ap._notify(b.feedback.get(52), "🤖 FB-52 先问你：右键菜单要不要跟随暗色？\n方案一\n方案二", NOW + 20)
        self.assertEqual(len(b.sent), 3, "要拍板的先攒着")
        self.assertIn("攒着 1 件待发", ap.status())
        ap.resend_pending(NOW + 20 + ap_mod.BATCH_WAIT + 1)
        self.assertEqual(len(b.sent), 4)
        card = b.sent[-1]
        self.assertIn("攒了 1 件要你拍板（另有 1 条进展记在管理台", card)
        self.assertIn("1. FB-52 先问你", card)
        self.assertEqual(b.feedback.get(52)["autopilot"]["notified_at"], NOW + 20 + ap_mod.BATCH_WAIT + 1)
        feed = ap.meta["feed"]
        self.assertEqual([f["kind"] for f in feed[-2:]], ["info", "decide"])

    def test_six_decisions_go_out_at_once_and_force_flush(self):
        b = self.bridge(mode="batch")
        ap = b.autopilot
        for k in range(ap_mod.BATCH_MAX):
            ap._notify(b.feedback.get(51 + k % 3), f"🤖 FB-{51 + k % 3} 要你定 {k}", NOW + k)
        self.assertEqual(len(b.sent), 1)
        self.assertIn(f"攒了 {ap_mod.BATCH_MAX} 件", b.sent[0])
        ap._notify(b.feedback.get(53), "🤖 FB-53 没修成：卡住了", NOW + 100)
        self.assertEqual(len(b.sent), 1)
        self.assertIn("现在合成一张", ap.command("拍板"))
        self.assertEqual(len(b.sent), 2)
        self.assertEqual(ap.command("拍板"), "没有攒着要你拍板的。")

    def test_each_mode_never_batches_and_card_kinds(self):
        b = self.bridge(mode="each")
        for k in range(10):
            b.autopilot._notify(b.feedback.get(51), f"🤖 第 {k} 条", NOW + k, kind="info")
        self.assertEqual(len(b.sent), 10)
        self.assertEqual(ap_mod.Autopilot._card_kind({"gate": "propose"}), "decide")
        self.assertEqual(ap_mod.Autopilot._card_kind({"gate": "auto_fix", "triage": {"risk": "high"}}), "decide")
        self.assertEqual(ap_mod.Autopilot._card_kind({"gate": "auto_fix"}), "info")
        self.assertEqual(ap_mod.Autopilot._card_kind({"gate": "propose", "decided_go": True}), "info")


class ExplainTest(unittest.TestCase):
    def test_explain_walks_triage_decision_owner_and_ci(self):
        b = FakeBridge([item()])
        self.assertIn("还没分诊", b.autopilot.explain("FB-51"))
        b.autopilot.record(51, {"event": "triage", "triage": TRIAGE, "gate": "propose",
                                "gate_why": ["动了菜单配色", "要你定"], "decided": {"verdict": "hold", "reason": "产品口味问题"}},
                           now=NOW)
        out = b.autopilot.explain("51")
        self.assertIn("建议「先问你」", out)
        self.assertIn("菜单配色要你定", out)
        self.assertIn("闸门：先问你（动了菜单配色；要你定）", out)
        self.assertIn("决策代理：等你拍板——产品口味问题", out)
        b.cfg.set("autopilot_mode", "pr")
        b.autopilot.approve("51")
        self.assertIn("/做", b.autopilot.explain("FB-51"))
        self.assertEqual(b.autopilot.health_metrics(NOW + 60)["owner_override_7d"], 1)
        b.autopilot.record(51, {"event": "pr", "pr": 1454}, now=NOW + 100)
        self.assertIn("PR #1454：CI 自动处理 0 轮", b.autopilot.explain("FB-51"))
        self.assertIn("出了 PR", b.autopilot.work_brief(NOW + 120))
        self.assertIn("没有 FB-999", b.autopilot.explain("FB-999"))

    def test_agent_skip_is_not_an_owner_override(self):
        b = FakeBridge([item()])
        b.autopilot.record(51, {"event": "triage", "triage": TRIAGE, "gate": "propose",
                                "decided": {"verdict": "skip", "reason": "不值得做"}}, now=NOW)
        self.assertEqual(b.autopilot.health_metrics(NOW + 60)["owner_override_7d"], 0)
        b.autopilot.approve("51", go=False)
        self.assertEqual(b.autopilot.health_metrics(NOW + 60)["owner_override_7d"], 1)


class OwnerDecisionTest(unittest.TestCase):
    """12-07「找主人拍板」这条流程上的毛病：攒卡重复问、一次批多条、批准来源丢了、批准没带路线、补发的回群通知。"""

    def batch_bridge(self, ids, notify_hours=""):
        b = FakeBridge([item(i) for i in ids])
        b.cfg.set("autopilot_dm_mode", "batch")
        b.cfg.set("autopilot_auto_go", 0)
        b.cfg.set("owner_notify_hours", notify_hours)
        return b

    def triage(self, b, iid, now, **kw):
        b.autopilot.record(iid, {"event": "triage", "triage": {**TRIAGE, **kw}, "gate": "propose"}, now=now)

    def test_batch_leaves_out_items_already_decided_when_it_goes_out(self):
        # 12-07 13:27、13:33 已经 /做 58、/做 60，13:56 的攒卡又把这两件列成待拍板
        b = self.batch_bridge([58, 60, 61])
        for k, iid in enumerate((58, 60, 61)):
            self.triage(b, iid, NOW + k)
        self.assertEqual(b.sent, [], "要拍板的先攒着")
        b.autopilot.resend_pending(NOW + 300)
        self.assertEqual(b.sent, [], "攒着的分诊卡不再单发一遍（12-07 FB-58 先单发、攒卡又列一遍）")
        b.autopilot.approve("58 开工")
        b.autopilot.approve("60", go=False)
        self.assertIn("攒着 1 件待发", b.autopilot.status())
        b.autopilot.resend_pending(NOW + ap_mod.BATCH_WAIT + 100)
        self.assertEqual(len(b.sent), 1)
        self.assertIn("攒了 1 件要你拍板", b.sent[0])
        self.assertIn("FB-61", b.sent[0])
        self.assertNotIn("FB-58", b.sent[0])
        self.assertNotIn("FB-60", b.sent[0])

    def test_built_batch_is_checked_again_right_before_it_is_sent(self):
        b = self.batch_bridge([58, 61, 62])
        for k, iid in enumerate((58, 61, 62)):
            self.triage(b, iid, NOW + k)
        b.send_ok = False
        self.assertEqual(b.autopilot.flush_batch(NOW + 10, force=True), 3)
        self.assertEqual(len(b.autopilot.meta["batch_outbox"]), 1, "没发出去，留着重试")
        b.autopilot.approve("58")
        b.send_ok = True
        b.autopilot.resend_pending(NOW + 200)
        self.assertEqual(len(b.sent), 1)
        self.assertIn("攒了 2 件要你拍板", b.sent[0])
        self.assertNotIn("FB-58", b.sent[0])
        self.assertTrue(b.feedback.get(61)["autopilot"]["notified_at"])
        # 合好的卡里全都定了：整张不发
        b2 = self.batch_bridge([58, 61])
        self.triage(b2, 58, NOW)
        self.triage(b2, 61, NOW + 1)
        b2.send_ok = False
        b2.autopilot.flush_batch(NOW + 10, force=True)
        b2.autopilot.approve("58 和 61")
        b2.send_ok = True
        b2.autopilot.resend_pending(NOW + 200)
        self.assertEqual(b2.sent, [])
        self.assertEqual(b2.autopilot.meta["batch_outbox"], [])
        self.assertEqual(b2.autopilot.command("拍板"), "没有攒着要你拍板的。")

    def test_pr_card_stays_until_owner_decides_and_old_queue_entries_compare_by_time(self):
        b = self.batch_bridge([60])
        b.autopilot.record(60, {"event": "pr", "pr": 1578, "auto_merge": False}, now=NOW)
        q = b.autopilot.meta["decide_q"]
        self.assertEqual((q[0]["stage"], q[0]["kind"]), ("pr", "decide"))
        self.assertTrue(b.autopilot._still_open(q[0]), "没回「合并」前一直要问")
        b.autopilot.hold_merge("60")
        self.assertFalse(b.autopilot._still_open(q[0]), "回了 /别合 就不再问")
        # 上线前攒下的（没有快照）：按时间比，之后 /做 过就不再问
        old = {"code": "FB-61", "text": "🤖 FB-61 分诊：先问你\n…", "at": NOW}
        b2 = self.batch_bridge([61])
        self.triage(b2, 61, NOW)
        self.assertTrue(b2.autopilot._still_open(old))
        b2.autopilot.approve("61")
        self.assertFalse(b2.autopilot._still_open(old))

    def test_single_card_outbox_is_not_resent_after_a_decision(self):
        b = FakeBridge([item()])
        b.cfg.set("autopilot_auto_go", 0)
        b.send_ok = False
        self.triage(b, 51, NOW)
        self.assertEqual(len(b.feedback.get(51)["autopilot"]["outbox"]), 1)
        b.autopilot.approve("51", go=False)
        b.send_ok = True
        b.autopilot.queue(NOW + 120)
        self.assertEqual(b.sent, [], "/别做 过的卡不再补发")
        self.assertEqual(b.feedback.get(51)["autopilot"]["outbox"], [])

    def test_night_stash_is_checked_again_when_it_goes_out_in_the_morning(self):
        b = FakeBridge([item(51), item(52)])
        b.cfg.set("owner_notify_hours", "09:00-10:00")
        b.cfg.set("autopilot_auto_go", 0)
        self.triage(b, 51, NOW)
        text, ref = b.stashed[-1]
        self.assertEqual(ref["code"], "FB-51")
        self.assertEqual(b.autopilot.stashed_text(ref, text), text)
        b.autopilot.approve("51")
        self.assertEqual(b.autopilot.stashed_text(ref, text), "", "夜里批过了，早上不再发")
        # 攒成一张的：只留还没定的
        b2 = self.batch_bridge([51, 52], notify_hours="09:00-10:00")
        self.triage(b2, 51, NOW)
        self.triage(b2, 52, NOW + 1)
        b2.autopilot.flush_batch(NOW + 10, force=True)
        text, ref = b2.stashed[-1]
        self.assertEqual(len(ref["batch"]), 2)
        b2.autopilot.approve("51", go=False)
        fresh = b2.autopilot.stashed_text(ref, text)
        self.assertIn("攒了 1 件", fresh)
        self.assertIn("FB-52", fresh)
        self.assertNotIn("FB-51", fresh)

    def test_owner_queue_flush_drops_stashed_cards_already_decided(self):
        from unittest import mock

        from fuxi_bridge.app import Bridge
        b = object.__new__(Bridge)
        b.cfg = settings.Settings(os.path.join(tempfile.mkdtemp(), "s.json"), {})
        b.cfg.set("owner_notify_hours", "09:00-24:00")
        b.autopilot = mock.Mock(stashed_text=lambda ref, text: "" if ref.get("code") == "FB-51" else text)
        b.tell_owner = mock.Mock()
        night = time.mktime((2026, 12, 7, 2, 0, 0, 0, 0, -1))
        self.assertFalse(b.notify_owner("🤖 FB-51 分诊：先问你", now=night, ref={"code": "FB-51"}))
        self.assertFalse(b.notify_owner("【浮屿群反馈】A：凌晨报错", now=night + 60))
        self.assertEqual(b.flush_owner_notify(now=night + 7 * 3600), 1)
        msg = b.tell_owner.call_args.args[0]
        self.assertIn("凌晨报错", msg)
        self.assertNotIn("FB-51", msg)

    def test_card_for_item_approved_before_triage_does_not_ask_again(self):
        # 12-07 15:00 主人先 /做 71，15:14 才分诊出来，卡片还写「回 /做 71 开工」，15:44 的攒卡又列了它
        b = self.batch_bridge([71])
        b.cfg.set("autopilot_dm_mode", "each")
        b.autopilot.approve("71")
        self.triage(b, 71, NOW, route="official-plugin")
        ap = b.feedback.get(71)["autopilot"]
        self.assertEqual(ap["stage"], "approved")
        self.assertTrue(ap["go"])
        self.assertIn("（你已经 /做 过）", b.sent[-1])
        self.assertIn("已按你的 /做 排队开工", b.sent[-1])
        self.assertNotIn("回 /做 71 开工", b.sent[-1])
        self.assertIn(ap_mod.PLUGIN_NOTE, ap["note"], "批的时候还没分诊，分诊出来补上路线")
        self.assertEqual([r["id"] for r in b.autopilot.queue(NOW + 1)["work"]], [71])
        b2 = self.batch_bridge([71])
        b2.autopilot.approve("71")
        self.triage(b2, 71, NOW)
        self.assertEqual(b2.autopilot.meta.get("decide_q") or [], [], "批过的不进攒卡")

    def test_approve_several_items_at_once(self):
        # 12-07 15:00「/做 72 和 71」只批了 72，「和 71」成了 FB-72 的补充说明
        b = FakeBridge([item(71), item(72)])
        out = b.autopilot.approve("72 和 71")
        self.assertIn("/做 2 条", out)
        self.assertIn("FB-72 排上了", out)
        self.assertIn("FB-71 排上了", out)
        for iid in (71, 72):
            ap = b.feedback.get(iid)["autopilot"]
            self.assertTrue(ap["go"])
            self.assertEqual(ap["note"], "")
        for arg in ("71 72", "71、72", "FB-71 FB-72", "71 和 72。"):
            b2 = FakeBridge([item(71), item(72)])
            b2.autopilot.approve(arg)
            self.assertTrue(all(b2.feedback.get(i)["autopilot"].get("go") for i in (71, 72)), arg)
        b3 = FakeBridge([item(71), item(72)])
        out = b3.autopilot.approve("71,72", go=False)
        self.assertIn("FB-71 不自动处理了", out)
        self.assertIn("FB-72 不自动处理了", out)
        self.assertTrue(all(b3.feedback.get(i)["autopilot"]["rejected"] for i in (71, 72)))
        # 编号之后剩下的才是补充说明，几条都用
        b4 = FakeBridge([item(71), item(72)])
        b4.autopilot.approve("72 和 71 只做平台这一步")
        self.assertEqual({b4.feedback.get(i)["autopilot"]["note"] for i in (71, 72)}, {"只做平台这一步"})
        # 说明里的数字不当编号；没有的编号逐条报
        b5 = FakeBridge([item(51), item(3)])
        b5.autopilot.approve("51 3 个按钮都改")
        self.assertEqual(b5.feedback.get(51)["autopilot"]["note"], "3 个按钮都改")
        self.assertFalse(b5.feedback.get(3).get("autopilot"))
        out = b5.autopilot.approve("51 和 999")
        self.assertIn("没有 FB-999", out)
        self.assertIn("FB-51 排上了", out)
        self.assertIn("用法", b5.autopilot.approve("开工"))

    def test_approval_source_is_kept_after_start_and_rejection_still_counts(self):
        b = FakeBridge([item(60), item(61), item(62), item(63)])
        b.cfg.set("autopilot_mode", "pr")
        self.triage(b, 60, NOW)
        b.autopilot.approve("60")
        b.autopilot.record(60, {"event": "start", "branch": "autopilot/fb-60"}, now=NOW + 10)
        ap = b.feedback.get(60)["autopilot"]
        self.assertFalse(ap["go"], "go 开工就清")
        self.assertEqual(ap["approved_by"], "owner_command")
        self.assertEqual(ap_mod.approval_source(ap), "owner_command")
        b.autopilot.approve("60", go=False)
        self.assertEqual(ap_mod.approval_source(b.feedback.get(60)["autopilot"]), "", "后来 /别做 的算没批")
        # 决策 agent、静默自动开工、规则直接修
        b.autopilot.record(61, {"event": "triage", "triage": TRIAGE, "gate": "propose",
                                "decided": {"verdict": "go", "reason": "小改动"}}, now=NOW)
        b.autopilot.record(61, {"event": "start"}, now=NOW + 10)
        self.assertEqual(b.feedback.get(61)["autopilot"]["approved_by"], "decision_agent")
        self.triage(b, 62, NOW)
        b.autopilot.auto_go(NOW + 120)
        b.autopilot.record(62, {"event": "start"}, now=NOW + 130)
        self.assertEqual(b.feedback.get(62)["autopilot"]["approved_by"], "silence_auto_go")
        b.autopilot.record(63, {"event": "triage", "triage": {**TRIAGE, "decision": "auto_fix"}, "gate": "auto_fix"}, now=NOW)
        b.autopilot.record(63, {"event": "start"}, now=NOW + 10)
        self.assertEqual(b.feedback.get(63)["autopilot"]["approved_by"], "auto_fix_rule")
        # 老条目（12-07 FB-60 那样，批的时候还没记来源）：按 /做 留下的痕迹认
        self.assertEqual(ap_mod.approval_source({"gate": "propose", "go": False, "owner_override_kind": "go"}),
                         "owner_command")
        self.assertEqual(ap_mod.approval_source({"gate": "propose", "go": False}), "")

    def test_owner_go_without_note_carries_the_triage_route(self):
        # 12-07 FB-60：分诊建议做成官方插件，「/做 60」没带说明（存下的是「开工」），实现却改了主程序
        b = FakeBridge([item(60), item(61), item(62)])
        self.triage(b, 60, NOW, route="official-plugin")
        b.autopilot.approve("60 开工")
        note = b.feedback.get(60)["autopilot"]["note"]
        self.assertIn(ap_mod.GO_NOTE, note)
        self.assertIn("做成浮屿 v3 官方插件，不改主程序", note)
        self.triage(b, 61, NOW, route="core")
        b.autopilot.approve("61")
        self.assertIn(ap_mod.GO_NOTE, b.feedback.get(61)["autopilot"]["note"])
        self.assertNotIn("官方插件", b.feedback.get(61)["autopilot"]["note"])
        b.autopilot.approve("61 只改设置页文案")
        self.assertEqual(b.feedback.get(61)["autopilot"]["note"], "只改设置页文案", "主人写了就用主人的")
        # 规则直接修、没有取舍的：照旧不加说明
        b.autopilot.record(62, {"event": "triage", "triage": {**TRIAGE, "decision": "auto_fix", "product_call": False},
                                "gate": "auto_fix"}, now=NOW)
        b.autopilot.approve("62")
        self.assertEqual(b.feedback.get(62)["autopilot"]["note"], "")

    def test_go_on_pr_whose_rebase_gave_up_retries_once(self):
        # 12-07 FB-60 #1578 解完冲突复审判「越权」退回，卡在「需要人工处理」：/做 60 再解一次
        b = FakeBridge([item(60)])
        b.cfg.set("autopilot_mode", "beta")
        self.triage(b, 60, NOW, route="official-plugin")
        b.autopilot.record(60, {"event": "pr", "pr": 1578}, now=NOW + 10)
        b.autopilot.record(60, {"event": "conflict_detected"}, now=NOW + 20)
        b.autopilot.record(60, {"event": "rebase_start"}, now=NOW + 30)
        b.autopilot.record(60, {"event": "rebase_gave_up", "reason": "复审判越权"}, now=NOW + 40)
        self.assertEqual(b.autopilot.queue(NOW + 50)["work"], [])
        out = b.autopilot.approve("60")
        self.assertIn("再自动解一次冲突", out)
        self.assertIn("/做 60 就按这个 PR 改主程序", out)
        ap = b.feedback.get(60)["autopilot"]
        self.assertTrue(ap["rebase_due"])
        self.assertEqual(ap["approved_by"], "owner_command")
        self.assertEqual([r["id"] for r in b.autopilot.queue(NOW + 60)["work"]], [60])
        self.assertIn("已经出了 draft PR", b.autopilot.approve("60"), "排着解冲突时不重复排")
        b.autopilot.record(60, {"event": "rebase_start"}, now=NOW + 70)
        b.autopilot.record(60, {"event": "rebase_gave_up", "reason": "又冲突了"}, now=NOW + 80)
        b.autopilot.approve("60 就按这个 PR 改主程序")
        self.assertEqual(b.feedback.get(60)["autopilot"]["note"], "就按这个 PR 改主程序")
        # 想改成插件：先关 PR 再 /做 60，从 main 重写，不接着用工作区里那份改主程序的提交
        b.autopilot.record(60, {"event": "closed"}, now=NOW + 90)
        b.autopilot.approve("60")
        ap = b.feedback.get(60)["autopilot"]
        self.assertTrue(ap["fresh_start"])
        self.assertIn(ap_mod.PLUGIN_NOTE, ap["note"], "之前那句说明是给旧 PR 的，没带新说明就按分诊路线")
        b.autopilot.record(60, {"event": "start"}, now=NOW + 100)
        self.assertIsNone(b.feedback.get(60)["autopilot"]["fresh_start"], "这一轮超时重试时可以接着用")

    def test_late_beta_notice_says_it_was_the_earlier_release(self):
        # 12-07 15:51 才补通知 01:00 发的 beta.7，群友以为又发了一版，已经是 beta.7 的找不到可升级的版本
        import calendar
        import datetime as dt
        released = calendar.timegm((2026, 12, 6, 17, 0, 0))          # 北京时间 12-07 01:00
        at = dt.datetime.fromtimestamp(released, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        b = FakeBridge([item(51)], feedback_groups={"g@chatroom"})
        b.autopilot.record(51, {"event": "merged", "sha": "s1"}, now=released - 3600)
        self.assertEqual(b.autopilot.on_prerelease("v0.3.16-beta.7", at, now=released + 14 * 3600 + 51 * 60), [51])
        text = [j for j in b.sent_jobs if j.chat == "g@chatroom"][0].text
        self.assertIn("之前发的测试版 v0.3.16-beta.7（12-07 01:00 发布）里已经修好了", text)
        self.assertIn("已经是 v0.3.16-beta.7 的不用再更新", text)
        self.assertNotIn("已发布", text)
        b2 = FakeBridge([item(51)], feedback_groups={"g@chatroom"})
        b2.autopilot.record(51, {"event": "merged", "sha": "s1"}, now=released - 3600)
        b2.autopilot.on_prerelease("v0.3.16-beta.7", at, now=released + 600)
        self.assertIn("浮屿测试版 v0.3.16-beta.7 已发布", [j for j in b2.sent_jobs if j.chat == "g@chatroom"][0].text)



class OrcaRouteTest(unittest.TestCase):
    """主人说「交给 orca」：条目改由 Mac 上 Orca 里的 agent 写代码；12-07 FB-80 是手工这么交的。"""

    def test_orca_approval_goes_to_the_orca_queue_not_agy_work(self):
        b = FakeBridge([item(80)])
        out = b.autopilot.approve("80", go=True, note="主人说「交给 orca」", route="orca")
        self.assertIn("交给 Orca", out)
        ap = b.autopilot.ap(b.feedback.get(80))
        self.assertEqual((ap["impl_route"], ap["stage"], ap["go"]), ("orca", "approved", True))
        q = b.autopilot.queue(NOW)
        self.assertEqual(q["work"], [])
        self.assertEqual([r["id"] for r in q["orca"]["handoff"]], [80])
        self.assertTrue(q["orca"]["enabled"])
        # 路由关了：还没交出去的按普通 /做 走 agy，新的「交给 orca」不接
        b.cfg.set("autopilot_orca", False)
        q = b.autopilot.queue(NOW)
        self.assertEqual([r["id"] for r in q["work"]], [80])
        self.assertEqual(q["orca"]["handoff"], [])
        self.assertIn("关着", b.autopilot.approve("80", go=True, note="", route="orca"))

    def test_started_then_pr_joins_the_normal_watch(self):
        b = FakeBridge([item(80)])
        b.autopilot.approve("80", go=True, note="", route="orca")
        b.autopilot.record(80, {"event": "orca_started", "issue": 1623, "branch": "TixXin/fb-80-getwindowsubclass",
                                "worktree": "repo::/w/fb-80", "name": "fb-80-getwindowsubclass", "agent": "claude",
                                "session": "s-1", "handle": "term_1"}, now=NOW)
        it = b.feedback.get(80)
        ap = b.autopilot.ap(it)
        self.assertEqual(ap["stage"], "running")
        self.assertEqual(ap["orca"]["session"], "s-1")
        self.assertEqual(ap["approved_by"], "owner_command")
        self.assertEqual(it["claimed_by"], "orca")
        self.assertIn("交给 Orca 了", b.sent[-1])
        # 在修时不会因为超过 3 小时被 agy 重新领走，只在 orca.watch 里等 PR
        q = b.autopilot.queue(NOW + 5 * 3600)
        self.assertEqual(q["work"], [])
        self.assertEqual([r["id"] for r in q["orca"]["watch"]], [80])
        self.assertIn("在 Orca 里", b.autopilot.approve("80", go=True, route="orca"))
        b.autopilot.record(80, {"event": "pr", "pr": 1630, "url": "https://x/1630", "branch": "TixXin/fb-80-getwindowsubclass",
                                "reviewed_sha": "abc", "auto_merge": False}, now=NOW + 6 * 3600)
        q = b.autopilot.queue(NOW + 6 * 3600)
        self.assertEqual([w["pr"] for w in q["watch"]], [1630])
        self.assertEqual(q["orca"]["watch"], [])

    def test_fallback_returns_to_agy_and_tells_the_owner(self):
        b = FakeBridge([item(80)])
        b.autopilot.approve("80", go=True, note="", route="orca")
        b.autopilot.record(80, {"event": "orca_fallback", "reason": "找不到 orca 命令"}, now=NOW)
        ap = b.autopilot.ap(b.feedback.get(80))
        self.assertIsNone(ap["impl_route"])
        self.assertEqual((ap["stage"], ap["go"]), ("approved", True))
        self.assertIn("没交给 Orca：找不到 orca 命令", b.sent[-1])
        self.assertEqual([r["id"] for r in b.autopilot.queue(NOW)["work"]], [80])

    def test_plain_go_after_orca_goes_back_to_agy(self):
        b = FakeBridge([item(80)])
        b.autopilot.approve("80", go=True, note="", route="orca")
        b.autopilot.record(80, {"event": "stuck", "reason": "Orca 的 PR 被关了"}, now=NOW)
        b.autopilot.approve("80", go=True)
        self.assertIsNone(b.autopilot.ap(b.feedback.get(80))["impl_route"])


class ClaimMutualExclusionTest(unittest.TestCase):
    """自动驾驶与其他本地代理（fuxi-fb / MCP）认领互斥：谁先占住谁做，不互相覆盖、不重复开 PR。"""

    def test_external_claim_yields_autopilot_queue_and_rejects_start(self):
        b = FakeBridge([item(82)])
        b.cfg.set("autopilot_mode", "pr")
        b.autopilot.record(82, {"event": "triage", "triage": {**TRIAGE, "decision": "auto_fix"}, "gate": "auto_fix"}, now=NOW)
        b.autopilot.approve("82", go=True)
        self.assertEqual([r["id"] for r in b.autopilot.queue(NOW)["work"]], [82])

        # 本地代理认领：自动驾驶立刻让路，队列清空，不再派发，且拒绝 autopilot start
        handlers.feedback_claim(b, 82, {"by": "MacBook-Air", "branch": "main"})
        q = b.autopilot.queue(NOW + 10)
        self.assertEqual(q["triage"], [])
        self.assertEqual(q["work"], [])
        ap = b.autopilot.ap(b.feedback.get(82))
        self.assertEqual(ap["stage"], "handed_off")
        self.assertFalse(ap["go"])
        self.assertEqual(ap["hands_off_by"], "MacBook-Air")
        with self.assertRaises(ap_mod.ConflictError):
            b.autopilot.record(82, {"event": "start", "branch": "autopilot/fb-82"}, now=NOW + 20)
        # 外部代理的认领没被覆盖
        self.assertEqual(b.feedback.get(82)["claimed_by"], "MacBook-Air")
        # 经由 handlers 暴露成 HTTP 409
        with self.assertRaises(handlers.HandlerError) as cm:
            handlers.feedback_autopilot(b, 82, "autopilot", {"event": "start", "branch": "autopilot/fb-82"})
        self.assertEqual(cm.exception.code, 409)
        self.assertTrue(cm.exception.extra.get("conflict"))
        # 主人 /做 也会被拦住提醒
        self.assertIn("MacBook-Air", b.autopilot.approve("82", go=True))

    def test_claim_conflict_against_running_autopilot_and_pr_and_other_agent(self):
        cur = time.time()
        b = FakeBridge([item(82), item(83)])
        b.cfg.set("autopilot_mode", "pr")
        b.autopilot.approve("82", go=True)
        b.autopilot.record(82, {"event": "start", "branch": "autopilot/fb-82"}, now=cur)

        # 自动驾驶正在修 -> 外部代理不带 force 会 409
        with self.assertRaises(handlers.HandlerError) as cm:
            handlers.feedback_claim(b, 82, {"by": "MacBook-Air"})
        self.assertEqual(cm.exception.code, 409)
        self.assertEqual(cm.exception.extra.get("owner"), "autopilot")

        # 带 force 强行接管 -> 成功，自动驾驶立即让路
        it = handlers.feedback_claim(b, 82, {"by": "MacBook-Air", "force": True})
        self.assertEqual(it["claimed_by"], "MacBook-Air")
        self.assertEqual(b.autopilot.ap(b.feedback.get(82))["stage"], "handed_off")

        # 同一代理幂等重复认领允许，换另一个代理不带 force 会 409
        handlers.feedback_claim(b, 82, {"by": "MacBook-Air", "note": "更新备注"})
        with self.assertRaises(handlers.HandlerError) as cm2:
            handlers.feedback_claim(b, 82, {"by": "codex-cli"})
        self.assertEqual(cm2.exception.code, 409)
        self.assertEqual(cm2.exception.extra.get("owner"), "MacBook-Air")

        # 自动驾驶已开 PR -> 外部代理不带 force 会 409，带 force 接管会挂 merge_hold 和 disable_auto_merge
        b.autopilot.record(83, {"event": "pr", "pr": 1761, "url": "https://x/1761", "auto_merge": True}, now=cur)
        with self.assertRaises(handlers.HandlerError) as cm3:
            handlers.feedback_claim(b, 83, {"by": "MacBook-Air"})
        self.assertEqual(cm3.exception.code, 409)
        self.assertEqual(cm3.exception.extra.get("pr"), 1761)
        handlers.feedback_claim(b, 83, {"by": "MacBook-Air", "force": True})
        ap83 = b.autopilot.ap(b.feedback.get(83))
        self.assertTrue(ap83["merge_hold"])
        self.assertTrue(ap83["disable_auto_merge"])

    def test_external_done_stops_autopilot_and_suppresses_stale_cards_and_pr_overwrite(self):
        b = FakeBridge([item(82)])
        b.cfg.set("autopilot_mode", "merge")
        b.cfg.set("autopilot_dm_mode", "batch")
        b.autopilot.record(82, {"event": "triage", "triage": TRIAGE, "gate": "propose"}, now=NOW)
        self.assertEqual(len(b.autopilot.meta.get("decide_q") or []), 1)

        # 外部代理直接修完并结单
        handlers.feedback_done(b, 82, {"pr": 1764, "note": "已由本地会话修复并合入"})
        ap = b.autopilot.ap(b.feedback.get(82))
        self.assertEqual(ap["stage"], "external_done")
        self.assertEqual(ap["external_pr"], 1764)
        # 攒着的「要你拍板」卡片自动过滤掉，不再发给主人
        self.assertEqual(b.autopilot.flush_batch(NOW + 3600, force=True), 0)
        self.assertEqual(b.sent, [])
        # 如果旧的自动驾驶进程竞态回写 pr / stuck / retry_hold，不覆盖外部 PR、不发卡片、不改回 new
        res = b.autopilot.record(82, {"event": "pr", "pr": 1761, "url": "https://x/1761"}, now=NOW + 50)
        self.assertTrue(res.get("superseded"))
        self.assertEqual(b.feedback.get(82)["agent_pr"], 1764)
        self.assertEqual(b.feedback.get(82)["status"], "fixed")
        self.assertEqual(b.sent, [])
        b.autopilot.record(82, {"event": "stuck", "reason": "超时"}, now=NOW + 60)
        b.autopilot.record(82, {"event": "retry_hold", "reason": "重试"}, now=NOW + 70)
        self.assertEqual(b.feedback.get(82)["status"], "fixed")
        self.assertEqual(b.autopilot.ap(b.feedback.get(82))["stage"], "external_done")

    def test_release_restores_item_and_cross_channel_gh_is_also_blocked(self):
        gh = {"number": 1759, "title": "极客终端黑色主题展开变白", "body": "", "state": "open",
              "user": "alice", "labels": [], "comments": 0, "created_at": "2026-12-04T00:00:00Z",
              "updated_at": "2026-12-04T00:00:00Z", "html_url": "https://github.com/TixXin/Fuyu/issues/1759"}
        b = FakeBridge([item(82, issue=1759)], gh_issues=[gh])
        b.cfg.set("autopilot_mode", "pr")
        b.cfg.set("autopilot_github_issues", True)
        b.autopilot.record_gh(1759, {"event": "triage", "triage": {**TRIAGE, "decision": "auto_fix"}, "gate": "auto_fix"}, now=NOW)
        b.autopilot.approve("GH-1759", go=True)

        # 外部代理认领 FB-82 -> 关联的 GH-1759 也同步让路
        handlers.feedback_claim(b, 82, {"by": "MacBook-Air"})
        gh_ap = b.autopilot.ap(b.autopilot.get_gh(1759))
        self.assertEqual(gh_ap["stage"], "handed_off")
        self.assertFalse(gh_ap["go"])
        with self.assertRaises(ap_mod.ConflictError):
            b.autopilot.record_gh(1759, {"event": "start", "branch": "autopilot/gh-1759"}, now=NOW + 10)

        # 外部代理释放 FB-82 -> 状态回到 known，解除 hands_off
        with self.assertRaises(handlers.HandlerError) as cm:
            handlers.feedback_release(b, 82, {"by": "other-agent"})
        self.assertEqual(cm.exception.code, 409)
        rel = handlers.feedback_release(b, 82, {"by": "MacBook-Air"})
        self.assertEqual(rel["status"], "known")
        self.assertIsNone(b.feedback.get(82).get("claimed_by"))
        self.assertIsNone(b.autopilot.ap(b.feedback.get(82)).get("hands_off"))
        self.assertIsNone(b.autopilot.ap(b.autopilot.get_gh(1759)).get("hands_off"))

    def test_triage_settle_cooldown_and_external_resolved_cleanup_and_graduation_ellipsis(self):
        # 1) 新群反馈静默冷却：刚发完 60s 内暂缓分诊，超过 300s 放行
        fresh = item(91, first_seen=NOW - 60, last_seen=NOW - 60)
        b = FakeBridge([fresh])
        self.assertEqual(b.autopilot.queue(NOW)["triage"], [], "新反馈不足冷却期先等群友补齐细节")
        self.assertEqual([r["id"] for r in b.autopilot.queue(NOW + 250)["triage"]], [91])

        # 2) 外部已结单（status=fixed）但 autopilot 停在 approved / pr 时自动收口为 external_done
        fb71 = item(71, status="fixed", issue=1576, autopilot={"stage": "approved", "go": True})
        fb82 = item(82, status="fixed", issue=1759, autopilot={"stage": "pr", "pr": 1761, "finished_at": NOW - 60, "conflict_at": NOW - 30})
        b2 = FakeBridge([fb71, fb82])
        b2.cfg.set("autopilot_mode", "beta")
        q2 = b2.autopilot.queue(NOW)
        self.assertEqual(b2.feedback.get(71)["autopilot"]["stage"], "external_done")
        self.assertFalse(b2.feedback.get(71)["autopilot"]["go"])
        self.assertEqual(b2.feedback.get(82)["autopilot"]["stage"], "external_done")
        self.assertNotIn("conflict_at", b2.feedback.get(82)["autopilot"])
        # 外部结单的 PR 只保留关自动合并信号，不触发 conflict_pending
        watch82 = [w for w in q2["watch"] if w["id"] == 82]
        self.assertTrue(watch82 and watch82[0].get("disable_auto_merge") and not watch82[0].get("conflict_pending"))

        # 3) 正式版毕业闭环超过 10 个 Issue 时补「等」
        b3 = FakeBridge([])
        b3.autopilot.record_graduate({"tag": "v0.3.16", "closed_issues": list(range(1450, 1476))}, now=NOW)
        self.assertTrue(any("26 个测试版已验证 Issue" in m and "等）。" in m for m in b3.sent), b3.sent)
