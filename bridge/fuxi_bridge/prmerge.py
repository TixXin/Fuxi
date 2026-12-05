"""主人回「合并」时替他合并浮屿的 PR（代理修复出的 PR、外部 PR）。

通知里本来写着「看过没问题就在 GitHub 上转正式并合并」，主人在微信里回「合并」却没人接。这里接住：
- preview：读 PR 和检查结果，列出改动量、CI 状态、有没有冲突；关了、合过了、CI 失败、有冲突的直接说明，不进确认；
- merge（主人确认后）：草稿先转正式；GitHub 显示能合（clean / unstable 且没有失败项）就 squash 合并；
  CI 还在跑或分支落后 main（先更新分支）就开 GitHub 自动合并，检查全过了由 GitHub 合；
- tick：盯着开了自动合并的 PR，合上了、CI 没过、被关了、等太久都私聊主人一次。

不绕过 main 规则集：token（FUXI_GITHUB_QR_TOKEN，仓库管理员细粒度 token，Contents + Pull requests 读写，
换群码也用它）的管理员身份能跳过「必须过 CI」，所以只在 GitHub 自己说能合、且没有失败检查时才直接合并。
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import TYPE_CHECKING

from . import groupqr

if TYPE_CHECKING:
    from .app import Bridge

log = logging.getLogger("fuxi.prmerge")

READY = "mutation($id:ID!){markPullRequestReadyForReview(input:{pullRequestId:$id}){pullRequest{isDraft}}}"
AUTO_MERGE = ("mutation($id:ID!){enablePullRequestAutoMerge(input:{pullRequestId:$id,mergeMethod:SQUASH})"
              "{pullRequest{autoMergeRequest{enabledAt}}}}")
FAILED = {"failure", "timed_out", "cancelled", "action_required", "startup_failure", "stale"}
MERGEABLE_NOW = {"clean", "has_hooks", "unstable"}
WATCH_EVERY = 120
WATCH_GIVE_UP = 12 * 3600


class PrMerge:
    def __init__(self, bridge: "Bridge", path: str, gh: groupqr.GitHub | None = None, sleep=time.sleep):
        self.b = bridge
        self.path = path
        self._gh = gh
        self.sleep = sleep
        self.watch: list[dict] = self._load()
        self._ticked = 0.0

    @property
    def gh(self) -> groupqr.GitHub:
        if self._gh is None:
            qr = getattr(self.b, "groupqr", None)
            self._gh = qr.gh if qr is not None else groupqr.GitHub(
                lambda: self.b.cfg.get("knowledge_repo") or "TixXin/Fuyu")
        return self._gh

    @property
    def repo(self) -> str:
        return self.gh.repo_of()

    # ---------- GitHub ----------
    def _api(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        try:
            return self.gh.http(method, f"https://api.github.com/repos/{self.repo}{path}", body)
        except Exception as e:
            return 0, {"message": f"连不上 GitHub：{e}"}

    def _graphql(self, query: str, variables: dict) -> tuple[bool, str]:
        try:
            st, data = self.gh.http("POST", "https://api.github.com/graphql", {"query": query, "variables": variables})
        except Exception as e:
            return False, f"连不上 GitHub：{e}"
        if st != 200:
            return False, f"GitHub 返回 {st}：{data.get('message', '')}"
        errs = data.get("errors")
        if errs:
            return False, "；".join(str(e.get("message") or e) for e in errs)[:200]
        return True, ""

    def _checks(self, sha: str) -> dict:
        """head 提交上的检查：{text, failed: [名字], pending: 数量, known}。读不到就以 GitHub 的合并状态为准。"""
        st, data = self._api("GET", f"/commits/{sha}/check-runs?per_page=100")
        if st != 200:
            return {"text": "读不到检查结果（以 GitHub 的合并状态为准）", "failed": [], "pending": 0, "known": False}
        runs = data.get("check_runs") or []
        failed = sorted({r.get("name") or "?" for r in runs
                         if r.get("status") == "completed" and r.get("conclusion") in FAILED})
        pending = sum(1 for r in runs if r.get("status") != "completed")
        passed = sum(1 for r in runs if r.get("status") == "completed" and r.get("conclusion") not in FAILED)
        if not runs:
            text = "还没有检查记录"
        elif failed:
            text = "失败：" + "、".join(failed[:5])
        elif pending:
            text = f"{pending} 项还在跑，已通过 {passed} 项"
        else:
            text = f"全部通过（{passed} 项）"
        return {"text": text, "failed": failed, "pending": pending, "known": True}

    def _get(self, number: int) -> tuple[dict | None, str]:
        st, pr = self._api("GET", f"/pulls/{number}")
        if st == 200:
            return pr, ""
        if st == 404:
            return None, f"{self.repo} 没有 PR #{number}。"
        return None, f"读不到 PR #{number}（{pr.get('message') or f'GitHub 返回 {st}'}）。"

    def _settle(self, number: int, pr: dict) -> dict:
        """转正式后 GitHub 要几秒重新算能不能合（mergeable_state 先是 unknown）。"""
        for _ in range(5):
            if pr.get("mergeable") is not None and pr.get("mergeable_state") not in ("unknown", "draft", None):
                return pr
            self.sleep(2)
            fresh, _err = self._get(number)
            if fresh:
                pr = fresh
        return pr

    def _closed_text(self, pr: dict, head: str) -> str | None:
        if pr.get("merged"):
            self._forget(pr["number"])
            return f"{head}\n已经合并过了。"
        if pr.get("state") == "closed":
            self._forget(pr["number"])
            return f"{head}\n这个 PR 已经关了（没合并），合不了；要合的话先在 GitHub 上重新打开。"
        return None

    def _repo_error(self, repo: str) -> str:
        if not self.gh.ready:
            return "合并不了：没配置 FUXI_GITHUB_QR_TOKEN（浮屿仓库管理员的细粒度 token，Contents + Pull requests 读写）。"
        if repo and repo.lower() != self.repo.lower():
            return f"只能合并 {self.repo} 的 PR；{repo} 没有授权 token，请在 GitHub 上合并。"
        return ""

    # ---------- 预览 / 合并 ----------
    def preview(self, number: int, repo: str = "") -> tuple[str, bool]:
        """(预览文字, 能否进入确认)。"""
        err = self._repo_error(repo)
        if err:
            return err, False
        pr, err = self._get(number)
        if not pr:
            return err, False
        head = f"PR #{number}：{pr.get('title') or ''}\n{pr.get('html_url') or ''}"
        closed = self._closed_text(pr, head)
        if closed:
            return closed, False
        checks = self._checks((pr.get("head") or {}).get("sha") or "")
        size = f"改动：{pr.get('changed_files', '?')} 个文件 +{pr.get('additions', 0)}/-{pr.get('deletions', 0)}"
        lines = [f"【合并预览】{head}", size + ("；还是草稿，确认后先转正式" if pr.get("draft") else ""),
                 "CI：" + checks["text"]]
        if checks["failed"]:
            lines.append("CI 有失败项，先不合并：修好或重跑通过后再说「合并」。")
            return "\n".join(lines), False
        if pr.get("mergeable") is False or pr.get("mergeable_state") == "dirty":
            lines.append("和 main 有冲突，合不了：先解决冲突。")
            return "\n".join(lines), False
        lines.append("确认后：能合就直接 squash 合并；CI 还没跑完就开 GitHub 自动合并，检查全过了再合。")
        return "\n".join(lines), True

    def merge(self, number: int, repo: str = "", now: float | None = None) -> str:
        err = self._repo_error(repo)
        if err:
            return err
        pr, err = self._get(number)
        if not pr:
            return err
        head = f"PR #{number}「{pr.get('title') or ''}」"
        closed = self._closed_text(pr, head)
        if closed:
            return closed
        done: list[str] = []
        if pr.get("draft"):
            ok, msg = self._graphql(READY, {"id": pr.get("node_id")})
            if not ok:
                return f"{head} 转正式失败：{msg}"
            done.append("已转正式")
        pr = self._settle(number, pr)
        sha = (pr.get("head") or {}).get("sha") or ""
        checks = self._checks(sha)
        state = pr.get("mergeable_state") or ""
        prefix = f"{head}：" + ("，".join(done) + "；" if done else "")
        if checks["failed"]:
            return prefix + f"CI 没过（失败：{'、'.join(checks['failed'][:5])}），没合并。"
        if pr.get("mergeable") is False or state == "dirty":
            return prefix + "和 main 有冲突，没合并：先解决冲突。"
        if state in MERGEABLE_NOW and not checks["pending"]:
            st, data = self._api("PUT", f"/pulls/{number}/merge", {"merge_method": "squash", "sha": sha})
            if st == 200 and data.get("merged"):
                self._forget(number)
                log.warning("已合并 PR #%s", number)
                return prefix + "已 squash 合并 ✅"
            return prefix + f"合并失败（{data.get('message') or f'GitHub 返回 {st}'}）。"
        if state == "behind":
            st, data = self._api("PUT", f"/pulls/{number}/update-branch", {"expected_head_sha": sha})
            if st not in (200, 202):
                return prefix + f"分支落后 main，更新分支失败（{data.get('message') or st}），没合并。"
            done.append("分支落后 main，已更新到最新（CI 会重跑）")
        ok, msg = self._graphql(AUTO_MERGE, {"id": pr.get("node_id")})
        if not ok:
            why = checks["text"] if checks["known"] else f"GitHub 状态 {state or '未知'}"
            return (f"{head}：" + ("，".join(done) + "；" if done else "")
                    + f"现在还不能合（{why}），开自动合并也失败了：{msg}。等 CI 跑完再说「合并」。")
        if str((pr.get("head") or {}).get("ref") or "").startswith("autopilot/"):
            done.append("CI 还没跑完，已开 GitHub 自动合并：检查全过了自动 squash 合并；自动驾驶盯着 CI，没过会自己处理，结果它来告诉你")
        else:
            self._add_watch(number, sha, now)
            done.append("CI 还没跑完，已开 GitHub 自动合并：检查全过了自动 squash 合并，合上了或没过我都会告诉你")
        return f"{head}：" + "；".join(done) + "。"

    # ---------- 盯自动合并 ----------
    def _add_watch(self, number: int, sha: str, now: float | None) -> None:
        self.watch = [w for w in self.watch if w["number"] != number]
        self.watch.append({"number": number, "repo": self.repo, "at": now or time.time(), "sha": sha})
        self._save()

    def tick(self, now: float | None = None) -> None:
        now = now or time.time()
        if not self.watch or now - self._ticked < WATCH_EVERY:
            return
        self._ticked = now
        keep: list[dict] = []
        for w in self.watch:
            if w.get("repo", self.repo).lower() != self.repo.lower():
                continue
            msg, stay = self._check_watch(w, now)
            if msg:
                self._tell(msg)
            if stay:
                keep.append(w)
        self.watch = keep
        self._save()

    def _check_watch(self, w: dict, now: float) -> tuple[str, bool]:
        number = w["number"]
        pr, _err = self._get(number)
        if not pr:
            return "", now - w["at"] < WATCH_GIVE_UP
        head = f"PR #{number}「{pr.get('title') or ''}」"
        if pr.get("merged"):
            self._forget(number)
            return f"【已合并】{head} 检查全过，已自动 squash 合并 ✅", False
        if pr.get("state") == "closed":
            self._forget(number)
            return f"【没合并】{head} 被关了，自动合并取消。", False
        sha = (pr.get("head") or {}).get("sha") or ""
        checks = self._checks(sha)
        if checks["failed"] and w.get("failed_sha") != sha:
            w["failed_sha"] = sha
            return (f"【CI 没过】{head}（失败：{'、'.join(checks['failed'][:5])}），自动合并在等："
                    f"修好推上去会接着合，不想合了就在 GitHub 上关掉自动合并。\n{pr.get('html_url') or ''}"), True
        if not pr.get("auto_merge"):
            return f"【没合并】{head} 的自动合并被取消了。", False
        if now - w["at"] > WATCH_GIVE_UP:
            return (f"【还没合上】{head} 开了自动合并 12 小时还没合（GitHub 状态：{pr.get('mergeable_state') or '未知'}），"
                    f"去网页上看看：{pr.get('html_url') or ''}"), False
        return "", True

    def _tell(self, text: str) -> None:
        notify = getattr(self.b, "notify_owner", None) or getattr(self.b, "tell_owner", None)
        if notify:
            notify(text)

    def _forget(self, number: int) -> None:
        memo = getattr(self.b, "memo", None)
        if memo is not None:
            memo.forget_pr(self.repo, number)

    # ---------- 持久化 ----------
    def _load(self) -> list[dict]:
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def _save(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.watch, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("保存自动合并观察列表失败：%s", e)
