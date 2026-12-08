"""「交给 Orca」路由：主人在微信说「交给 orca」的反馈，不走 agy 写代码，交给本机 Orca 里的 agent。

1. handoff：开 issue → `orca worktree create --agent <默认 agent> --prompt <任务说明>` → 回写 orca_started；
   Orca 不可用（没开、CLI 报错、找不到浮屿仓库或 agent）时回写 orca_fallback，bridge 退回 agy 路线并私聊主人。
2. ready / adopt：按分支 `<前缀>/fb-N-*` 轮询 PR；PR 出来且头提交稳定 SETTLE_SEC 后，照自动驾驶自己的 PR 走一遍：
   Claude 交叉审查 → 合并条件 → 决策 agent 判合并 → 开自动合并或等主人，回写 pr 事件。之后的合并保持、
   修 CI、解冲突、发 beta、回群 @ 反馈人都由原来的流程接着做。

d 是守护进程模块本身（fuxi-autopilot.py），测试时打桩它的 run / api / post_event。
"""

from __future__ import annotations

import json
import os
import re
import time

ORCA = os.environ.get("AUTOPILOT_ORCA", "orca")
ORCA_REPO = os.environ.get("AUTOPILOT_ORCA_REPO", os.path.join(os.path.expanduser("~"), "Desktop", "projects", "Fuyu"))
SETTLE_SEC = 10 * 60          # PR 头提交这么久没变才接手审查（agent 可能还在推）
PR_TIMEOUT = 24 * 3600        # 交出去这么久还没 PR：报卡住，让主人看 Orca
PROMPT_OK = ("journaled", "handed-to-terminal")


class OrcaUnavailable(RuntimeError):
    """Orca 用不了：退回 agy 路线。"""


def orca_json(d, args: list[str], timeout: float = 120) -> dict:
    try:
        rc, out = d.run([ORCA, *args, "--json"], timeout=timeout)
    except OSError as e:
        raise OrcaUnavailable(f"找不到 orca 命令（{e}）") from e
    start = (out or "").find("{")
    try:
        data = json.loads(out[start:]) if start >= 0 else {}
    except ValueError:
        data = {}
    if rc != 0 or not data or data.get("ok") is False:
        err = data.get("error") if isinstance(data, dict) else None
        msg = (err.get("message") if isinstance(err, dict) else err) or (out or "").strip()[-200:] or f"rc={rc}"
        raise OrcaUnavailable(f"orca {' '.join(args[:2])} 失败：{str(msg)[:200]}")
    res = data.get("result")
    return res if isinstance(res, dict) else {}


def find_repo(d) -> dict:
    repos = [r for r in orca_json(d, ["repo", "list"]).get("repos") or [] if r.get("kind") == "git"]
    want = os.path.realpath(ORCA_REPO)
    hit = next((r for r in repos if os.path.realpath(r.get("path") or "") == want), None)
    hit = hit or next((r for r in repos if os.path.basename((r.get("path") or "").rstrip("/")) == "Fuyu"), None)
    if not hit:
        raise OrcaUnavailable("Orca 里没有添加浮屿仓库")
    return hit


def default_agent(d) -> str:
    agents = orca_json(d, ["agent", "installed"]).get("agents") or []
    pick = next((a for a in agents if a.get("default")), None) or (agents[0] if agents else None)
    if not pick or not pick.get("id"):
        raise OrcaUnavailable("Orca 里没有装 agent")
    return str(pick["id"])


def slug_of(it: dict) -> str:
    """工作区名 fb-N-<英文短语>，分支是 Orca 配的前缀加它（12-07 FB-80 是 TixXin/fb-80-getwindowsubclass）。"""
    t = (it.get("autopilot") or {}).get("triage") or {}
    words = re.findall(r"[a-z0-9]+", str(t.get("title_en") or it.get("title") or "").lower())
    words = [w for w in words if w not in ("fix", "feat", "the", "a", "an", "to", "of", "on", "in", "when", "and")]
    tail = "-".join(words[:4])[:30].strip("-") or "fix"
    return f"{d_slug(it)}-{tail}"


def d_slug(it: dict) -> str:
    return f"gh-{it['id']}" if it.get("source") == "github" else f"fb-{it['id']}"


def branch_re(it: dict) -> re.Pattern:
    return re.compile(rf"(?:^|/){re.escape(d_slug(it))}-")


def _strip_ref(branch: str) -> str:
    return re.sub(r"^refs/heads/", "", branch or "")


