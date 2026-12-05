"""自动 beta 车次（自动驾驶 D 阶段），由 fuxi-autopilot.py 在 beta 模式、到点时调用。设计见 docs/feedback-autopilot.md。

只发 beta，不发正式版。全程是确定性步骤，调用浮屿仓库自己的发版脚本，不让模型参与发布：

  1. 定要不要发：上个 tag 以来 main 上的提交必须全是自动驾驶合并的修复（或只改文档 / 发版提交）；
     有主人自己的待发改动就不发（私聊说明），免得把没验过的东西自动发出去。
  2. 发布说明只取这些提交的 Release note 行；含链接、图片、HTML 的一律不发（说明会进所有 beta 用户的更新提示）。
  3. 有别的发版 PR 开着、或本机已有 pnpm release 在跑，就不发。
  4. 在 ~/.fuxi-autopilot/release（推送用克隆的 detached worktree；launchd 读不了 ~/Desktop）里：
     release:version → 去掉草稿标记 → release:share → 回归快照 → 提交 → release:open → 等合并 → pnpm release。
     发版 PR 开着时，暂停其他 PR 的自动合并（免得别的 PR 先合进来混进这一版），发完恢复。
"""

from __future__ import annotations

import json
import os
import re
import time

NOTE_RE = re.compile(r"^Release note( \(en\))?:\s*(.+)$", re.M)
UNSAFE_NOTE = re.compile(r"https?://|www\.|\]\(|!\[|<\s*[a-zA-Z/!]|javascript:", re.I)
RELEASE_FILES = re.compile(r"^(package\.json|src-tauri/(Cargo\.toml|Cargo\.lock|tauri\.conf\.json)|docs/releases/.+|"
                           r".*(searchIndex|whatsNewIndex)\.json|tests/regression/snapshots/.+)$")
MERGE_WAIT_SEC = 90 * 60
RELEASE_TIMEOUT = 120 * 60
ASSET_VERIFY_WAIT_SEC = 180
ASSET_VERIFY_POLL_SEC = 15
REQUIRED_ASSET_GROUPS = (
    ("macOS 安装包", lambda names: any(n.endswith((".dmg", ".app.tar.gz")) for n in names)),
    ("Windows 安装包", lambda names: any(n.endswith(("-setup.exe", "-portable.zip")) for n in names)),
    ("latest.json", lambda names: "latest.json" in names),
)


class Skip(Exception):
    """今天不发；tell=True 时私聊主人原因。"""

    def __init__(self, text: str, tell: bool = True):
        super().__init__(text)
        self.tell = tell


def last_tag(m) -> str:
    _, out = m.git("for-each-ref", "--merged", "origin/main", "--sort=-creatordate", "--format=%(refname:short)",
                   "refs/tags/v[0-9]*")
    tags = [t for t in out.split() if re.fullmatch(r"v\d+\.\d+\.\d+(-beta\.\d+)?", t)]
    if not tags:
        raise Skip("找不到上一个版本 tag")
    return tags[0]


def next_beta(tag: str) -> str:
    mm = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)(?:-beta\.(\d+))?", tag)
    major, minor, patch, beta = mm.groups()
    if beta:
        return f"{major}.{minor}.{patch}-beta.{int(beta) + 1}"
    return f"{major}.{minor}.{int(patch) + 1}-beta.1"


def docs_only(m, sha: str) -> bool:
    _, out = m.git("show", "--name-only", "--format=", sha)
    files = [f for f in out.splitlines() if f.strip()]
    return bool(files) and all(f.startswith("docs/") or f.endswith(".md") for f in files)


