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
import shutil
import tempfile
import time
import urllib.parse
import urllib.request

SITE_BETA_LATEST_URL = "https://fuyu.tix.xin/api/update/beta/latest.json"
CHANNEL_VERIFY_WAIT_SEC = 60
SITE_VERIFY_WAIT_SEC = 45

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


def _commit_has_safe_notes(m, sha: str) -> bool:
    _, body = m.git("log", "-1", "--format=%B", sha)
    found = NOTE_RE.findall(body or "")
    if not found:
        return False
    has_zh = any(not lang for lang, _ in found)
    has_en = any(bool(lang) for lang, _ in found)
    return has_zh and has_en and all(not UNSAFE_NOTE.search(txt) and len(txt) <= 240 for _, txt in found)


def plan(m, q: dict, force: bool = False) -> dict:
    m.git("fetch", "-q", "--tags", "--force", "origin", timeout=600)
    m.git("fetch", "-q", "origin", "main", timeout=600)
    tag = last_tag(m)
    _, out = m.git("log", "--no-merges", "--format=%H%x1f%s", f"{tag}..origin/main")
    commits = [line.split("\x1f", 1) for line in out.splitlines() if "\x1f" in line]
    ours_by_sha: dict[str, list[dict]] = {}
    for x in q.get("merged") or []:
        if x.get("sha"):
            ours_by_sha.setdefault(x["sha"], []).append(x)
    allow_ride_along = bool(q.get("allow_noted_others", False))
    mine, others = [], []
    for sha, subject in commits:
        if sha in ours_by_sha:
            mine.append((sha, subject))
        elif subject.startswith("chore(release)") or docs_only(m, sha):
            continue
        elif allow_ride_along and _commit_has_safe_notes(m, sha):
            continue
        else:
            others.append(subject)
    if not mine and not force:
        raise Skip("没有新的自动驾驶修复", tell=False)
    if others and not force:
        listed = "\n".join(f"- {s}" for s in others[:5]) + (f"\n- …共 {len(others)} 个" if len(others) > 5 else "")
        # 末尾给出现成的命令：/发beta 强制发车，连这些提交一起发（12-07 12:30 这条只说了不发，没说怎么发）
        raise Skip(f"{tag} 以来 main 上有 {len(others)} 个不是自动驾驶的提交，要你自己发版时一起看：\n{listed}"
                   "\n要现在发就回 /发beta")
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
        for rec in ours_by_sha[sha]:
            src = rec.get("source") or "feedback"
            if src == "github":
                if rec["id"] not in gh_items:
                    gh_items.append(rec["id"])
                issue_num = int(rec.get("issue") or rec["id"])
            else:
                if rec["id"] not in fb_items:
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


def _norm_ver(v: str) -> str:
    return (v or "").strip().lstrip("vV")


def _read_gh_channel_version(m, release_tag: str, logf: str) -> str:
    d = tempfile.mkdtemp(prefix="fuxi-ch-")
    try:
        args = ["gh", "release", "download"]
        if release_tag:
            args.append(release_tag)
        args += ["-R", m.REPO, "--pattern", "latest.json", "--dir", d, "--clobber"]
        rc, _ = m.run(args, timeout=45, logf=logf)
        p = os.path.join(d, "latest.json")
        if rc != 0 or not os.path.isfile(p):
            return ""
        with open(p, encoding="utf-8") as f:
            return _norm_ver((json.load(f) or {}).get("version") or "")
    except Exception:
        return ""
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _read_site_beta_version(url: str = SITE_BETA_LATEST_URL) -> str:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "fuxi-autopilot", "Cache-Control": "no-cache"})
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read(2 << 20).decode("utf-8", "replace") or "{}")
        return _norm_ver(data.get("version") or "")
    except Exception:
        return ""


