"""定时重登：界面流程（假微信窗口状态机）和调度。"""

import os
import tempfile
import threading
import unittest
from unittest import mock

import numpy as np

from fuxi_bridge import relogin, settings

MAIN, MENU, SET, LOGIN = "1", "2", "3", "4"


class FakeWeChat:
    """按点击切换窗口：主窗口 → ≡ 菜单 → 设置 → 确认框 → 登录小窗 → 主窗口。"""

    def __init__(self, mode="自动", keep=True, after_logout="enter"):
        self._lock = threading.Lock()
        self._current_chat = "某群"
        self.mode, self.keep, self.after_logout = mode, keep, after_logout
        self.wins = {MAIN: (1564, 1280)}
        self.confirm = False
        self.clicks, self.keys = [], []

    # Sender 接口
    def _windows(self):
        return [(w, ww, hh) for w, (ww, hh) in self.wins.items()]

    def window(self):
        return MAIN

    def window_state(self):
        ws = [x[1] for x in self._windows()]
        return "ok" if any(x >= 1000 and x != 1280 for x in ws) else ("login" if any(x >= 300 for x in ws) else "missing")

    def _run(self, *args):
        if args[:2] == ("xdotool", "key"):
            self.keys.append(args[-1])
            if args[-1] == "Escape":
                if self.confirm:
                    self.confirm = False
                    self.wins.pop(SET, None)
                else:
                    self.wins.pop(SET, None) or self.wins.pop(MENU, None)
        return ""

    def _ocr_boxes(self, w):
        if w == MENU:
            return [(80, 60, "聊天文件", 1.0), (80, 400, "设置", 1.0)]
        if w == SET:
            boxes = [(135, 123, "账号与存储", 1.0), (1130, 226, "退出登录", 1.0), (459, 336, "登录方式", 1.0),
                     (1087, 356, self.mode, 1.0), (486, 467, "保留聊天记录", 1.0)]
            if self.confirm:
                boxes += [(642, 531, "确定退出登录?", 1.0), (522, 632, "确定", 1.0), (762, 632, "取消", 1.0)]
            return boxes
        if w == LOGIN:
            if self.after_logout == "qr":
                return [(280, 500, "扫码登录", 1.0)]
            return [(500, 515, "浮汐 - Fuxi", 1.0), (279, 590, "进入微信", 1.0)]
        return []

    def _capture(self, w):
        img = np.full((1120, 1280, 3), 250, np.uint8)
        if self.keep:
            img[457:477, 1150:1210] = (100, 200, 30)   # BGR 绿色开关
        return mock.Mock(bgr=img)

    def _click_in(self, w, cx, cy):
        self.clicks.append((w, cx, cy))
        if w == MAIN and (cx, cy) == (60, 1210):
            self.wins[MENU] = (256, 380)
        elif w == MENU and (cx, cy) == (80, 400):
            self.wins.pop(MENU)
            self.wins[SET] = (1280, 1120)
        elif w == SET and (cx, cy) == (1130, 226):
            self.confirm = True
        elif w == SET and (cx, cy) == (522, 632) and self.confirm:
            self.wins = {LOGIN: (560, 760)}
        elif w == LOGIN and (cx, cy) == (279, 590):
            self.wins = {MAIN: (1564, 1280)}


def run(fake, **kw):
    with mock.patch("fuxi_bridge.relogin.time.sleep"):
        return relogin.logout_relogin(fake, login_timeout=0, **kw)


class FlowTest(unittest.TestCase):
    def test_logs_out_and_back_in(self):
        f = FakeWeChat()
        self.assertEqual(run(f), "ok")
        self.assertIn((SET, 522, 632), f.clicks)     # 确定退出登录
        self.assertEqual(f.clicks[-1], (LOGIN, 279, 590))   # 进入微信
        self.assertIsNone(f._current_chat)            # 下次发消息重新搜索会话
        self.assertFalse(f._lock.locked())

    def test_manual_login_mode_does_not_log_out(self):
        f = FakeWeChat(mode="手机确认")
        res = run(f)
        self.assertIn("自动", res)
        self.assertNotIn((SET, 1130, 226), f.clicks)
        self.assertNotIn(SET, f.wins)                 # 设置窗口关掉了
        self.assertEqual(f.window_state(), "ok")

    def test_history_off_does_not_log_out(self):
        f = FakeWeChat(keep=False)
        self.assertIn("保留聊天记录", run(f))
        self.assertNotIn((SET, 1130, 226), f.clicks)
        self.assertNotIn(SET, f.wins)

    def test_qr_after_logout_is_reported(self):
        f = FakeWeChat(after_logout="qr")
        self.assertEqual(run(f), "要扫码登录")
        self.assertNotIn((LOGIN, 279, 590), f.clicks)


