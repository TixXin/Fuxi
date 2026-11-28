"""异常恢复后补回：掉线时长判断、等待、暂停时留着、解除熔断也补。"""

import unittest
from unittest import mock

from fuxi_bridge import outage


def bridge():
    b = mock.Mock()
    b.paused, b.halted = False, ""
    b.in_quiet_hours.return_value = False
    b.keyring.keys = {"session/session.db": "k"}
    b._boot_catchup.return_value = 2
    return b


class OutageTest(unittest.TestCase):
    def test_short_outage_needs_no_catchup(self):
        o = outage.OutageCatchup()
        o.note_state("login", now=1000)
        o.note_state("ok", now=1030)          # 定时重登那种 30 秒的
        self.assertIsNone(o.since)

    def test_long_outage_catches_up_after_settling(self):
        o = outage.OutageCatchup()
        b = bridge()
        o.note_state("login", now=10_000)
        o.note_state("login", now=12_000)     # 一直掉着：起点不变
        self.assertEqual(o.tick(b, now=12_000), 0)
        o.note_state("ok", now=33_000)        # 掉了 23000 秒（约 6.4 小时）
        self.assertEqual(o.since, 10_000 - outage.MARGIN)
        self.assertEqual(o.tick(b, now=33_010), 0)      # 先等同步
        b._boot_catchup.assert_not_called()
        self.assertEqual(o.tick(b, now=33_000 + outage.SETTLE), 2)
        b._boot_catchup.assert_called_once_with(minutes=389, label="异常补回")
        self.assertIsNone(o.since)
        self.assertEqual(o.tick(b, now=40_000), 0)      # 只补一次

    def test_waits_while_paused_quiet_or_without_keys(self):
        o = outage.OutageCatchup()
        b = bridge()
        o.request(1000, "解除熔断", now=2000)
        b.paused = True
        self.assertEqual(o.tick(b, now=3000), 0)
        b.paused = False
        b.in_quiet_hours.return_value = True
        self.assertEqual(o.tick(b, now=3000), 0)
        b.in_quiet_hours.return_value = False
        b.keyring.keys = {}
        self.assertEqual(o.tick(b, now=3000), 0)
        b._boot_catchup.assert_not_called()
        b.keyring.keys = {"session/session.db": "k"}
        self.assertEqual(o.tick(b, now=3000), 2)
        b._boot_catchup.assert_called_once_with(minutes=34, label="异常补回")

    def test_capped_and_merged(self):
        o = outage.OutageCatchup()
        b = bridge()
        o.request(5000, "解除熔断", now=6000)
        o.request(1000, "微信掉线 60 分钟后恢复", now=6000)   # 取更早的起点
        self.assertEqual(o.since, 1000)
        o.tick(b, now=1000 + 30 * 3600)
        b._boot_catchup.assert_called_once_with(minutes=outage.MAX_MINUTES, label="异常补回")

    def test_resume_requests_catchup_from_halt(self):
        from fuxi_bridge import handlers

        b = mock.Mock()
        b.halted, b.halted_at = "10:00 发往「某群」后核对失败", 1234.0
        b.outage = outage.OutageCatchup()
        handlers.resume(b)
        self.assertEqual(b.halted, "")
        self.assertEqual(b.outage.since, 1234.0)

    def test_relogin_tick_feeds_outage(self):
        import os
        import tempfile
        from fuxi_bridge import settings
        from fuxi_bridge.app import Bridge

        b = object.__new__(Bridge)
        b.paused = False
        b.cfg = settings.Settings(os.path.join(tempfile.mkdtemp(), "s.json"), {})
        b.sender = mock.Mock()
        b.keyring = mock.Mock()
        b.outage = outage.OutageCatchup()
        b.sender.window_state.return_value = "missing"
        b._relogin_tick()
        self.assertIsNotNone(b.outage.down_since)
        b.outage.down_since -= 600
        b.sender.window_state.return_value = "ok"
        b._relogin_tick()
        self.assertIsNotNone(b.outage.since)


if __name__ == "__main__":
    unittest.main()
