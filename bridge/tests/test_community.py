"""社区 PR & 插件市场上新播报测试：首扫基线、过滤本人与 bot、新 PR 私聊、合并群播报（不受营业时段限制，仅避开静默/夜间下线）、去重持久化。"""

import json
import os
import tempfile
import threading
import time
import unittest

from fuxi_bridge import community, settings
from fuxi_bridge.app import Bridge
from fuxi_bridge.sending import SendJob


def make_bridge():
    d = tempfile.mkdtemp()
    b = object.__new__(Bridge)
    b.self_wxid = "wxid_bot"
    b.kernel_ready = False
    b.paused = False
    b.masters = ["wxid_owner"]
    b.cfg = settings.Settings(os.path.join(d, "settings.json"), {})
    b.cfg.set("owners", "wxid_owner")
    b.cfg.set("announce_to", "g@chatroom")
    b.cfg.set("open_hours", "00:00-23:59")
    b.cfg.set("owner_notify_hours", "")
    b.cfg.set("community_notify", True)
    b.cfg.set("plugins_repo", "TixXin/fuyu-plugins")
    b.names_cache = {"g@chatroom": "浮屿用户交流群", "wxid_owner": "煜哥"}
    b._sent = []
    b._sent_ev = threading.Event()
    b._quiet = False

    b.owner_chat = lambda: "wxid_owner"
    b.resolve_chat = lambda s: s
    b._allowed_chat = lambda c: True
    b.in_quiet_hours = lambda: b._quiet
    b.name_of = lambda c: b.names_cache.get(c, c)

    def fake_send(job: SendJob):
        job.ok = True
        b._sent.append((job.chat, job.text))
        b._sent_ev.set()
        return job

    b.send = fake_send
    return b, d


def wait_sent(b, count: int, timeout: float = 2.0):
    deadline = time.monotonic() + timeout
    while len(b._sent) < count and time.monotonic() < deadline:
        time.sleep(0.02)
    return list(b._sent)


def pr_payload(num: int, title: str, user: str, state: str = "open", draft: bool = False,
               merged_at: str | None = None, body: str = "FreeControl 手机投屏控制插件"):
    return {
        "number": num,
        "title": title,
        "user": {"login": user},
        "state": state,
        "draft": draft,
        "merged_at": merged_at,
        "html_url": f"https://github.com/TixXin/fuyu-plugins/pull/{num}",
        "body": body,
    }