def plan(m, q: dict, force: bool = False) -> dict:
    m.git("fetch", "-q", "--tags", "--force", "origin", timeout=600)
    m.git("fetch", "-q", "origin", "main", timeout=600)
    tag = last_tag(m)
    _, out = m.git("log", "--no-merges", "--format=%H%x1f%s", f"{tag}..origin/main")
    commits = [line.split("\x1f", 1) for line in out.splitlines() if "\x1f" in line]
    ours = {x["sha"]: x for x in q.get("merged") or [] if x.get("sha")}
    mine, others = [], []
    for sha, subject in commits:
        if sha in ours:
            mine.append((sha, subject))
        elif subject.startswith("chore(release)") or docs_only(m, sha):
            continue
        else:
            others.append(subject)
    if not mine and not force:
        raise Skip("没有新的自动驾驶修复", tell=False)
    if others and not force:
        listed = "\n".join(f"- {s}" for s in others[:5]) + (f"\n- …共 {len(others)} 个" if len(others) > 5 else "")
        raise Skip(f"{tag} 以来 main 上有 {len(others)} 个不是自动驾驶的提交，要你自己发版时一起看：\n{listed}")
    notes = []
    commit_note: dict[str, str] = {}
    for sha, subject in mine:
        _, body = m.git("log", "-1", "--format=%B", sha)
        found = NOTE_RE.findall(body)
        if not found:
            raise Skip(f"自动驾驶提交「{subject}」没写 Release note，说明没法自动生成")
        for lang, text in found:
            if UNSAFE_NOTE.search(text) or len(text) > 240:
                raise Skip(f"自动驾驶提交「{subject}」的 Release note 含链接或标记、或太长，不自动发：{text[:120]}")
            clean = text.strip()
            notes.append(clean)
            if not lang and sha not in commit_note:
                commit_note[sha] = clean
    _, prs = m.run(["gh", "pr", "list", "-R", m.REPO, "--state", "open", "--json", "number,headRefName"], timeout=60)
    try:
        busy = [p for p in json.loads(prs or "[]") if re.search(r"release-\d", p.get("headRefName", ""))]
    except ValueError:
        busy = []
    if busy:
        raise Skip(f"已有发版 PR #{busy[0]['number']} 开着")
    rc, _ = m.run(["pgrep", "-f", "scripts/release/release.mjs"], timeout=10)
    if rc == 0:
        raise Skip("本机已有 pnpm release 在跑")
    fb_items, gh_items, issue_records = [], [], []
    for sha, subject in mine:
        rec = ours[sha]
        src = rec.get("source") or "feedback"
        if src == "github":
            gh_items.append(rec["id"])
            issue_num = int(rec.get("issue") or rec["id"])
        else:
            fb_items.append(rec["id"])
            issue_num = int(rec.get("issue") or 0)
        if issue_num > 0:
            issue_records.append({
                "issue": issue_num,
                "pr": int(rec.get("pr") or 0),
                "subject": subject,
                "note": commit_note.get(sha, ""),
            })
    return {"tag": tag, "version": next_beta(tag), "commits": mine, "notes": notes,
            "items": fb_items, "gh_items": gh_items, "issue_records": issue_records}


def sh(m, args: list[str], cwd: str, logf: str, timeout: float = 1800) -> tuple[int, str]:
    """用 zsh 跑：会读 ~/.zshenv 里的 FUYU_BOT_INBOX / FUYU_FUXI（分享图推给 QQ 机器人和浮汐）。"""
    return m.run(["/bin/zsh", "-c", 'cd "$0" && exec "$@"', cwd, *args], timeout=timeout, logf=logf,
                 on_line=m.live_line)


def must(m, args: list[str], cwd: str, logf: str, timeout: float = 1800, what: str = "") -> str:
    rc, out = sh(m, args, cwd, logf, timeout)
    if rc != 0:
        raise RuntimeError(f"{what or ' '.join(args[:3])} 失败：{out.strip()[-300:]}")
    return out


def ensure_clone(m, logf: str) -> None:
    if not os.path.isdir(os.path.join(m.PUSH_CLONE, ".git")):
        m.log(f"第一次用：克隆 {m.REPO} 到 {m.PUSH_CLONE}")
        rc, out = m.run(["gh", "repo", "clone", m.REPO, m.PUSH_CLONE, "--", "--filter=blob:none"], timeout=1800, logf=logf)
        if rc != 0:
            raise RuntimeError(f"克隆失败：{out[-200:]}")


def prepare_lane(m, logf: str) -> str:
    lane = os.path.join(m.WORK, "release")
    if not os.path.isdir(lane):
        rc, out = m.git("worktree", "add", "--detach", lane, "origin/main", logf=logf)
        if rc != 0:
            raise RuntimeError(f"建发版目录失败：{out[-200:]}")
    m.git("checkout", "-q", "--detach", "-f", "origin/main", cwd=lane, logf=logf)
    m.git("clean", "-fdq", cwd=lane, logf=logf)
    return lane