class ParseTest(unittest.TestCase):
    def test_hours(self):
        self.assertEqual(relogin.parse_hours("3-5"), (3, 5))
        self.assertEqual(relogin.parse_hours("5～3"), (3, 5))
        self.assertEqual(relogin.parse_hours("4"), (4, 4))
        self.assertEqual(relogin.parse_hours("0.2-0.5"), (1, 1))
        self.assertEqual(relogin.parse_hours("乱写"), (3, 5))


def bridge(on=True):
    from fuxi_bridge.app import Bridge

    b = object.__new__(Bridge)
    b.cfg = settings.Settings(os.path.join(tempfile.mkdtemp(), "s.json"), {})
    b.cfg.set("relogin_cycle", on)
    b.paused, b.halted = False, ""
    b.sender = mock.Mock()
    b.sender.window_state.return_value = "ok"
    b.jobs = []
    b.enqueue = lambda job: b.jobs.append(job) or job
    return b


class CycleTest(unittest.TestCase):
    def test_schedule_and_enqueue_once(self):
        b = bridge()
        c = relogin.ReloginCycle(rand=lambda lo, hi: (lo, hi) and 4.0)
        c.tick(b, now=1000)
        self.assertEqual(c.next_at, 1000 + 4 * 3600)
        c.tick(b, now=1000 + 3600)
        self.assertEqual(b.jobs, [])
        c.tick(b, now=1000 + 4 * 3600)
        self.assertEqual(len(b.jobs), 1)
        self.assertEqual(c.next_at, 1000 + 8 * 3600)
        c.tick(b, now=1000 + 9 * 3600)     # 上一个还没做完：不重复排
        self.assertEqual(len(b.jobs), 1)

    def test_off_paused_and_offline(self):
        b = bridge(on=False)
        c = relogin.ReloginCycle(rand=lambda lo, hi: 3.0)
        c.tick(b, now=0)
        self.assertIsNone(c.next_at)
        b = bridge()
        c.tick(b, now=0)
        b.paused = True
        c.tick(b, now=3 * 3600)
        self.assertEqual(b.jobs, [])
        self.assertEqual(c.next_at, 3 * 3600 + relogin.RETRY_LATER)
        b.paused = False
        b.sender.window_state.return_value = "login"
        c.tick(b, now=c.next_at)
        self.assertEqual(b.jobs, [])

    def test_range_setting_used(self):
        b = bridge()
        b.cfg.set("relogin_every", "3-5")
        seen = []
        c = relogin.ReloginCycle(rand=lambda lo, hi: seen.append((lo, hi)) or lo)
        c.tick(b, now=0)
        self.assertEqual(seen, [(3, 5)])

    def test_success_triggers_key_rescan_path(self):
        b = bridge()
        c = relogin.ReloginCycle()
        with mock.patch("fuxi_bridge.relogin.logout_relogin", return_value="ok"):
            self.assertEqual(c.run(b), "ok")
        self.assertEqual(b._last_wx_state, "login")

    def test_relogin_tick_stays_out_while_cycling(self):
        b = bridge()
        b.sender.window_state.return_value = "login"
        b.relogin_timer = relogin.ReloginCycle()
        b.relogin_timer.job = mock.Mock()
        b.relogin_timer.job.done.is_set.return_value = False
        self.assertEqual(b._relogin_tick(), ("cycling", ""))
        b.sender.auto_relogin.assert_not_called()


def at(day, hh, mm=0):
    import time as _t
    return _t.mktime((2026, 11, day, hh, mm, 0, 0, 0, -1))


def finish(job):
    res = job.action()
    job.done.set()
    return res