def find_existing(d, it: dict) -> dict | None:
    """这次批准后已经交出去了、回写没成（bridge 断了）：别再开一个工作区。之前几轮留下的旧工作区不算（agent 早做完了）。"""
    pat = branch_re(it)
    since = float((it.get("autopilot") or {}).get("approved_at") or 0) - 60
    for w in orca_json(d, ["worktree", "list"]).get("worktrees") or []:
        if w.get("isArchived") or float(w.get("createdAt") or 0) / 1000 < since:
            continue
        if pat.search(_strip_ref(w.get("branch") or "")) or pat.search(w.get("displayName") or ""):
            return w
    return None


def _find_key(obj, keys: tuple[str, ...]) -> str:
    if isinstance(obj, dict):
        for k in keys:
            if obj.get(k) and isinstance(obj[k], str):
                return obj[k]
        for v in obj.values():
            hit = _find_key(v, keys)
            if hit:
                return hit
    elif isinstance(obj, list):
        for v in obj:
            hit = _find_key(v, keys)
            if hit:
                return hit
    return ""


def brief(d, it: dict, issue: int, q: dict) -> str:
    ap = it.get("autopilot") or {}
    note = str(ap.get("note") or "").strip() or "无（按 issue 描述修）"
    return d.render("orca.md", repo=d.REPO, code=d.item_code(it), title=str(it.get("title") or "")[:120],
                    issue=issue, issue_url=f"https://github.com/{d.REPO}/issues/{issue}", note=note[:600],
                    deny="、".join(q.get("deny_paths") or []) or "无")


def handoff(d, it: dict, q: dict) -> None:
    n, src, code = it["id"], d.item_source(it), d.item_code(it)
    logf = os.path.join(d.LOGS, f"{d_slug(it)}-orca-{time.strftime('%m%d%H%M')}.log")
    try:
        repo = find_repo(d)
        existing = find_existing(d, it)
        agent = "" if existing else default_agent(d)
        lost = d.ownership_lost(n, src)
        if lost:
            d.log(f"{code} 交给 Orca 前复核发现归属已变更（{lost}），跳过派发")
            return
        if src == "github":
            issue = int(n)
        else:
            issue = int(it.get("issue") or (d.api("POST", f"/feedback/{n}/issue", {}) or {}).get("issue") or 0)
            if not issue:
                raise RuntimeError("开 issue 失败")
            d.post_event(n, "issue", source=src, issue=issue)
        handle = ""
        if existing:
            d.log(f"{code} 在 Orca 里已经有工作区 {existing.get('displayName')}，接着等它出 PR")
            wt, launch = existing, {}
            agent = str(existing.get("createdWithAgent") or "")
        else:
            name = slug_of(it)
            d.log(f"{code} 交给 Orca：issue #{issue}，工作区 {name}，agent {agent}")
            res = orca_json(d, ["worktree", "create", "--repo", f"id:{repo['id']}", "--name", name, "--no-parent",
                                "--agent", agent, "--reference", f"https://github.com/{d.REPO}/issues/{issue}",
                                "--comment", f"{code} / #{issue}：{str(it.get('title') or '')[:80]}",
                                "--prompt", brief(d, it, issue, q)], timeout=300)
            with open(logf, "a", encoding="utf-8") as f:
                f.write(json.dumps(res, ensure_ascii=False, indent=1)[:20000] + "\n")
            wt = res.get("worktree") or res
            launch = res.get("launch") or {}
            outcome = ((launch.get("prompt") or {}).get("outcome") or "") if isinstance(launch, dict) else ""
            if outcome and outcome not in PROMPT_OK:
                raise OrcaUnavailable(f"Orca 开了工作区 {name}，但任务说明没送到 agent（{outcome}）")
            handle = _find_key(launch, ("handle",)) or str(res.get("agentTerminalHandle") or "")
            if not launch and not handle:
                raise OrcaUnavailable(f"Orca 开了工作区 {name}，但没起 agent")
        d.post_event(n, "orca_started", source=src, issue=issue,
                     worktree=str(wt.get("id") or ""), path=str(wt.get("path") or ""),
                     name=str(wt.get("displayName") or (name if not existing else "")), branch=_strip_ref(wt.get("branch") or ""),
                     agent=agent, handle=handle,
                     session=_find_key(launch, ("orcaSessionId", "sessionId")))
    except d.ClaimConflict as e:
        d.log(f"{code} 交给 Orca 遇到认领冲突，自动让路：{e}")
    except OrcaUnavailable as e:
        d.log(f"{code} 交不给 Orca，退回 agy 路线：{e}")
        d.post_event(n, "orca_fallback", source=src, reason=str(e))
    except Exception as e:
        retries = int((it.get("autopilot") or {}).get("auto_retries") or 0)
        d.log(f"{code} 交给 Orca 出错：{e}")
        if retries < d.MAX_AUTO_RETRIES:
            d.post_event(n, "retry_hold", source=src, reason=f"交给 Orca 出错：{str(e)[:200]}")
        else:
            d.post_event(n, "stuck", source=src, reason=f"交给 Orca 出错：{str(e)[:300]}")


