"""主人「合并」接得住、桥接层发的话进内核记忆、做不到的事直说。

回归用例来自 2026-12-01 / 12-02 两段真实私聊：
- 05:35 浮汐发「【代理出 PR 了】… PR #1371」，08:04 主人回「合并」，浮汐答「「合并」是啥意思，没看懂」；
- 19:39 主人说「昨晚上的发版分享图 没有发群里 什么原因 补发一次」，浮汐答「我这边没有相关记录…你可以发 /反馈」。
"""

import collections
import os
import re
import tempfile
import time
import unittest
from unittest import mock

from fuxi_bridge import groupqr, memo, owner_agent as oa, prmerge, timing
from fuxi_bridge.messages import Message
from fuxi_bridge.sending import SendJob
from tests.test_features import bare_bridge, msg
from tests.test_owner_agent import make_bridge, p

NOTICE = ("【代理出 PR 了】反馈 FB-49「待办每日重复失效，每天需重新填写」→ issue #1370\n"
          "PR #1371：待办每日重复失效，每天需重新填写\nhttps://github.com/TixXin/Fuyu/pull/1371\n"
          "看过没问题回「合并」，我来转正式并合并。")


def dm(text):
    return p(text, chat_type="private", at_me=False)


def make_pr(number=1371, draft=True, state="open", merged=False, mergeable=True, mstate="draft", sha="sha1"):
    return {"number": number, "title": "待办每日重复失效，每天需重新填写", "state": state, "merged": merged,
            "html_url": f"https://github.com/TixXin/Fuyu/pull/{number}", "draft": draft, "mergeable": mergeable,
            "mergeable_state": mstate, "head": {"sha": sha}, "node_id": f"PR_{number}",
            "additions": 45, "deletions": 12, "changed_files": 3, "auto_merge": None}


def run(name="check", status="completed", conclusion="success"):
    return {"name": name, "status": status, "conclusion": conclusion if status == "completed" else None}


class FakeGitHub:
    def __init__(self):
        self.calls = []
        self.prs: dict[int, dict] = {}
        self.runs: dict[str, list] = {}
        self.after_ready: dict[int, dict] = {}
        self.graphql_error = ""
        self.merge_result = (200, {"merged": True, "sha": "m1"})

    def http(self, method, url, body=None):
        path = url.replace("https://api.github.com/repos/TixXin/Fuyu", "")
        self.calls.append((method, path, body))
        if url.endswith("/graphql"):
            if self.graphql_error:
                return 200, {"errors": [{"message": self.graphql_error}]}
            for n, pr in self.prs.items():
                if pr["node_id"] != body["variables"]["id"]:
                    continue
                if "markPullRequestReadyForReview" in body["query"]:
                    pr.update({"draft": False, "mergeable": None, "mergeable_state": "unknown"})
                    pr.update(self.after_ready.get(n, {}))
                if "enablePullRequestAutoMerge" in body["query"]:
                    pr["auto_merge"] = {"merge_method": "squash"}
            return 200, {"data": {}}
        m = re.fullmatch(r"/pulls/(\d+)", path)
        if m and method == "GET":
            n = int(m.group(1))
            return (200, dict(self.prs[n])) if n in self.prs else (404, {"message": "Not Found"})
        m = re.match(r"/commits/(\w+)/check-runs", path)
        if m:
            return 200, {"check_runs": self.runs.get(m.group(1), [])}
        if path.endswith("/merge") and method == "PUT":
            return self.merge_result
        if path.endswith("/update-branch") and method == "PUT":
            return 202, {"message": "Updating pull request branch."}
        return 404, {"message": "unexpected " + path}

    def puts(self):
        return [c for c in self.calls if c[0] == "PUT"]

    def graphql(self, word):
        return [c for c in self.calls if c[1].endswith("/graphql") and word in c[2]["query"]]


def merge_bridge(token="tok"):
    b, ag = make_bridge()
    d = tempfile.mkdtemp()
    b.memo = memo.Memo(mock.Mock(), os.path.join(d, "notices.json"), background=False)
    b.gh_fake = FakeGitHub()
    gh = groupqr.GitHub(lambda: "TixXin/Fuyu", token=token, http=b.gh_fake.http)
    b.prmerge = prmerge.PrMerge(b, os.path.join(d, "prmerge.json"), gh=gh, sleep=lambda s: None)
    b.notify_owner = mock.Mock()
    return b, ag