class NightOfflineTest(unittest.TestCase):
    def test_window(self):
        self.assertEqual(relogin.window_start("02:00-06:00", at(29, 3)), at(29, 2))
        self.assertIsNone(relogin.window_start("02:00-06:00", at(29, 6)))
        self.assertIsNone(relogin.window_start("02:00-06:00", at(29, 1, 59)))
        self.assertEqual(relogin.window_start("23:00-05:00", at(29, 1)), at(28, 23))
        self.assertEqual(relogin.window_start("23:00-05:00", at(29, 23, 30)), at(29, 23))
        self.assertIsNone(relogin.window_start("", at(29, 3)))
        self.assertIsNone(relogin.window_start("乱写", at(29, 3)))

    def test_logout_at_start_login_at_end(self):
        b = bridge()
        b.cfg.set("night_offline", "02:00-06:00")
        n = relogin.NightOffline()
        n.tick(b, now=at(29, 1, 59))
        self.assertEqual(b.jobs, [])
        n.tick(b, now=at(29, 2))
        self.assertEqual(len(b.jobs), 1)
        with mock.patch("fuxi_bridge.relogin.logout_only", return_value="ok") as lo:
            self.assertEqual(finish(b.jobs[0]), "ok")
        lo.assert_called_once()
        b.sender.window_state.return_value = "login"
        n.tick(b, now=at(29, 2, 1))
        n.tick(b, now=at(29, 4))
        self.assertEqual(len(b.jobs), 1)            # 这一晚已经退过了
        n.tick(b, now=at(29, 6))
        self.assertEqual(len(b.jobs), 2)            # 到点登回来
        with mock.patch("fuxi_bridge.relogin.login_only", return_value="ok"):
            self.assertEqual(finish(b.jobs[1]), "ok")
        self.assertEqual(b._last_wx_state, "login")  # 会重扫密钥
        n.tick(b, now=at(29, 6, 1))
        self.assertEqual(len(b.jobs), 2)

    def test_owner_logs_in_during_window_is_left_alone(self):
        b = bridge()
        b.cfg.set("night_offline", "02:00-06:00")
        n = relogin.NightOffline()
        n.tick(b, now=at(29, 2))
        with mock.patch("fuxi_bridge.relogin.logout_only", return_value="ok"):
            finish(b.jobs[0])
        b.sender.window_state.return_value = "ok"   # 主人半夜手动登回来
        n.tick(b, now=at(29, 3))
        self.assertEqual(len(b.jobs), 1)
        n.tick(b, now=at(30, 2))                    # 第二晚照常退
        self.assertEqual(len(b.jobs), 2)

    def test_failed_logout_retries_three_times(self):
        b = bridge()
        b.cfg.set("night_offline", "02:00-06:00")
        n = relogin.NightOffline()
        with mock.patch("fuxi_bridge.relogin.logout_only", return_value="登录方式不是「自动」"), \
                mock.patch("fuxi_bridge.relogin.time.time", side_effect=lambda: t[0]):
            t = [at(29, 2)]
            for i in range(5):
                n.tick(b, now=t[0])
                if len(b.jobs) > i:
                    finish(b.jobs[i])
                n.tick(b, now=t[0] + 60)            # 退避期内不重试
                t[0] += relogin.RETRY_LATER
        self.assertEqual(len(b.jobs), relogin.NightOffline.MAX_TRIES)

    def test_already_offline_is_not_logged_out(self):
        b = bridge()
        b.cfg.set("night_offline", "02:00-06:00")
        b.sender.window_state.return_value = "login"
        n = relogin.NightOffline()
        n.tick(b, now=at(29, 2))
        self.assertEqual(b.jobs, [])

    def test_bridge_quiet_during_window(self):
        b = bridge()
        b.cfg.set("night_offline", "00:00-24:00")
        b.sender.window_state.return_value = "login"
        b.night = relogin.NightOffline()
        self.assertEqual(b._relogin_tick(), ("night_offline", ""))
        b.sender.auto_relogin.assert_not_called()
        c = relogin.ReloginCycle(rand=lambda lo, hi: 3.0)
        c.next_at = 0
        c.tick(b, now=100)
        self.assertEqual(b.jobs, [])                # 定时重登也不动

    def _night_out(self, n, b, res="在等手机确认"):
        """02:00 退出、06:00 点进入微信，结果是 res；返回 06:00 那个登录任务的结果。"""
        b.cfg.set("night_offline", "02:00-06:00")
        n.tick(b, now=at(29, 2))
        with mock.patch("fuxi_bridge.relogin.logout_only", return_value="ok"):
            finish(b.jobs[-1])
        b.sender.window_state.return_value = "login"
        n.tick(b, now=at(29, 6))
        with mock.patch("fuxi_bridge.relogin.login_only", return_value=res):
            return finish(b.jobs[-1])

    def test_needs_phone_after_night_turns_it_off_and_tells_owner(self):
        b = bridge()
        b.notify_owner = mock.Mock()
        n = relogin.NightOffline()
        self._night_out(n, b)
        n.tick(b, now=at(29, 6, 3))
        self.assertEqual(b.cfg.get("night_offline"), "02:00-06:00")   # 还在等它自己登回来
        n.tick(b, now=at(29, 6, 6))
        self.assertEqual(b.cfg.get("night_offline"), "")              # 登不回来：夜里不再退
        b.notify_owner.assert_not_called()                            # 微信还没登上，私聊发不出去
        n.tick(b, now=at(29, 9))
        b.notify_owner.assert_not_called()
        b.sender.window_state.return_value = "ok"                     # 主人扫码登上了
        n.tick(b, now=at(29, 10, 5))
        b.notify_owner.assert_called_once()
        text = b.notify_owner.call_args[0][0]
        for part in ("02:00-06:00", "10:05", "245 分钟", "在等手机确认", "/设置 夜间下线 02:00-06:00"):
            self.assertIn(part, text)
        n.tick(b, now=at(29, 10, 6))
        b.notify_owner.assert_called_once()
        jobs = len(b.jobs)
        n.tick(b, now=at(30, 2))
        self.assertEqual(len(b.jobs), jobs)                           # 第二晚不再退出

    def test_back_by_itself_keeps_night_offline(self):
        b = bridge()
        b.notify_owner = mock.Mock()
        n = relogin.NightOffline()
        self.assertEqual(self._night_out(n, b, res="ok"), "ok")
        b.sender.window_state.return_value = "ok"
        n.tick(b, now=at(29, 6, 1))
        n.tick(b, now=at(29, 7))
        self.assertEqual(b.cfg.get("night_offline"), "02:00-06:00")
        self.assertNotIn("end_at", n.st)
        b.notify_owner.assert_not_called()

    def test_owner_changed_setting_is_left_alone(self):
        b = bridge()
        b.notify_owner = mock.Mock()
        n = relogin.NightOffline()
        self._night_out(n, b)
        b.cfg.set("night_offline", "03:00-05:00")
        n.tick(b, now=at(29, 6, 6))
        self.assertEqual(b.cfg.get("night_offline"), "03:00-05:00")
        b.sender.window_state.return_value = "ok"
        n.tick(b, now=at(29, 8))
        b.notify_owner.assert_not_called()

    def test_not_our_logout_is_not_blamed(self):
        b = bridge()
        b.notify_owner = mock.Mock()
        b.cfg.set("night_offline", "02:00-06:00")
        b.sender.window_state.return_value = "login"   # 时段开始前就掉线了
        n = relogin.NightOffline()
        n.tick(b, now=at(29, 2))
        n.tick(b, now=at(29, 6))
        n.tick(b, now=at(29, 7))
        self.assertEqual(b.cfg.get("night_offline"), "02:00-06:00")

    def test_restart_after_window_still_checks(self):
        path = os.path.join(tempfile.mkdtemp(), "night.json")
        b = bridge()
        b.notify_owner = mock.Mock()
        b.cfg.set("night_offline", "02:00-06:00")
        n = relogin.NightOffline(path)
        n.tick(b, now=at(29, 2))
        with mock.patch("fuxi_bridge.relogin.logout_only", return_value="ok"):
            finish(b.jobs[-1])
        b.sender.window_state.return_value = "login"
        n = relogin.NightOffline(path)                 # 桥接夜里重启，06:10 才起来
        n.tick(b, now=at(29, 6, 10))
        self.assertEqual(len(b.jobs), 2)               # 照样点进入微信
        with mock.patch("fuxi_bridge.relogin.login_only", return_value="要扫码登录"):
            finish(b.jobs[-1])
        n = relogin.NightOffline(path)                 # 又重启一次
        n.tick(b, now=at(29, 6, 20))
        self.assertEqual(b.cfg.get("night_offline"), "")
        self.assertEqual(n.st["notice"]["why"], "要扫码登录")

    def test_no_alert_for_planned_offline(self):
        import time as _t
        b = bridge()
        b.cfg.set("night_offline", "00:00-24:00")
        b.night = relogin.NightOffline()
        b.sender.window_state.return_value = "login"
        b.keyring = mock.Mock(keys={"session/session.db": 1, "message/message_0.db": 1})
        b.last_poll_ok_at = b.kernel_ok_at = _t.time()
        b.last_abort = (_t.time(), "进入会话时出错：找不到微信主窗口（未登录、待确认或已退出），放弃发送")
        self.assertEqual(b.problems(), [])
        b.cfg.set("night_offline", "")
        self.assertEqual(len(b.problems()), 2)


if __name__ == "__main__":
    unittest.main()