def list_prs(d) -> list[dict]:
    rc, out = d.run(["gh", "pr", "list", "-R", d.REPO, "--state", "all", "--limit", "100", "--json",
                     "number,url,headRefName,headRefOid,state,isDraft,createdAt"], timeout=60)
    if rc != 0:
        return []
    try:
        prs = json.loads(out)
    except ValueError:
        return []
    return prs if isinstance(prs, list) else []


def match_pr(d, it: dict, prs: list[dict]) -> dict | None:
    """这条交出去以后的 PR：分支对得上（Orca 报的分支，或 <前缀>/fb-N-*）。上一轮被关掉的旧 PR 不算。"""
    ap = it.get("autopilot") or {}
    branch = ap.get("branch") or ""
    since = float(ap.get("started_at") or 0) - 600
    pat = branch_re(it)
    hits = [p for p in prs if ((branch and p.get("headRefName") == branch) or pat.search(p.get("headRefName") or ""))
            and not (p.get("state") == "CLOSED" and d._iso_ts(p.get("createdAt") or "") < since)]
    if not hits:
        return None
    hits.sort(key=lambda p: (p.get("state") == "OPEN", p.get("state") == "MERGED", int(p.get("number") or 0)), reverse=True)
    return hits[0]


def ready(d, q: dict, st: dict, now: float | None = None) -> list[tuple[dict, dict]]:
    """交出去的条目里 PR 已出、头提交稳定了的：[(条目, PR)]，交给 adopt。没 PR 超时的报卡住。"""
    now = now or time.time()
    rows = (q.get("orca") or {}).get("watch") or []
    if not rows:
        return []
    prs = list_prs(d)
    seen = st.setdefault("orca_seen", {})
    out, dirty = [], False
    for it in rows:
        n, src, code = it["id"], d.item_source(it), d.item_code(it)
        ap = it.get("autopilot") or {}
        key = f"{src}:{n}"
        pr = match_pr(d, it, prs)
        if not pr:
            if now - float(ap.get("started_at") or now) > PR_TIMEOUT:
                name = (ap.get("orca") or {}).get("name") or "?"
                d.post_event(n, "stuck", source=src,
                             reason=f"交给 Orca {PR_TIMEOUT // 3600} 小时还没出 PR（Orca 工作区 {name}），去 Orca 看看 agent 卡在哪")
                seen.pop(key, None)
                dirty = True
            continue
        if pr.get("state") == "CLOSED":
            d.post_event(n, "stuck", source=src, reason=f"Orca 开的 PR #{pr['number']} 被关了，没合")
            seen.pop(key, None)
            dirty = True
            continue
        if pr.get("state") == "MERGED":
            out.append((it, pr))
            continue
        sha = pr.get("headRefOid") or ""
        rec = seen.get(key) or {}
        if rec.get("sha") != sha:
            seen[key] = {"sha": sha, "at": now, "pr": pr.get("number")}
            dirty = True
            d.log(f"{code} 的 Orca PR #{pr.get('number')} 出来了（{sha[:8]}），头提交稳定 {SETTLE_SEC // 60} 分钟后接手审查")
            continue
        if now - float(rec.get("at") or now) >= SETTLE_SEC:
            out.append((it, pr))
    if dirty:
        d.save_state(st)
    return out