class MergeReplyTest(unittest.TestCase):
    def test_merge_reply_after_pr_notice_previews_then_merges(self):
        """真实对话：通知后 2.5 小时回「合并」，不调路由模型，出预览，回「好」转正式并合并。"""
        b, ag = merge_bridge()
        fake = b.gh_fake
        fake.prs[1371] = make_pr(draft=True, mstate="draft")
        fake.after_ready[1371] = {"mergeable": True, "mergeable_state": "clean"}
        fake.runs["sha1"] = [run()]
        b.memo.bot_sent("wxid_owner", text=NOTICE, source="control", now=time.time() - 9000)

        out = ag.maybe_handle("wxid_owner", dm("合并"))
        b.kernel.complete.assert_not_called()
        self.assertIn("【合并预览】PR #1371：待办每日重复失效", out)
        self.assertIn("3 个文件 +45/-12；还是草稿，确认后先转正式", out)
        self.assertIn("CI：全部通过（1 项）", out)
        self.assertIn("回复「好 / 确认 / y」执行", out)
        self.assertEqual(fake.puts(), [])

        res = ag.maybe_handle("wxid_owner", dm("好"))
        b.kernel.complete.assert_not_called()
        self.assertIn("已转正式", res)
        self.assertIn("已 squash 合并", res)
        self.assertEqual(len(fake.graphql("markPullRequestReadyForReview")), 1)
        self.assertEqual(fake.puts(), [("PUT", "/pulls/1371/merge", {"merge_method": "squash", "sha": "sha1"})])
        # 合上了就从通知里拿掉，下次「合并」不会又指到它
        self.assertEqual(b.memo.latest_prs("wxid_owner"), [])

    def test_ci_still_running_turns_on_auto_merge_and_reports_later(self):
        b, ag = merge_bridge()
        fake = b.gh_fake
        fake.prs[1371] = make_pr(draft=False, mstate="blocked")
        fake.runs["sha1"] = [run(status="in_progress"), run("lint")]
        b.memo.bot_sent("wxid_owner", text=NOTICE, source="control")

        out = ag.maybe_handle("wxid_owner", dm("合并吧"))
        self.assertIn("CI：1 项还在跑，已通过 1 项", out)
        res = ag.maybe_handle("wxid_owner", dm("y"))
        self.assertIn("已开 GitHub 自动合并", res)
        self.assertEqual(fake.puts(), [])                      # 不绕过 CI 直接合
        self.assertEqual(len(fake.graphql("enablePullRequestAutoMerge")), 1)
        self.assertEqual([w["number"] for w in b.prmerge.watch], [1371])

        # CI 失败：告诉主人一次，同一个提交不重复说
        fake.runs["sha1"] = [run(conclusion="failure"), run("lint")]
        b.prmerge.tick(time.time() + 200)
        self.assertIn("【CI 没过】", b.notify_owner.call_args.args[0])
        b.prmerge.tick(time.time() + 400)
        self.assertEqual(b.notify_owner.call_count, 1)

        # 修好后 GitHub 自动合上了
        fake.prs[1371].update(merged=True, state="closed")
        b.prmerge.tick(time.time() + 600)
        self.assertIn("【已合并】PR #1371", b.notify_owner.call_args.args[0])
        self.assertEqual(b.prmerge.watch, [])

    def test_autopilot_pr_is_left_to_the_autopilot_watcher(self):
        b, ag = merge_bridge()
        fake = b.gh_fake
        fake.prs[1371] = make_pr(draft=False, mstate="blocked")
        fake.prs[1371]["head"]["ref"] = "autopilot/fb-52"
        fake.runs["sha1"] = [run(status="in_progress")]
        b.memo.bot_sent("wxid_owner", text=NOTICE, source="control")

        ag.maybe_handle("wxid_owner", dm("合并吧"))
        res = ag.maybe_handle("wxid_owner", dm("y"))
        self.assertIn("自动驾驶盯着 CI", res)
        self.assertEqual(len(fake.graphql("enablePullRequestAutoMerge")), 1)
        self.assertEqual(b.prmerge.watch, [])

    def test_behind_main_updates_branch_then_auto_merges(self):
        b, ag = merge_bridge()
        fake = b.gh_fake
        fake.prs[1371] = make_pr(draft=False, mstate="behind")
        fake.runs["sha1"] = [run()]
        b.memo.bot_sent("wxid_owner", text=NOTICE, source="control")
        ag.maybe_handle("wxid_owner", dm("合并"))
        res = ag.maybe_handle("wxid_owner", dm("好"))
        self.assertIn("分支落后 main，已更新到最新", res)
        self.assertEqual(fake.puts(), [("PUT", "/pulls/1371/update-branch", {"expected_head_sha": "sha1"})])
        self.assertEqual(len(fake.graphql("enablePullRequestAutoMerge")), 1)

    def test_failed_ci_conflict_closed_and_merged_do_not_ask_to_confirm(self):
        b, ag = merge_bridge()
        fake = b.gh_fake
        b.memo.bot_sent("wxid_owner", text=NOTICE, source="control")

        fake.prs[1371] = make_pr(draft=False, mstate="blocked")
        fake.runs["sha1"] = [run(conclusion="failure"), run("lint", conclusion="cancelled")]
        out = ag.maybe_handle("wxid_owner", dm("合并"))
        self.assertIn("CI：失败：check、lint", out)
        self.assertIn("先不合并", out)
        self.assertNotIn("wxid_owner", ag.pending)

        fake.runs["sha1"] = [run()]
        fake.prs[1371] = make_pr(draft=False, mergeable=False, mstate="dirty")
        self.assertIn("有冲突", ag.maybe_handle("wxid_owner", dm("合并")))
        self.assertNotIn("wxid_owner", ag.pending)

        fake.prs[1371] = make_pr(draft=True, state="closed")
        self.assertIn("已经关了", ag.maybe_handle("wxid_owner", dm("合并")))
        self.assertNotIn("wxid_owner", ag.pending)
        self.assertEqual(fake.puts(), [])

    def test_which_pr(self):
        b, ag = merge_bridge()
        fake = b.gh_fake
        fake.prs[1360] = make_pr(1360, draft=False, mstate="clean", sha="s60")
        # 最近一条通知里有两个 PR：问合哪个
        b.memo.bot_sent("wxid_owner", source="control", text="【浮屿动态】\n- https://github.com/TixXin/Fuyu/pull/1360\n"
                                                             "- https://github.com/TixXin/Fuyu/pull/1361")
        out = ag.maybe_handle("wxid_owner", dm("合并"))
        self.assertIn("有 2 个 PR（#1360、#1361），合哪个", out)
        # 带编号就直接预览那个
        out = ag.maybe_handle("wxid_owner", dm("合并 #1360"))
        self.assertIn("【合并预览】PR #1360", out)
        self.assertIn("合并 PR #1360", ag.pending["wxid_owner"]["desc"])
        b.kernel.complete.assert_not_called()

    def test_no_notice_falls_back_to_router_and_other_repo_is_refused(self):
        b, ag = merge_bridge()
        b.kernel.complete.return_value = '{"mode":"chat"}'
        self.assertIsNone(ag.maybe_handle("wxid_owner", dm("合并")))
        b.kernel.complete.assert_called_once()

        b.memo.bot_sent("wxid_owner", source="control",
                        text="【插件市场新 PR】TixXin/fuyu-plugins #12\nhttps://github.com/TixXin/fuyu-plugins/pull/12")
        out = ag.maybe_handle("wxid_owner", dm("合并"))
        self.assertIn("只能合并 TixXin/Fuyu 的 PR", out)
        self.assertEqual(b.gh_fake.calls, [])

    def test_missing_token(self):
        b, ag = merge_bridge(token="")
        b.memo.bot_sent("wxid_owner", text=NOTICE, source="control")
        self.assertIn("没配置 FUXI_GITHUB_QR_TOKEN", ag.maybe_handle("wxid_owner", dm("合并")))

    def test_merge_regex(self):
        for s in ["合并", "合并。", "合了吧", "可以合并", "直接合并吧", "合并 #1371", "合并PR #1371", "merge", "Merge it",
                  "转正式并合并", "合一下"]:
            self.assertIsNotNone(oa.MERGE_RE.match(s), s)
        for s in ["合并一下这两个文件", "把群合并了", "不要合并", "合并的时候注意冲突"]:
            self.assertIsNone(oa.MERGE_RE.match(s), s)
        self.assertEqual(oa.MERGE_RE.match("合并 #1371").group(1), "1371")