def verify_update_channels(m, version: str, logf: str, site_fetcher=None) -> str:
    """双源发布清单核验（对齐 after-release.mjs channelProblems）：
    1. GitHub beta-channel/latest.json 必须指向 version；
    2. GitHub 稳定版 latest.json 绝不能被污染成 beta version；
    3. 检查国内官网 fuyu.tix.xin/api/update/beta/latest.json 是否已同步到位（超时不阻断已发版本，附提示）。"""
    want = _norm_ver(version)
    deadline = time.time() + CHANNEL_VERIFY_WAIT_SEC
    gh_beta = ""
    while True:
        gh_beta = _read_gh_channel_version(m, "beta-channel", logf)
        if gh_beta == want:
            break
        if time.time() >= deadline:
            raise RuntimeError(f"GitHub beta-channel 清单版本未就绪（期望 {want}，实读 {gh_beta or '空'}）")
        time.sleep(10)
    gh_stable = _read_gh_channel_version(m, "", logf)
    if gh_stable and gh_stable == want:
        raise RuntimeError(f"严重异常：GitHub 稳定版通道被误刷成了测试版 {want}！请立即按 updater.md 撤回")

    fetch_site = site_fetcher or _read_site_beta_version
    site_deadline = time.time() + SITE_VERIFY_WAIT_SEC
    site_ver = ""
    while True:
        site_ver = fetch_site()
        if site_ver == want:
            m.log(f"双源更新清单核验通过：GitHub beta-channel 与官网 CDN 均为 {want}（稳定通道 {gh_stable or '未变'}）")
            return ""
        if time.time() >= site_deadline:
            warn = f"⚠️ GitHub beta-channel 已就绪，但官网 CDN 清单当前为 {site_ver or '未读到'}（可检查 fuyu-desktop 的 pnpm releases:import v{want}）"
            m.log(warn)
            return warn
        time.sleep(10)


def push_bark_alert(title: str, body: str) -> bool:
    """使用本机 ~/.tauri/fuyu/bark.json 或环境变量发送高优穿透通知（失败不抛错）。"""
    endpoint = os.environ.get("FUYU_BARK_ENDPOINT", "").strip()
    keys_raw = os.environ.get("FUYU_BARK_KEYS", "").strip()
    keys = [k.strip() for k in keys_raw.split(",") if k.strip()] if keys_raw else []
    if not (endpoint and keys):
        cfg_path = os.path.join(os.path.expanduser("~"), ".tauri", "fuyu", "bark.json")
        try:
            with open(cfg_path, encoding="utf-8") as f:
                cfg = json.load(f)
            endpoint = endpoint or str(cfg.get("endpoint") or "").strip()
            keys = keys or [str(k).strip() for k in (cfg.get("deviceKeys") or []) if str(k).strip()]
        except (OSError, ValueError):
            return False
    if not endpoint or not keys or os.environ.get("FUYU_BARK") == "0":
        return False
    ok_any = False
    for key in keys[:5]:
        url = f"{endpoint.rstrip('/')}/{urllib.parse.quote(key)}"
        payload = urllib.parse.urlencode({"title": title, "body": body[:600], "level": "timeSensitive"}).encode("utf-8")
        try:
            req = urllib.request.Request(url, data=payload, method="POST")
            with urllib.request.urlopen(req, timeout=10) as r:
                if 200 <= r.status < 300:
                    ok_any = True
        except Exception:
            continue
    return ok_any