def adopt(d, it: dict, pr: dict, q: dict, st: dict | None = None) -> None:
    """Orca 的 PR 走自动驾驶自己出 PR 时那一套：审查 → 合并条件 → 决策 agent → 自动合并或等主人 → 回写 pr。"""
    n, src, code = it["id"], d.item_source(it), d.item_code(it)
    num, url, branch = int(pr["number"]), pr.get("url") or "", pr.get("headRefName") or ""
    head = pr.get("headRefOid") or ""
    ap = it.get("autopilot") or {}
    t = ap.get("triage") or {}
    issue = n if src == "github" else int(ap.get("issue") or it.get("issue") or 0)
    logf = os.path.join(d.LOGS, f"{d_slug(it)}-orca-pr-{time.strftime('%m%d%H%M')}.log")
    review_note = "Orca agent 写的，自测见 PR 正文；自动驾驶没在本机跑门禁，合并前 CI 全过才合"
    lost = d.ownership_lost(n, src)
    if lost:
        d.log(f"{code} 接手 Orca PR #{num} 前发现归属已变更（{lost}），跳过接管")
        if st is not None:
            st.get("orca_seen", {}).pop(f"{src}:{n}", None)
            d.save_state(st)
        return
    if pr.get("state") == "MERGED":
        d.post_event(n, "pr", source=src, pr=num, url=url, reviewed_sha=head, branch=branch,
                     review="Orca 的 PR 在自动驾驶审查前已经合并", tests=review_note, auto_merge=False,
                     why_manual="已合并", decided_merge="hold")
        if st is not None:
            st.get("orca_seen", {}).pop(f"{src}:{n}", None)
        return
    with d.PUSH_LOCK:
        if not os.path.isdir(os.path.join(d.PUSH_CLONE, ".git")):
            rc, out = d.run(["gh", "repo", "clone", d.REPO, d.PUSH_CLONE, "--", "--filter=blob:none"], timeout=1800, logf=logf)
            if rc != 0:
                d.log(f"{code} 克隆推送用仓库失败：{out[-200:]}")
                return
        d.git("fetch", "-q", "origin", "main", logf=logf, timeout=600)
        rc, out = d.git("fetch", "-q", "--force", "origin", f"+refs/heads/{branch}:refs/heads/{branch}", logf=logf,
                        timeout=600)
        if rc != 0:
            d.log(f"{code} 拉 Orca 的分支 {branch} 失败：{out[-200:]}")
            return
    if head and d.branch_head_sha(branch) != head:
        d.log(f"{code} 的 Orca PR #{num} 又有新提交，下一轮再审")
        return
    files, lines, diff = d.diff_facts(branch)
    bad = d.hits_deny(files, q.get("deny_paths") or [])
    d.log(f"{code} 审 Orca 的 PR #{num}：{len(files)} 个文件 {lines} 行")
    try:
        rv = d.review(it, t, review_note, diff, logf)
    except d.Stuck as e:
        rv = {"verdict": "request_changes", "summary": str(e), "problems": []}
    zh, en, note_err = d.extract_release_notes(branch, t)
    prod_files, prod_lines = d.prod_diff_stats(branch)
    hard, soft = d.merge_blockers(q, it, files, lines, diff, rv, prod_files=prod_files, prod_lines=prod_lines)
    if bad:
        hard.append("改到了禁区：" + "、".join(bad[:5]))
    if note_err:
        hard.append("没法自动合并：" + note_err)
    hold = bool(bad or note_err or rv.get("suspicious") or rv.get("verdict") != "approve")
    if not note_err:
        subj, body = d.build_squash_commit(it, t, issue, num, branch, zh, en)
        d.save_squash_meta(num, subj, body)
    dm = None
    if not hard and soft:
        dm = d.decide("merge", {"feedback": {"source": src, "code": code,
                                             "title": d.sanitize_untrusted_text(it.get("title") or "", 300),
                                             "detail": d.sanitize_untrusted_text(it.get("detail") or "", 2000)},
                                "triage": t, "implemented_by": "Orca agent（不是自动驾驶的 agy）",
                                "review": rv, "tests": review_note, "files": files, "lines": lines,
                                "prod_files": len(prod_files), "prod_lines": prod_lines,
                                "why_not_automatic": soft, "commits_and_diff": diff[:60000]}, logf)
    why = [] if (dm and dm.get("verdict") == "merge" and not hard) else hard + soft
    if not why:
        lost = d.ownership_lost(n, src)
        if lost:
            d.log(f"{code} 审查完 Orca PR #{num} 后发现归属已变更（{lost}），不开自动合并也不回写 PR")
            if st is not None:
                st.get("orca_seen", {}).pop(f"{src}:{n}", None)
                d.save_state(st)
            return
        held = d.auto_merge_blocked(n, src, rearm=False)
        if held:
            why = [held]
    if not why:
        err, head = d.enable_auto_merge(num, logf, head_sha=head, branch=branch, item_info={"id": n, "source": src})
        if err:
            why = [err]
    if why:
        d.log(f"{code} 的 Orca PR #{num} 不自动合并：" + "；".join(why))
    d.post_event(n, "pr", source=src, pr=num, url=url, reviewed_sha=head, branch=branch,
                 review=f"{rv.get('verdict')}，{rv.get('summary')}", tests=review_note, auto_merge=not why,
                 why_manual="；".join(why),
                 decided_merge="hold" if hold else (dm or {}).get("verdict", ""),
                 decided_reason=(dm or {}).get("reason", "") or ("审查没通过或缺 Release note，等你看" if hold else ""))
    if st is not None:
        st.get("orca_seen", {}).pop(f"{src}:{n}", None)
        d.save_state(st)
    d.log(f"{code} → Orca 的 PR #{num} 接上了自动驾驶")