class RouterContextTest(unittest.TestCase):
    def test_router_sees_hours_old_notice_and_pr_refs(self):
        b, ag = merge_bridge()
        now = time.time()
        b.reader.history.return_value = [
            Message(chat="wxid_owner", local_id=1, sort_seq=1, type="text", sender="wxid_bot", is_self=True,
                    create_time=now - 9000, text=NOTICE, source="", shard="m0"),
        ]
        b.memo.bot_sent("wxid_owner", text=NOTICE, source="control", now=now - 9000)
        b.gh_fake.prs[1371] = make_pr(draft=False, mstate="clean")
        b.kernel.complete.return_value = '{"mode":"act","calls":[{"tool":"pr_merge","args":{"repo":"TixXin/Fuyu","number":1371}}]}'
        out = ag.maybe_handle("wxid_owner", dm("看过了 没问题 合进去"))
        self.assertIn("【合并预览】PR #1371", out)
        since = b.reader.history.call_args.args[1]
        self.assertLessEqual(since, now - 86000)              # 以前只看 30 分钟
        ctx = b.kernel.complete.call_args.args[1]
        self.assertIn("浮汐：【代理出 PR 了】", ctx)
        self.assertIn("浮汐最近发的通知里提到的 PR", ctx)
        self.assertIn("TixXin/Fuyu #1371：【代理出 PR 了】", ctx)
        self.assertIn("pr_merge", b.kernel.complete.call_args.args[0])

    def test_unsupported_says_so_instead_of_guessing(self):
        b, ag = merge_bridge()
        b.kernel.complete.return_value = '{"mode":"unsupported","want":"改用户群的群名"}'
        out = ag.maybe_handle("wxid_owner", dm("把用户群的群名改成 浮屿交流群"))
        self.assertTrue(out.startswith("这个我现在做不了：改用户群的群名。"))
        self.assertIn("合并浮屿 PR", out)
        self.assertNotIn("/反馈", out)

    def test_release_image_not_sent_asks_reason_and_resends(self):
        """真实对话：「昨晚上的发版分享图 没有发群里 什么原因 补发一次」→ 查记录 + 补发（确认后执行）。"""
        b, ag = merge_bridge()
        b.announcer = mock.Mock()
        b.announcer.status_text.return_value = "发版公告记录：0.3.15-beta.4 发送失败（02:00-06:00 夜间下线，微信不在线）"
        b.announcer.resendable.return_value = {"key": "0.3.15-beta.4", "to": "浮屿用户交流群"}
        b.announcer.describe.return_value = "0.3.15-beta.4：分享图 + 更新说明，发往「浮屿用户交流群」"
        b.announcer.resend.return_value = {"status": "sent"}
        b.announcer.outcome.return_value = "已补发 0.3.15-beta.4 到「浮屿用户交流群」。"
        b.kernel.complete.return_value = ('{"mode":"act","calls":[{"tool":"announce_status","args":{"query":""}},'
                                          '{"tool":"announce_resend","args":{"query":""}}]}')
        out = ag.maybe_handle("wxid_owner", dm("昨晚上的发版分享图 没有发群里 什么原因 补发一次"))
        self.assertIn("夜间下线", out)
        self.assertIn("即将把发版公告「0.3.15-beta.4」重新发到「浮屿用户交流群」", out)
        self.assertNotIn("/反馈", out)
        b.announcer.resend.assert_not_called()
        self.assertEqual(ag.maybe_handle("wxid_owner", dm("好")), "已补发 0.3.15-beta.4 到「浮屿用户交流群」。")
        b.announcer.resend.assert_called_once_with("0.3.15-beta.4")


