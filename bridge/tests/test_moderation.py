"""群治理：广告打分、模型确认、刷屏、只提醒主人一次、主人和关掉时不管。合成数据。"""

import os
import tempfile
import time
import unittest
from unittest import mock

from fuxi_bridge import moderation as md
from fuxi_bridge.messages import Message

CHAT = "g@chatroom"
NOW = time.time() - 3600


def msg(text, sender="wxid_x", n=1, t=NOW, mtype="text"):
    return Message(chat=CHAT, local_id=n, sort_seq=n, type=mtype, sender=sender, is_self=False,
                   create_time=int(t), text=text, source="", shard="m0")


def make(model='{"spam": true, "why": "拉人做兼职"}', on=True):
    b = mock.Mock()
    b.cfg = {"group_moderation": on}
    b.masters = ["wxid_me"]
    b.name_of = lambda c: "浮屿用户交流群" if c == CHAT else c
    b.feedback.complete = mock.Mock(return_value=model) if model is not None else None
    b.notify_owner = mock.Mock()
    return b, md.Moderation(b, os.path.join(tempfile.mkdtemp(), "moderation.json"))


AD = "兼职日结，加我微信 abc12345 带你赚，宝妈也能做"


class ScoreTest(unittest.TestCase):
    def test_scores(self):
        s, why = md.ad_score(AD)
        self.assertGreaterEqual(s, md.AD_SCORE)
        self.assertTrue(any("引流词" in w for w in why))
        self.assertLess(md.ad_score("开了代理之后邮箱配置还是报错，代理怎么设置")[0], md.AD_SCORE, "聊网络代理不算")
        self.assertLess(md.ad_score("新版在这 https://github.com/TixXin/Fuyu/releases")[0], md.AD_SCORE)
        self.assertGreaterEqual(md.ad_score("进群领资料 https://weixin.qq.com/g/AbCd 联系 13812345678")[0], md.AD_SCORE)
        self.assertEqual(md.ad_score("[名片] 小助手", "card")[0], 2)
        self.assertEqual(md.ad_score("[名片] 小助手", "card", new_member=True)[0], 3, "刚进群就发名片")


class FlowTest(unittest.TestCase):
    def test_ad_confirmed_tells_owner_once(self):
        b, m = make()
        self.assertEqual(m.observe(msg(AD), "小王", AD), "ad")
        told = b.notify_owner.call_args[0][0]
        self.assertIn("【群治理】「浮屿用户交流群」里 小王 疑似发广告", told)
        self.assertIn("模型：拉人做兼职", told)
        self.assertIn("不踢人", told)
        m.observe(msg(AD, n=2, t=NOW + 600), "小王", AD)
        self.assertEqual(b.notify_owner.call_count, 1, "6 小时内同一个人同一类只提醒一次")
        self.assertEqual(len(m.state["flags"]), 2)
        self.assertIn("小王：广告", m.listing())

    def test_model_says_not_spam(self):
        b, m = make(model='{"spam": false, "why": "在聊插件"}')
        self.assertEqual(m.observe(msg(AD), "小王", AD), "")
        b.notify_owner.assert_not_called()

    def test_no_model_falls_back_to_rules(self):
        b, m = make(model=None)
        self.assertEqual(m.observe(msg(AD), "小王", AD), "ad")

    def test_flood_and_repeat_and_raid(self):
        b, m = make()
        for k in range(md.FLOOD_N):
            kind = m.observe(msg(f"第{k}条消息啊", n=k, t=NOW + k), "小李", f"第{k}条消息啊")
        self.assertEqual(kind, "flood")
        b2, m2 = make()
        for k in range(md.REPEAT_N):
            kind = m2.observe(msg("大家快来看看这个", n=k, t=NOW + 30 * k), "小赵", "大家快来看看这个")
        self.assertEqual(kind, "flood")
        b3, m3 = make()
        for k in range(md.RAID_N):
            kind = m3.observe(msg("复制这段话发到群里", sender=f"wxid_{k}", n=k, t=NOW + k * 20), f"人{k}", "复制这段话发到群里")
        self.assertEqual(kind, "flood")
        self.assertIn("3 个以上的人", m3.state["flags"][-1]["why"][0])

    def test_owner_off_and_normal_chat_ignored(self):
        b, m = make()
        self.assertEqual(m.observe(msg(AD, sender="wxid_me"), "煜", AD), "")
        self.assertEqual(m.observe(msg("岛贴不到顶了，怎么办"), "小林", "岛贴不到顶了，怎么办"), "")
        b2, m2 = make(on=False)
        self.assertEqual(m2.observe(msg(AD), "小王", AD), "")
        b.feedback.complete.assert_not_called()
        self.assertIn("还没有", m2.listing())


if __name__ == "__main__":
    unittest.main()