def yank_beta(m, req: dict, dry: bool = False) -> None:
    """48h 质量哨兵秒级撤回（遵循 Fuyu updater.md：仅将上一健康版 latest.json 覆盖到 beta-channel，绝不删包、不动 stable）。"""
    bad_tag = str(req.get("bad_tag") or "").strip()
    good_tag = str(req.get("good_tag") or "").strip()
    manual = bool(req.get("manual"))
    logf = os.path.join(m.LOGS, f"yank-{time.strftime('%m%d%H%M')}.log")
    if not good_tag or not re.fullmatch(r"v\d+\.\d+\.\d+(?:-beta\.\d+)?", good_tag):
        m.api_retry("POST", "/autopilot/beta", {"event": "yank_failed", "bad_tag": bad_tag,
                                                "text": f"缺少合法的回退目标版本号：{good_tag!r}"})
        return
    reason = str(req.get("reason") or "主人手动触发 /撤回beta")
    if not manual:
        d = m.decide("yank", {
            "bad_tag": bad_tag,
            "good_tag": good_tag,
            "reporter_count": req.get("reporter_count", 0),
            "reports": req.get("reports") or [],
        }, logf)
        if not d or d.get("verdict") != "yank":
            why_keep = (d or {}).get("reason") or "决策模型未确认为新测试版严重回归"
            m.log(f"自动撤回复核结论：保留 {bad_tag}（{why_keep}）")
            if not dry:
                m.api_retry("POST", "/autopilot/beta", {
                    "event": "yank_dismissed",
                    "bad_tag": bad_tag,
                    "reporter_count": int(req.get("reporter_count") or 0),
                    "text": why_keep,
                })
            return
        reason = d.get("reason") or reason

    tmp = tempfile.mkdtemp(prefix="fuxi-yank-")
    try:
        rc_dl, out_dl = m.run(
            ["gh", "release", "download", good_tag, "-R", m.REPO, "--pattern", "latest.json", "--dir", tmp, "--clobber"],
            timeout=60, logf=logf,
        )
        good_json = os.path.join(tmp, "latest.json")
        if rc_dl != 0 or not os.path.isfile(good_json):
            raise RuntimeError(f"下载上一健康版本 {good_tag} 的 latest.json 失败：{out_dl[-180:]}")
        with open(good_json, encoding="utf-8") as f:
            parsed = json.load(f)
        if not parsed.get("version") or not parsed.get("platforms"):
            raise RuntimeError(f"{good_tag} 的 latest.json 缺少 version 或 platforms 字段")
        if dry:
            m.log(f"（演练）校验通过，准备将 beta-channel 回退至 {good_tag}，不执行上传")
            return
        rc_up, out_up = m.run(
            ["gh", "release", "upload", "beta-channel", good_json, "-R", m.REPO, "--clobber"],
            timeout=60, logf=logf,
        )
        if rc_up != 0:
            raise RuntimeError(f"上传回退清单至 beta-channel 失败：{out_up[-180:]}")
        now_ver = _read_gh_channel_version(m, "beta-channel", logf)
        if now_ver and now_ver != _norm_ver(good_tag):
            raise RuntimeError(f"回读 beta-channel 版本不符（期望 {_norm_ver(good_tag)}，实读 {now_ver}）")
        m.log(f"已将 beta-channel 更新清单从 {bad_tag} 撤回至 {good_tag}")
        push_bark_alert(
            f"浮屿测试版 {bad_tag} 已紧急撤回",
            f"beta-channel 已切回 {good_tag}，自动驾驶已降级为只出 PR。原因：{reason}",
        )
        m.api_retry("POST", "/autopilot/beta", {
            "event": "yanked",
            "bad_tag": bad_tag,
            "good_tag": good_tag,
            "text": reason,
        })
    except Exception as e:
        m.log(f"撤回 {bad_tag} 失败：{e}")
        if not dry:
            m.api_retry("POST", "/autopilot/beta", {
                "event": "yank_failed",
                "bad_tag": bad_tag,
                "text": str(e)[:300],
            })
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def graduate_stable_issues(m, req: dict, dry: bool = False) -> None:
    """正式版发布毕业闭环：将此前已在 beta 修复且观察期未重开的关联 GitHub Issue 留言正式版号并自动关闭。"""
    stable_tag = str(req.get("tag") or "").strip()
    rows = req.get("items") or []
    if not stable_tag or not rows:
        return
    logf = os.path.join(m.LOGS, f"graduate-{stable_tag}-{time.strftime('%m%d%H%M')}.log")
    closed_issues: list[int] = []
    for r in rows:
        issue = int(r.get("issue") or 0)
        if issue <= 0 or issue in closed_issues:
            continue
        if dry:
            closed_issues.append(issue)
            continue
        rc_v, out_v = m.run(["gh", "issue", "view", str(issue), "-R", m.REPO, "--json", "state,comments"],
                            timeout=30, logf=logf)
        if rc_v == 0:
            try:
                info = json.loads(out_v or "{}")
            except ValueError:
                info = {}
            if info.get("state") == "CLOSED":
                closed_issues.append(issue)
                continue
            already = any(stable_tag in (c.get("body") or "") for c in (info.get("comments") or []))
            if not already:
                msg = (
                    f"该修复已随正式版 **{stable_tag}** 发布，感谢你的反馈与测试确认！\n"
                    f"稳定版通道检查更新即可升级；后续如有问题欢迎随时留言。"
                )
                m.run(["gh", "issue", "comment", str(issue), "-R", m.REPO, "--body", msg], timeout=30, logf=logf)
        m.run(["gh", "issue", "edit", str(issue), "-R", m.REPO, "--remove-label", "fixed-in-beta"], timeout=30, logf=logf)
        rc_cl, _ = m.run(["gh", "issue", "close", str(issue), "-R", m.REPO], timeout=30, logf=logf)
        if rc_cl == 0:
            closed_issues.append(issue)
            m.log(f"正式版 {stable_tag} 毕业：已自动关闭 Issue #{issue}")
    if not dry:
        m.api_retry("POST", "/autopilot/graduate", {"tag": stable_tag, "closed_issues": closed_issues})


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