class MemoTest(unittest.TestCase):
    def setUp(self):
        self.kernel = mock.Mock()
        self.path = os.path.join(tempfile.mkdtemp(), "notices.json")
        self.m = memo.Memo(self.kernel, self.path, background=False)

    def test_notices_are_noted_and_pr_refs_remembered(self):
        self.m.bot_sent("wxid_owner", text=NOTICE, source="control", now=1000.0)
        args, kw = self.kernel.note.call_args
        self.assertEqual(args, ("wxid_owner", NOTICE))
        self.assertEqual((kw["role"], kw["group"], kw["ts"]), ("assistant", False, 1000.0))
        self.assertEqual(self.m.latest_prs("wxid_owner", now=2000.0), [("TixXin/Fuyu", 1371)])
        # 重启后还在；48 小时后过期
        again = memo.Memo(self.kernel, self.path, background=False)
        self.assertEqual(again.latest_prs("wxid_owner", now=2000.0), [("TixXin/Fuyu", 1371)])
        self.assertEqual(again.latest_prs("wxid_owner", now=1000.0 + 49 * 3600), [])
        again.forget_pr("tixxin/fuyu", 1371)
        self.assertEqual(again.latest_prs("wxid_owner", now=2000.0), [])

    def test_only_bridge_sources_are_noted(self):
        self.m.bot_sent("wxid_a", text="内核回复", source="bot")
        self.m.bot_sent("wxid_a", text="主动搭话", source="care")
        self.m.bot_sent("", text="界面动作", source="gui")
        self.kernel.note.assert_not_called()
        # 群里的公告：记成群会话的发言，但不当成「通知」
        self.m.bot_sent("g@chatroom", text="新版本 https://github.com/TixXin/Fuyu/pull/9", source="control")
        self.assertTrue(self.kernel.note.call_args.kwargs["group"])
        self.assertEqual(self.m.latest_prs("g@chatroom"), [])
        # 只有图片
        self.m.bot_sent("g@chatroom", image=True, source="control")
        self.assertEqual(self.kernel.note.call_args.args[1], "[图片]")
        # 指令回复里的链接不算通知
        self.m.bot_sent("wxid_owner", text="#1371 https://github.com/TixXin/Fuyu/pull/1371", source="owner-agent")
        self.assertEqual(self.m.latest_prs("wxid_owner"), [])

    def test_user_side_and_kernel_down(self):
        self.m.user_said("wxid_owner", "/fix 49 y", uid="wxid_owner", name="煜哥")
        kw = self.kernel.note.call_args.kwargs
        self.assertEqual((kw["role"], kw["uid"], kw["name"]), ("user", "wxid_owner", "煜哥"))
        self.kernel.note.side_effect = RuntimeError("内核不在")
        self.m.bot_sent("wxid_owner", text="通知", source="control")   # 不抛


