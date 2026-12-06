"""换到备用微信号：启动时认出换了号，清掉读消息的水位（不回放、不漏），私聊主人核对清单。"""

import json
import os
import tempfile
import unittest

from fuxi_bridge.app import Bridge
from fuxi_bridge.messages import MessageReader


def bridge(state: str, wxid: str) -> Bridge:
    b = object.__new__(Bridge)
    b.self_wxid = wxid
    b.reader = MessageReader(cache=None, state_path=os.path.join(state, "watermarks.json"), self_wxid=wxid)
    return b


class AccountSwitchTest(unittest.TestCase):
    def test_first_run_records_then_switch_resets_watermarks(self):
        state = tempfile.mkdtemp()
        b = bridge(state, "wxid_main")
        self.assertEqual(b._check_account(), "", "第一次只记下来")
        b.reader.watermarks = {"g@chatroom": 9_000_000}
        b.reader._save()
        self.assertEqual(bridge(state, "wxid_main")._check_account(), "", "没换号不动水位")
        self.assertEqual(json.load(open(os.path.join(state, "watermarks.json"))), {"g@chatroom": 9_000_000})
        b2 = bridge(state, "wxid_backup")
        notice = b2._check_account()
        self.assertIn("【换号】", notice)
        self.assertIn("wxid_b…", notice)
        self.assertIn("docs/backup-account.md", notice)
        self.assertEqual(b2.reader.watermarks, {})
        self.assertEqual(json.load(open(os.path.join(state, "watermarks.json"))), {})
        acc = json.load(open(os.path.join(state, "account.json")))
        self.assertEqual((acc["wxid"], acc["prev"]), ("wxid_backup", "wxid_main"))
        self.assertEqual(bridge(state, "wxid_backup")._check_account(), "")


if __name__ == "__main__":
    unittest.main()