def finalize_notes(lane: str, version: str, placeholder: bool = False) -> str:
    path = os.path.join(lane, "docs", "releases", f"v{version}.md")
    with open(path, encoding="utf-8") as f:
        text = f.read()
    at = text.find("## 关于这个版本")
    if at < 0:
        raise RuntimeError("草稿里找不到「## 关于这个版本」")
    text = text[at:]
    zh = re.search(r"## 更新内容\n\n(.*?)\n\n---", text, re.S)
    if placeholder and zh and zh.group(1).strip() in ("", "-"):
        text = text.replace("## 更新内容\n\n-\n", "## 更新内容\n\n- **演练**：自动驾驶 beta 车次演练，不会发布。\n", 1)
        text = text.replace("## What's New\n\n-\n", "## What's New\n\n- **Rehearsal**: autopilot beta train rehearsal, never published.\n", 1)
        zh = re.search(r"## 更新内容\n\n(.*?)\n\n---", text, re.S)
    if not zh or zh.group(1).strip() in ("", "-"):
        raise RuntimeError("草稿的「更新内容」是空的")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return zh.group(1).strip()


def pause_other_auto_merges(m, logf: str) -> list[dict]:
    _, out = m.run(["gh", "pr", "list", "-R", m.REPO, "--state", "open", "--json",
                    "number,headRefOid,autoMergeRequest"], timeout=60)
    paused: list[dict] = []
    try:
        for p in json.loads(out or "[]"):
            req = p.get("autoMergeRequest")
            if req:
                num = int(p["number"])
                rc, _ = m.run(["gh", "pr", "merge", str(num), "-R", m.REPO, "--disable-auto"], timeout=60, logf=logf)
                if rc == 0:
                    saved = m.load_squash_meta(num) if hasattr(m, "load_squash_meta") else {}
                    paused.append({
                        "number": num,
                        "method": (req.get("mergeMethod") or "SQUASH").lower(),
                        "head_sha": p.get("headRefOid") or "",
                        "subject": req.get("commitHeadline") or saved.get("subject") or "",
                        "body": req.get("commitBody") or saved.get("body") or "",
                    })
    except ValueError:
        pass
    if paused:
        m.log("暂停了这些 PR 的自动合并，发完恢复：" + "、".join(f"#{x['number']}" for x in paused))
    return paused


def restore_auto_merges(m, paused: list, logf: str) -> None:
    for item in paused:
        if isinstance(item, tuple):
            num, method, head_sha, subj, body = item[0], item[1], "", "", ""
        else:
            num = item["number"]
            method = item.get("method") or "squash"
            head_sha = item.get("head_sha") or ""
            subj = item.get("subject") or ""
            body = item.get("body") or ""
        args = ["gh", "pr", "merge", str(num), "-R", m.REPO, "--auto", f"--{method}"]
        if subj:
            args += ["--subject", subj]
        body_file = ""
        if body:
            body_file = os.path.join(m.LOGS, f"restore-pr-{num}-squash.md")
            with open(body_file, "w", encoding="utf-8") as f:
                f.write(body)
            args += ["--body-file", body_file]
        if head_sha:
            args += ["--match-head-commit", head_sha]
        m.run(args, timeout=60, logf=logf)


def wait_merged(m, branch: str) -> tuple[int, str]:
    deadline = time.time() + MERGE_WAIT_SEC
    number = 0
    while time.time() < deadline:
        _, out = m.run(["gh", "pr", "list", "-R", m.REPO, "--head", branch, "--state", "all",
                        "--json", "number,state,mergeCommit"], timeout=60)
        try:
            rows = json.loads(out or "[]")
        except ValueError:
            rows = []
        if rows:
            number = rows[0]["number"]
            if rows[0]["state"] == "MERGED":
                return number, (rows[0].get("mergeCommit") or {}).get("oid", "")
            if rows[0]["state"] == "CLOSED":
                raise RuntimeError(f"发版 PR #{number} 被关了")
        time.sleep(60)
    raise RuntimeError(f"发版 PR #{number} 90 分钟还没合并（CI 没过或在排队）")