class WiringTest(unittest.TestCase):
    def dispatch_bridge(self):
        b = bare_bridge()
        b.chat_locks = collections.defaultdict(__import__("threading").Lock)
        b.paused = False
        b.masters = ["wxid_owner"]
        b.reader.revoked = mock.Mock(return_value=set())
        b.kernel = mock.Mock()
        b.kernel.send_permission.return_value = (True, "")
        b.rate_ok = lambda chat: True
        b.first_delay = lambda text, spent: 0
        b.sent_times = collections.deque()
        b.send = mock.Mock(return_value=mock.Mock(ok=True, t_sent=None))
        b.memo = mock.Mock()
        return b

    def test_owner_agent_reply_is_noted_on_both_sides(self):
        b = self.dispatch_bridge()
        b.owner_agent = mock.Mock()
        b.owner_agent.maybe_handle.return_value = "【合并预览】PR #1371"
        b._dispatch_traced("wxid_owner", [msg(chat="wxid_owner", sender="wxid_owner", text="合并")], timing.Trace(0, 0))
        b.kernel.webhook.assert_not_called()
        self.assertEqual(b.memo.user_said.call_args.args, ("wxid_owner", "合并"))
        self.assertEqual(b.memo.user_said.call_args.kwargs["uid"], "wxid_owner")
        self.assertEqual(b.send.call_args.args[0].source, "owner-agent")

    def test_kernel_reply_keeps_bot_source(self):
        b = self.dispatch_bridge()
        b.owner_agent = mock.Mock()
        b.owner_agent.maybe_handle.return_value = None
        b.kernel.webhook.return_value = {"action": "reply", "bubbles": ["好的"]}
        b._dispatch_traced("wxid_owner", [msg(chat="wxid_owner", sender="wxid_owner", text="在吗")], timing.Trace(0, 0))
        b.memo.user_said.assert_not_called()
        self.assertEqual(b.send.call_args.args[0].source, "bot")

    def test_commands_are_noted(self):
        b = self.dispatch_bridge()
        b.control = mock.Mock()
        b.control.handle.return_value = "FB-49 → issue #1370，已派给 Mac 后台修复"
        b.send = mock.Mock(return_value=mock.Mock(error=""))
        b._run_command("/fix 49 y", "wxid_owner", msg(chat="wxid_owner", sender="wxid_owner", text="/fix 49 y"))
        self.assertEqual(b.memo.user_said.call_args.args, ("wxid_owner", "/fix 49 y"))
        self.assertEqual(b.send.call_args.args[0].source, "control")
        b._run_command("/状态", "filehelper")                      # 老调用方式照样能用
        self.assertEqual(b.memo.user_said.call_count, 1)

    def test_successful_sends_are_noted(self):
        b = bare_bridge()
        b.memo = memo.Memo(mock.Mock(), os.path.join(tempfile.mkdtemp(), "n.json"), background=False)
        b._memo_sent(SendJob(chat="wxid_owner", text=NOTICE, source="control"))
        b.memo.kernel.note.assert_called_once()
        self.assertEqual(b.memo.latest_prs("wxid_owner"), [("TixXin/Fuyu", 1371)])
        b._memo_sent(SendJob(chat="wxid_owner", text="内核回复", source="bot"))
        b.memo.kernel.note.assert_called_once()


if __name__ == "__main__":
    unittest.main()