def released_comment(tag: str, release_url: str, rec: dict) -> str:
    """发 beta 时留在 Issue 下的话（开头「已在测试版 **」是守护进程找这条留言的记号，别改）。"""
    pr_part = f"（PR #{rec['pr']}）" if rec.get("pr") else ""
    note_part = f"\n\n修复说明：{rec['note']}" if rec.get("note") else ""
    return (
        f"已在测试版 **{tag}** 中修复{pr_part}。{note_part}\n\n"
        f"- 更新方式：在浮屿「设置 → 关于 → 版本」切到测试版即可检查更新，或直接查看发布页：{release_url}\n"
        f"- 这个 Issue 先关闭了。更新后还有问题，直接在这里回复（会重新打开继续查），或者新开一个 Issue。"
    )


def comment_issues_released(m, tag: str, release_url: str, issue_records: list[dict], logf: str) -> None:
    """在本次 beta 包含的所有关联 Issue 下回复版本与更新方式，打 fixed-in-beta 标签，然后直接关闭
    （2026-12-07 主人定的规则：发 beta 就关，不再开着等确认；没修好回复会重开，或者另提）。
    关闭后的新评论照样由守护进程跟进（handle_gh_followup）。"""
    if not issue_records:
        return
    m.run(["gh", "label", "create", "fixed-in-beta", "-R", m.REPO,
           "--color", "0e8a16", "--description", "已在测试版中修复（Issue 已关闭，没修好回复会重开）"],
          timeout=30, logf=logf)
    seen: set[int] = set()
    for rec in issue_records:
        issue = int(rec.get("issue") or 0)
        if issue <= 0 or issue in seen:
            continue
        seen.add(issue)
        try:
            rc, out = m.run(["gh", "issue", "view", str(issue), "-R", m.REPO, "--json", "comments,state"],
                            timeout=30, logf=logf)
            info: dict = {}
            if rc == 0:
                try:
                    info = json.loads(out or "{}") or {}
                except ValueError:
                    info = {}
            commented = any(tag in (c.get("body") or "") for c in info.get("comments") or [])
            if not commented:
                m.run(["gh", "issue", "edit", str(issue), "-R", m.REPO, "--add-label", "fixed-in-beta"],
                      timeout=30, logf=logf)
                rc, out = m.run(["gh", "issue", "comment", str(issue), "-R", m.REPO,
                                 "--body", released_comment(tag, release_url, rec)], timeout=30, logf=logf)
                if rc != 0:
                    m.log(f"Issue #{issue} 回复失败：{out.strip()[-150:]}")
                    continue   # 没留言就不关：关了用户也不知道为什么
            if info.get("state") != "CLOSED":
                rc, out = m.run(["gh", "issue", "close", str(issue), "-R", m.REPO, "--reason", "completed"],
                                timeout=30, logf=logf)
                m.log(f"已在 Issue #{issue} 回复测试版 {tag} 并关闭" if rc == 0
                      else f"Issue #{issue} 已回复，关闭失败：{out.strip()[-150:]}")
        except Exception as e:
            m.log(f"Issue #{issue} 通知异常：{e}")