def missing_release_assets(info: dict) -> list[str]:
    if not info:
        return ["release 尚未生成"]
    missing = []
    if info.get("isDraft"):
        missing.append("release 仍处于 Draft 状态")
    names = {a.get("name", "") for a in (info.get("assets") or []) if isinstance(a, dict)}
    for label, ok in REQUIRED_ASSET_GROUPS:
        if not ok(names):
            missing.append(f"缺少 {label}")
    return missing


def verify_release_assets(m, tag: str, logf: str) -> str:
    """Tag ≠ Release：确认 GitHub Release 已正式发布且安装包 + latest.json 完整，再对外通知。"""
    deadline = time.time() + ASSET_VERIFY_WAIT_SEC
    last_missing = ["release 尚未生成"]
    while True:
        rc, out = m.run(["gh", "release", "view", tag, "-R", m.REPO, "--json", "isDraft,url,assets"],
                        timeout=60, logf=logf)
        if rc == 0:
            try:
                info = json.loads(out or "{}")
            except ValueError:
                info = {}
            last_missing = missing_release_assets(info)
            if not last_missing:
                url = info.get("url") or f"https://github.com/{m.REPO}/releases/tag/{tag}"
                m.log(f"发布产物校验通过：{tag}（{len(info.get('assets') or [])} 个文件）")
                return url
        if time.time() >= deadline:
            raise RuntimeError(f"Release {tag} 产物校验未通过：{'、'.join(last_missing)}")
        time.sleep(ASSET_VERIFY_POLL_SEC)


def comment_issues_released(m, tag: str, release_url: str, issue_records: list[dict], logf: str) -> None:
    """在本次 beta 包含的所有关联 Issue 下回复版本与下载链接，打 fixed-in-beta 标签，保持 open 等反馈人确认。"""
    if not issue_records:
        return
    m.run(["gh", "label", "create", "fixed-in-beta", "-R", m.REPO,
           "--color", "0e8a16", "--description", "已在测试版中修复，待反馈人确认"],
          timeout=30, logf=logf)
    seen: set[int] = set()
    for rec in issue_records:
        issue = int(rec.get("issue") or 0)
        if issue <= 0 or issue in seen:
            continue
        seen.add(issue)
        try:
            rc, out = m.run(["gh", "issue", "view", str(issue), "-R", m.REPO, "--json", "comments"],
                            timeout=30, logf=logf)
            if rc == 0:
                try:
                    comments = (json.loads(out or "{}")).get("comments") or []
                except ValueError:
                    comments = []
                if any(tag in (c.get("body") or "") for c in comments):
                    continue
            m.run(["gh", "issue", "edit", str(issue), "-R", m.REPO, "--add-label", "fixed-in-beta"],
                  timeout=30, logf=logf)
            pr_part = f"（PR #{rec['pr']}）" if rec.get("pr") else ""
            note_part = f"\n\n修复说明：{rec['note']}" if rec.get("note") else ""
            body = (
                f"已在测试版 **{tag}** 中修复{pr_part}。{note_part}\n\n"
                f"- 更新方式：在浮屿「设置 → 关于 → 版本」切到测试版即可检查更新，或直接查看发布页：{release_url}\n"
                f"- 这个 Issue 会暂时保持开启，更新后如果确认已解决或还有问题，欢迎直接在这里回复。"
            )
            rc, out = m.run(["gh", "issue", "comment", str(issue), "-R", m.REPO, "--body", body],
                            timeout=30, logf=logf)
            if rc == 0:
                m.log(f"已在 Issue #{issue} 回复测试版 {tag} 并打上 fixed-in-beta")
            else:
                m.log(f"Issue #{issue} 回复失败：{out.strip()[-150:]}")
        except Exception as e:
            m.log(f"Issue #{issue} 通知异常：{e}")


