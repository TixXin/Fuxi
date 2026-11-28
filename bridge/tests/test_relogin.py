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


if __name__ == "__main__":
    unittest.main()