class CommunityWatcherTest(unittest.TestCase):
    def test_baseline_and_filter_owner_bots_ignore(self):
        b, d = make_bridge()
        b.cfg.set("community_ignore_users", "ci-helper")
        responses = [
            # 首次同步：历史 PR 不应触发任何通知
            [pr_payload(1, "历史插件", "alice", state="closed", merged_at="2026-01-01T00:00:00Z")],
            # 第二次：包含作者本人、bot、忽略名单、以及一位外部贡献者
            [
                pr_payload(1, "历史插件", "alice", state="closed", merged_at="2026-01-01T00:00:00Z"),
                pr_payload(2, "我自己的 PR", "TixXin"),
                pr_payload(3, "依赖升级", "dependabot[bot]"),
                pr_payload(4, "自动任务", "claude"),
                pr_payload(5, "被忽略账号", "ci-helper"),
                pr_payload(6, "新增 FreeControl 插件", "pdone", body="为浮屿接入 FreeControl 投屏控制"),
            ],
        ]
        idx = {"i": 0}

        def fake_http(url, etag=""):
            data = responses[idx["i"]]
            idx["i"] += 1
            return 200, {"ETag": f"e{idx['i']}"}, json.dumps(data).encode()

        cw = community.CommunityWatcher(b, os.path.join(d, "comm"), token="", http=fake_http)
        cw.sync_plugins("TixXin/fuyu-plugins", now=1000.0)
        time.sleep(0.05)
        self.assertEqual(b._sent, [])

        cw.sync_plugins("TixXin/fuyu-plugins", now=2000.0)
        sent = wait_sent(b, 1)
        self.assertEqual(len(sent), 1)
        chat, text = sent[0]
        self.assertEqual(chat, "wxid_owner")
        self.assertIn("插件市场新 PR", text)
        self.assertIn("@pdone", text)
        self.assertIn("FreeControl", text)
        self.assertIn("让 mac 看下插件市场 #6 PR", text)

    def test_draft_to_ready_and_merge_group_announcement_and_open_hours(self):
        b, d = make_bridge()
        responses = [
            [],
            # Draft PR 不立即发
            [pr_payload(10, "Draft 插件", "devA", state="open", draft=True)],
            # Draft 转 Ready → 私聊主人
            [pr_payload(10, "Draft 插件", "devA", state="open", draft=False)],
            # 合并（但此时处于静默时段，应暂存群播报，只私聊主人）
            [pr_payload(10, "Draft 插件", "devA", state="closed", draft=False, merged_at="2026-11-25T10:00:00Z")],
        ]
        idx = {"i": 0}

        def fake_http(url, etag=""):
            data = responses[idx["i"]]
            idx["i"] += 1
            return 200, {}, json.dumps(data).encode()

        cw = community.CommunityWatcher(b, os.path.join(d, "comm"), token="", http=fake_http)
        cw.sync_plugins("TixXin/fuyu-plugins", now=100.0)
        cw.sync_plugins("TixXin/fuyu-plugins", now=200.0)
        time.sleep(0.05)
        self.assertEqual(b._sent, [])

        # Draft -> Ready
        cw.sync_plugins("TixXin/fuyu-plugins", now=300.0)
        sent = wait_sent(b, 1)
        self.assertEqual(sent[0][0], "wxid_owner")
        self.assertIn("#10", sent[0][1])

        # 合并时处于静默时段：私聊主人立刻发，群播报暂存
        b._quiet = True
        cw.sync_plugins("TixXin/fuyu-plugins", now=400.0)
        sent = wait_sent(b, 2)
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[1][0], "wxid_owner")
        self.assertIn("插件已上架合并", sent[1][1])
        self.assertEqual(len(cw.state["pending_group"]), 1)

        # 静默结束，flush_group 发群播报
        b._quiet = False
        flushed = cw.flush_group(now=500.0)
        self.assertEqual(flushed, 1)
        sent = wait_sent(b, 3)
        self.assertEqual(sent[2][0], "g@chatroom")
        self.assertIn("浮屿插件市场上新啦", sent[2][1])
        self.assertIn("@devA", sent[2][1])
        self.assertEqual(cw.state["pending_group"], [])

    def test_main_repo_external_pr_events_and_dedup(self):
        b, d = make_bridge()
        cw = community.CommunityWatcher(b, os.path.join(d, "comm"), token="")
        evts = [
            {"type": "pr_opened", "number": 1300, "title": "feat: add international holidays",
             "user": "TixXin", "draft": False, "url": "https://github.com/TixXin/Fuyu/pull/1300", "body": ""},
            {"type": "pr_opened", "number": 1301, "title": "feat: support linux tray",
             "user": "contrib1", "draft": False, "url": "https://github.com/TixXin/Fuyu/pull/1301", "body": "补充 Linux 托盘图标支持"},
            {"type": "pr_merged", "number": 1301, "title": "feat: support linux tray",
             "user": "contrib1", "draft": False, "url": "https://github.com/TixXin/Fuyu/pull/1301", "body": "补充 Linux 托盘图标支持"},
        ]
        cw.on_main_events(evts, "TixXin/Fuyu", now=1000.0)
        sent = wait_sent(b, 2)
        chats = [c for c, _ in sent]
        self.assertIn("wxid_owner", chats)
        self.assertIn("g@chatroom", chats)
        owner_msg = next(t for c, t in sent if c == "wxid_owner")
        group_msg = next(t for c, t in sent if c == "g@chatroom")
        self.assertIn("主仓库外部新 PR", owner_msg)
        self.assertIn("外部 PR 已合并", owner_msg)
        self.assertNotIn("#1300", owner_msg)  # 过滤主人自己的 PR
        self.assertIn("感谢社区贡献者 @contrib1 为浮屿带来新更新", group_msg)
        self.assertIn("📌 补充 Linux 托盘图标支持", group_msg)
        self.assertIn("• PR #1301：feat: support linux tray", group_msg)
        self.assertIn("• 链接：https://github.com/TixXin/Fuyu/pull/1301", group_msg)

        # 重复喂相同事件应全部去重，不再发任何消息
        before = len(b._sent)
        cw.on_main_events(evts, "TixXin/Fuyu", now=1100.0)
        time.sleep(0.05)
        self.assertEqual(len(b._sent), before)

    def test_pr_merge_uses_kernel_one_sentence_summary_and_multi_layout(self):
        b, d = make_bridge()

        class FakeKernel:
            def complete(self, system, prompt, max_tokens=120):
                if "RowMenu" in prompt:
                    return "修复列表菜单在非节点事件触发时的前端报错"
                return "统一视图切换胶囊样式"

        b.kernel = FakeKernel()
        cw = community.CommunityWatcher(b, os.path.join(d, "comm"), token="")
        cw.on_main_events([
            {"type": "pr_merged", "number": 1837,
             "title": "fix(list): guard RowMenu event targets with instanceof Node (#1835)",
             "user": "Chenxuan-Xie", "draft": False,
             "url": "https://github.com/TixXin/Fuyu/pull/1837", "body": "## What changed\nGuard contains()"},
        ], "TixXin/Fuyu", now=2000.0)
        sent = wait_sent(b, 2)
        group_msg = next(t for c, t in sent if c == "g@chatroom")
        self.assertIn("感谢社区贡献者 @Chenxuan-Xie 为浮屿带来新更新", group_msg)
        self.assertIn("📌 修复列表菜单在非节点事件触发时的前端报错", group_msg)
        self.assertIn("• PR #1837：fix(list): guard RowMenu event targets with instanceof Node (#1835)", group_msg)

        # 多条主仓库 PR 合并时使用编号分段排版
        multi = community.CommunityWatcher._render_group_announcement([
            {"kind": "main", "number": 1837, "user": "Chenxuan-Xie", "title": "fix(list): guard",
             "summary": "修复列表菜单前端报错", "url": "https://github.com/TixXin/Fuyu/pull/1837"},
            {"kind": "main", "number": 1838, "user": "devB", "title": "feat(ui): polish",
             "summary": "统一视图切换胶囊样式", "url": "https://github.com/TixXin/Fuyu/pull/1838"},
        ])
        self.assertIn("1. PR #1837（by @Chenxuan-Xie）", multi)
        self.assertIn("   简介：修复列表菜单前端报错", multi)
        self.assertIn("2. PR #1838（by @devB）", multi)
        self.assertIn("   简介：统一视图切换胶囊样式", multi)

    def test_group_announcement_ignores_open_hours_but_respects_night_offline(self):
        b, d = make_bridge()
        # 即使营业时段设在完全不相交的时间，外部 PR 合并也应立刻发群
        b.cfg.set("open_hours", "10:00-21:30")
        ts_2255 = time.mktime((2026, 12, 8, 22, 55, 0, 0, 0, -1))

        class FakeNight:
            busy = False
            offline = False

            def active(self, bridge, now=None):
                return self.offline

        b.night = FakeNight()
        cw = community.CommunityWatcher(b, os.path.join(d, "comm"), token="")

        # 夜间下线时暂存，不发群
        b.night.offline = True
        cw.on_main_events([{
            "type": "pr_merged", "number": 1801, "title": "feat(island): unify view switcher pills",
            "user": "ShengLin1001", "draft": False, "url": "https://github.com/TixXin/Fuyu/pull/1801", "body": "",
        }], "TixXin/Fuyu", now=ts_2255)
        wait_sent(b, 1)
        time.sleep(0.05)
        self.assertEqual(len(b._sent), 1)
        self.assertEqual(b._sent[0][0], "wxid_owner")
        self.assertEqual(len(cw.state["pending_group"]), 1)

        # 恢复在线后（仍在 22:55，营业时段外），立刻发群
        b.night.offline = False
        flushed = cw.flush_group(now=ts_2255 + 60)
        self.assertEqual(flushed, 1)
        sent = wait_sent(b, 2)
        self.assertEqual(sent[1][0], "g@chatroom")
        self.assertIn("#1801", sent[1][1])
        self.assertIn("@ShengLin1001", sent[1][1])
        self.assertEqual(cw.state["pending_group"], [])

    def test_sync_failure_backs_off_instead_of_retrying_every_tick(self):
        b, d = make_bridge()
        calls = {"n": 0}

        def bad_http(url, etag=""):
            calls["n"] += 1
            self.assertIn("per_page=10", url)
            raise OSError("truncated stream")

        cw = community.CommunityWatcher(b, os.path.join(d, "comm"), token="", http=bad_http)
        cw.tick(now=1000.0)
        first_calls = calls["n"]
        self.assertGreaterEqual(first_calls, 1)
        # 2 分钟后仍在退避窗口内，不重复请求
        cw.tick(now=1120.0)
        self.assertEqual(calls["n"], first_calls)
        # 超过首次退避（5 分钟）才再次尝试
        cw.tick(now=1305.0)
        self.assertGreater(calls["n"], first_calls)

    def test_market_index_baseline_and_official_new_plugin_announcement(self):
        b, d = make_bridge()
        idx_v1 = {
            "plugins": [
                {
                    "name": "@fuyu/weather",
                    "publisher": {"github": "TixXin", "official": True},
                    "versions": [{
                        "version": "1.0.0",
                        "repository": "https://github.com/TixXin/fuyu-weather",
                        "manifest": {
                            "displayName": {"zh-CN": "天气组件", "en": "Weather"},
                            "description": {"zh-CN": "实时显示本地天气与空气质量"},
                        },
                    }],
                }
            ]
        }
        idx_v2 = {
            "plugins": idx_v1["plugins"] + [
                {
                    "name": "@fuyu/health-reminders",
                    "publisher": {"github": "TixXin", "official": True},
                    "versions": [{
                        "version": "1.0.0",
                        "repository": "https://github.com/TixXin/fuyu-health-reminders",
                        "manifest": {
                            "displayName": {"zh-CN": "健康提醒", "en": "Health Reminders"},
                            "description": {"zh-CN": "定时提醒喝水、久坐起身与护眼休息，支持灵动岛轻量弹出"},
                        },
                    }],
                }
            ]
        }
        responses = [idx_v1, idx_v2, idx_v2]
        cursor = {"i": 0}

        def fake_http(url, etag=""):
            self.assertIn("contents/index.v3.json", url)
            data = responses[cursor["i"]]
            cursor["i"] += 1
            return 200, {"ETag": f"m{cursor['i']}"}, json.dumps(data).encode()

        cw = community.CommunityWatcher(b, os.path.join(d, "comm"), token="", http=fake_http)
        # 首次同步只建基线，不刷旧插件
        cw.sync_market_index("TixXin/fuyu-plugins", now=1000.0)
        time.sleep(0.05)
        self.assertEqual(b._sent, [])

        # 第二次新增官方插件 → 群播报（不刷主人私聊）
        cw.sync_market_index("TixXin/fuyu-plugins", now=2000.0)
        sent = wait_sent(b, 1)
        self.assertEqual(len(sent), 1)
        chat, text = sent[0]
        self.assertEqual(chat, "g@chatroom")
        self.assertIn("🎉 浮屿插件市场上新啦！", text)
        self.assertNotIn("感谢 @TixXin", text)
        self.assertIn("📌 定时提醒喝水、久坐起身与护眼休息，支持灵动岛轻量弹出", text)
        self.assertIn("• 插件：健康提醒（v1.0.0 · 官方插件）", text)
        self.assertIn("• 链接：https://github.com/TixXin/fuyu-health-reminders", text)
        self.assertIn("设置 → 插件市场", text)

        # 第三次无新增 → 去重不重发
        cw.sync_market_index("TixXin/fuyu-plugins", now=3000.0)
        time.sleep(0.05)
        self.assertEqual(len(b._sent), 1)

    def test_tick_enriches_publish_pr_from_market_index_and_dedups(self):
        b, d = make_bridge()
        publish_body = (
            "上架 `@abramovathekla621/crypto-ticker` 0.1.1。\n\n"
            "- 插件 / Plugin: `@abramovathekla621/crypto-ticker`\n"
            "- 源码 / Source: https://github.com/abramovathekla621/fuyu-crypto-ticker\n"
            "- 提交 / Commit: `abc1234`\n"
            "- 插件目录 / Folder: `plugins/v3/abramovathekla621/crypto-ticker`\n\n"
            "### 审核说明 / Review Notes\n"
            "已通过 `fuyu-plugin check` 校验。\n\n"
            "---\n<sub>由 `fuyu-plugin publish` 生成</sub>"
        )
        pr_round = [
            [],
            [pr_payload(67, "上架 加密行情 0.1.1 / List Crypto 0.1.1", "abramovathekla621",
                        state="closed", merged_at="2026-12-09T04:00:00Z", body=publish_body)],
        ]
        idx_round = [
            {"plugins": []},
            {"plugins": [{
                "name": "@abramovathekla621/crypto-ticker",
                "publisher": {"github": "abramovathekla621", "official": False},
                "versions": [{
                    "version": "0.1.1",
                    "repository": "https://github.com/abramovathekla621/fuyu-crypto-ticker",
                    "manifest": {
                        "displayName": {"zh-CN": "加密行情", "en": "Crypto Ticker"},
                        "description": {"zh-CN": "实时追踪 BTC、ETH 等主流加密货币价格与涨跌幅"},
                    },
                }],
            }]},
        ]
        step = {"pr": 0, "idx": 0}

        def fake_http(url, etag=""):
            if "contents/index.v3.json" in url:
                data = idx_round[step["idx"]]
                step["idx"] += 1
                return 200, {}, json.dumps(data).encode()
            data = pr_round[step["pr"]]
            step["pr"] += 1
            return 200, {}, json.dumps(data).encode()

        cw = community.CommunityWatcher(b, os.path.join(d, "comm"), token="", http=fake_http)
        # 第 1 轮：建基线
        cw.tick(now=1000.0)
        time.sleep(0.05)
        self.assertEqual(b._sent, [])

        # 第 2 轮：PR #67 合并且 index.v3.json 已更新 → 只发 1 条群播报，同时带 PR 链接 + index 中文简介
        cw.tick(now=2000.0)
        sent = wait_sent(b, 2)
        group_msgs = [t for c, t in sent if c == "g@chatroom"]
        self.assertEqual(len(group_msgs), 1)
        gmsg = group_msgs[0]
        self.assertIn("🎉 浮屿插件市场上新啦！感谢 @abramovathekla621 贡献～", gmsg)
        self.assertIn("📌 实时追踪 BTC、ETH 等主流加密货币价格与涨跌幅", gmsg)
        self.assertIn("• 插件：加密行情（v0.1.1）", gmsg)
        self.assertIn("• PR #67：https://github.com/TixXin/fuyu-plugins/pull/67", gmsg)
        self.assertNotIn("fuyu-plugin publish", gmsg)

        # 多插件渲染检查
        multi = community.CommunityWatcher._render_group_announcement([
            {"kind": "plugin", "repo": "TixXin/fuyu-plugins", "number": 0, "title": "健康提醒",
             "version": "1.0.0", "user": "TixXin", "official": True,
             "summary": "定时提醒喝水与护眼休息", "url": "https://github.com/TixXin/fuyu-health-reminders"},
            {"kind": "plugin", "repo": "TixXin/fuyu-plugins", "number": 67, "title": "加密行情",
             "version": "0.1.1", "user": "abramovathekla621", "official": False,
             "summary": "实时追踪加密货币价格与涨跌幅", "url": "https://github.com/TixXin/fuyu-plugins/pull/67"},
        ])
        self.assertIn("1. 健康提醒（v1.0.0 · 官方插件）", multi)
        self.assertIn("   📌 定时提醒喝水与护眼休息", multi)
        self.assertIn("2. 加密行情（v0.1.1 · by @abramovathekla621）", multi)
        self.assertIn("   PR #67：https://github.com/TixXin/fuyu-plugins/pull/67", multi)


if __name__ == "__main__":
    unittest.main()