def run_train(m, q: dict, dry: bool = False, force: bool = False) -> None:
    logf = os.path.join(m.LOGS, f"beta-{time.strftime('%m%d%H%M')}.log")
    try:
        ensure_clone(m, logf)
        p = plan(m, q, force=force)
    except Skip as e:
        m.log(f"今天不发 beta：{e}")
        if not dry:
            m.api_retry("POST", "/autopilot/beta", {"event": "skipped", "text": str(e), "tell": e.tell})
        return
    except Exception as e:
        m.log(f"判断要不要发 beta 时出错：{e}")
        if not dry:
            m.api_retry("POST", "/autopilot/beta", {"event": "skipped", "tell": True, "text": f"判断时出错：{str(e)[:300]}"})
        return
    version = p["version"]
    m.log(f"发 beta v{version}：{len(p['commits'])} 个自动驾驶修复（{p['tag']} 之后）")
    if not dry:
        m.api_retry("POST", "/autopilot/beta", {"event": "started", "tag": f"v{version}"})
    paused: list = []
    try:
        lane = prepare_lane(m, logf)
        m.log("装依赖")
        must(m, ["pnpm", "install", "--frozen-lockfile", "--prefer-offline"], lane, logf, what="pnpm install")
        must(m, ["pnpm", "release:version", version], lane, logf, what="release:version")
        changes = finalize_notes(lane, version, placeholder=dry and force)
        m.log("发布说明：\n" + changes)
        must(m, ["pnpm", "release:share", version, "--no-open", "--no-copy"], lane, logf, what="release:share")
        must(m, ["pnpm", "test:regression", "version-history", "--update-snapshots"], lane, logf, 3600,
             what="回归快照")
        m.git("add", "-A", cwd=lane, logf=logf)
        _, staged = m.git("diff", "--cached", "--name-only", cwd=lane)
        stray = [f for f in staged.splitlines() if f.strip() and not RELEASE_FILES.match(f)]
        if stray:
            raise RuntimeError("版本号提交里混进了别的文件：" + "、".join(stray[:5]))
        rc, out = m.git("commit", "-q", "-m", f"chore(release): {version}", cwd=lane, logf=logf)
        if rc != 0:
            raise RuntimeError(f"提交失败：{out[-200:]}")
        if dry:
            _, stat = m.git("show", "--stat", "--format=%s", "HEAD", cwd=lane)
            m.log(f"（演练）到此为止，没推送：\n{stat}")
            return
        body = os.path.join(m.LOGS, f"beta-{version}-pr.md")
        with open(body, "w", encoding="utf-8") as f:
            f.write(f"## 改了什么\n\n自动驾驶 beta 车次 v{version}（{p['tag']} 之后），带上：\n\n"
                    + "\n".join(f"- {s}" for _, s in p["commits"]) + f"\n\n更新内容：\n\n{changes}\n\n"
                    f"## 关联\n\n发布说明 `docs/releases/v{version}.md`\n")
        paused = pause_other_auto_merges(m, logf)
        m.log("开发版 PR（release:open）")
        must(m, ["pnpm", "release:open", "--body", body], lane, logf, 3600, what="release:open")
        number, sha = wait_merged(m, f"land/TixXin/release-{version}")
        m.log(f"发版 PR #{number} 已合并，开始 pnpm release")
        restore_auto_merges(m, paused, logf)
        paused = []
        m.git("fetch", "-q", "origin", cwd=lane, logf=logf, timeout=600)
        m.git("checkout", "-q", "--detach", sha or "origin/main", cwd=lane, logf=logf)
        out = must(m, ["pnpm", "release"], lane, logf, RELEASE_TIMEOUT, what="pnpm release")
        if "Published" not in out:
            raise RuntimeError("pnpm release 结束了但日志里没有 Published，去看日志：" + logf)
        tag_name = f"v{version}"
        release_url = verify_release_assets(m, tag_name, logf)
        comment_issues_released(m, tag_name, release_url, p.get("issue_records") or [], logf)
        m.api_retry("POST", "/autopilot/beta", {"event": "released", "tag": tag_name,
                                                "items": p["items"], "gh_items": p.get("gh_items") or [],
                                                "text": changes[:600]})
        m.log(f"beta {tag_name} 已发布并校验通过")
    except Exception as e:
        m.log(f"beta v{version} 没发成：{e}")
        if not dry:
            m.api_retry("POST", "/autopilot/beta", {"event": "failed", "tag": f"v{version}", "text": f"{str(e)[:400]}（日志 {logf}）"})
    finally:
        if paused:
            restore_auto_merges(m, paused, logf)