def follow_external(m, q: dict, dry: bool = False) -> None:
    """设置「beta 由别处发」开着时（12-07 总管定：浮屿的 beta 只由 Orca 每小时那条发）：浮汐不发车，
    看到 origin/main 上出现新的、已正式发布的版本 tag，就把里面带上的自动驾驶修复当成「已随 beta 发出」——
    Issue 下回复并关闭、浮汐记 released（回群 @ 反馈人），和自己发车时一样。"""
    logf = os.path.join(m.LOGS, f"beta-follow-{time.strftime('%m%d%H%M')}.log")
    ensure_clone(m, logf)
    m.git("fetch", "-q", "--tags", "--force", "origin", timeout=600)
    m.git("fetch", "-q", "origin", "main", timeout=600)
    try:
        tag = last_tag(m)
    except Skip:
        return
    seen = str(q.get("beta_seen_tag") or "")
    if tag == seen:
        return
    rc, out = m.run(["gh", "release", "view", tag, "-R", m.REPO, "--json", "isDraft,url,assets"], timeout=60, logf=logf)
    try:
        info = json.loads(out or "{}") if rc == 0 else {}
    except ValueError:
        info = {}
    if rc != 0 or missing_release_assets(info):
        return    # tag 有了、Release 还没正式发完：下一轮再看
    url = info.get("url") or f"https://github.com/{m.REPO}/releases/tag/{tag}"
    fb_items, gh_items, records = [], [], []
    for rec in q.get("merged") or []:
        sha = rec.get("sha") or ""
        if not sha or m.git("merge-base", "--is-ancestor", sha, tag)[0] != 0:
            continue
        _, body = m.git("log", "-1", "--format=%B", sha)
        note = next((t.strip() for lang, t in NOTE_RE.findall(body) if not lang), "")
        if (rec.get("source") or "feedback") == "github":
            gh_items.append(rec["id"])
            issue = int(rec.get("issue") or rec["id"])
        else:
            fb_items.append(rec["id"])
            issue = int(rec.get("issue") or 0)
        if issue > 0:
            records.append({"issue": issue, "pr": int(rec.get("pr") or 0), "subject": rec.get("title") or "", "note": note})
    codes = [f"FB-{i}" for i in fb_items] + [f"GH-{i}" for i in gh_items]
    m.log(f"别处发了 {tag}" + (f"，带上了 {'、'.join(codes)}" if codes else "，没有带上自动驾驶修复"))
    if dry:
        return
    comment_issues_released(m, tag, url, records, logf)
    m.api_retry("POST", "/autopilot/beta", {"event": "released", "tag": tag, "prev_tag": seen, "items": fb_items,
                                            "gh_items": gh_items, "external": True})


def run_train(m, q: dict, dry: bool = False, force: bool = False) -> None:
    t0 = time.monotonic()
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
        rc_rel, out = sh(m, ["pnpm", "release"], lane, logf, RELEASE_TIMEOUT)
        if f"Published v{version}" not in out and "Published" not in out:
            if rc_rel != 0:
                raise RuntimeError(f"pnpm release 失败：{out.strip()[-300:]}")
            raise RuntimeError("pnpm release 结束了但日志里没有 Published，去看日志：" + logf)
        if rc_rel != 0:
            m.log(f"pnpm release 主发布已完成（Published v{version}），收尾子步骤返回码 {rc_rel}，继续做双源清单核验与 Issue 回帖")
        tag_name = f"v{version}"
        release_url = verify_release_assets(m, tag_name, logf)
        ch_warn = verify_update_channels(m, version, logf)
        comment_issues_released(m, tag_name, release_url, p.get("issue_records") or [], logf)
        final_text = changes[:520] + (f"\n\n{ch_warn}" if ch_warn else "")
        m.api_retry("POST", "/autopilot/beta", {"event": "released", "tag": tag_name, "prev_tag": p["tag"],
                                                "items": p["items"], "gh_items": p.get("gh_items") or [],
                                                "duration_sec": int(time.monotonic() - t0),
                                                "text": final_text[:700]})
        m.log(f"beta {tag_name} 已发布并通过安装包与双源清单校验")
    except Exception as e:
        m.log(f"beta v{version} 没发成：{e}")
        if not dry:
            m.api_retry("POST", "/autopilot/beta", {"event": "failed", "tag": f"v{version}", "text": f"{str(e)[:400]}（日志 {logf}）"})
    finally:
        if paused:
            restore_auto_merges(m, paused, logf)
