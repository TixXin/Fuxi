"""社区 PR & 插件市场上新播报：
  - 监控插件市场仓库（默认 TixXin/fuyu-plugins）与主仓库（TixXin/Fuyu）的外部贡献者 PR；
  - 排除仓库拥有者本人与常见 bot（以及 community_ignore_users）；
  - 新 PR（非 Draft 或 Draft 转 Ready）→ 立刻私聊主人提醒审核（附快速审 PR 提示）；
  - PR 合并 → 私聊主人 + 自动发到用户群致谢/上新播报（不受营业时段限制，仅避开静默时段与夜间下线，期间暂存待恢复后发出）；
  - 首次同步只建基线，绝不把历史老 PR 刷出来；已通知事件落盘去重。
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from typing import TYPE_CHECKING

from .sending import SendJob

if TYPE_CHECKING:
    from .app import Bridge

log = logging.getLogger("fuxi.community")

API = "https://api.github.com/repos/{repo}/pulls?state=all&sort=updated&direction=desc&per_page=10"
INDEX_API = "https://api.github.com/repos/{repo}/contents/index.v3.json"
SYNC_EVERY = 10 * 60
FAIL_BACKOFF = (300, 900, 1800)   # 连续同步失败退避（5m → 15m → 30m），避免每 2 分钟打断流报错刷日志
NOTIFIED_MAX = 400
BOT_USERS = {"dependabot", "renovate", "github-actions", "claude", "pre-commit-ci", "codecov", "copilot"}


PR_SUMMARY_SYSTEM = (
    "你在帮桌面工具「浮屿」（Fuyu）把一条刚合并的 GitHub PR 翻成群友一眼能看懂的一句话中文介绍。\n"
    "要求：\n"
    "1. 只输出 1 句自然简洁的中文，不超过 45 字，不要带引号、前缀（如「简介：」）、编号或 emoji；\n"
    "2. 说清「修了什么问题 / 新增或优化了什么功能」，尽量用普通用户能听懂的话，不要生搬硬套英文代码标识符；\n"
    "3. 严格依据给定的标题和正文，不要编造里面没有的功能或细节。"
)

_TEMPLATE_HEADING = re.compile(
    r"^(?:what\s+changed|why|summary|description|changes|verification|test\s+plan|"
    r"改了什么|改动说明|修改内容|为什么|背景|验证|测试|变更说明|概述|简介|审核说明\s*/\s*review\s+notes)\s*[:：/?？]*$",
    re.I,
)
_PUBLISH_BOILERPLATE = re.compile(
    r"^(?:(?:上架|更新)\s+`?@|插件\s*/\s*Plugin\s*[:：]|源码\s*/\s*Source\s*[:：]|提交\s*/\s*Commit\s*[:：]|"
    r"插件目录\s*/\s*Folder\s*[:：]|(?:已通过\s*)?`?fuyu-plugin\s+check`?|由\s*`?fuyu-plugin\s+publish`?\s*生成)",
    re.I,
)
_PLUGIN_ID_RE = re.compile(r"插件\s*/\s*Plugin\s*[:：]\s*`?(@[a-z0-9_.-]+/[a-z0-9_.-]+)`?", re.I)
_LISTING_TITLE_RE = re.compile(r"^(?:上架|更新)\s+(.+?)\s+(\d+\.\d+\.\d+(?:[-+][\w.-]+)?)\s*(?:/.*)?$")


def _extract_plugin_id(body: str) -> str:
    m = _PLUGIN_ID_RE.search(body or "")
    return m.group(1).strip() if m else ""


def _parse_listing_title(title: str) -> tuple[str, str]:
    """「上架 加密行情 0.1.1 / List Crypto 0.1.1」→ (「加密行情」, 「0.1.1」)；不匹配返回 (title, '')。"""
    t = (title or "").strip()
    m = _LISTING_TITLE_RE.match(t)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return t, ""


def _clean_summary(body: str, limit: int = 120) -> str:
    """从 PR 正文里抽出一句可读摘要（去掉 Markdown 标题、模板小标题、上架模板元数据、注释、图片、代码块和多余空行）。"""
    text = re.sub(r"<!--[\s\S]*?-->", " ", body or "")
    text = re.sub(r"```[\s\S]*?```", " ", text)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"</?(?:sub|sup|br|hr|p|div|span)[^>]*>", "", text, flags=re.I)
    lines = []
    for raw in text.splitlines():
        s = re.sub(r"^[#>*\-\s`]+", "", raw).strip()
        if not s or len(s) < 4 or re.fullmatch(r"[-_=*]{3,}", s):
            continue
        if _TEMPLATE_HEADING.match(s) or _PUBLISH_BOILERPLATE.match(s):
            continue
        if s.lower().startswith(("fixes #", "closes #", "resolves #", "signed-off-by", "co-authored-by")):
            continue
        lines.append(s)
        if len(" ".join(lines)) >= limit:
            break
    out = " ".join(lines).strip()
    return (out[:limit - 1].rstrip() + "…") if len(out) > limit else out


def _pick_zh(val) -> str:
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, dict):
        return str(val.get("zh-CN") or val.get("zh") or val.get("en") or "").strip()
    return ""


class CommunityWatcher:
    def __init__(self, bridge: "Bridge", root: str, token: str | None = None, http=None):
        self.b = bridge
        self.root = root
        self.token = token if token is not None else os.environ.get("FUXI_GITHUB_TOKEN", "")
        self.http = http or self._http
        os.makedirs(root, mode=0o700, exist_ok=True)
        self._lock = threading.RLock()
        self.state: dict = self._load()
        self._fail_streak = 0
        self._retry_after = 0.0
        self._index_retry_after = 0.0

    def _path(self) -> str:
        return os.path.join(self.root, "state.json")

    def _load(self) -> dict:
        try:
            with open(self._path(), encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
        return {"plugins_repo": "", "plugins_etag": "", "plugins_synced_at": 0.0,
                "plugins_prs": {}, "notified": [], "pending_group": [], "last_error": ""}

    def _save(self) -> None:
        self.state["notified"] = (self.state.get("notified") or [])[-NOTIFIED_MAX:]
        p = self._path()
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=1)
        os.replace(tmp, p)

    def _http(self, url: str, etag: str = "", accept: str = "application/vnd.github+json") -> tuple[int, dict, bytes]:
        headers = {"User-Agent": "fuxi-bridge", "Accept": accept,
                   "X-GitHub-Api-Version": "2022-11-28"}
        if etag:
            headers["If-None-Match"] = etag
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=45) as r:
                return r.status, dict(r.headers), r.read(4 << 20)
        except urllib.error.HTTPError as e:
            if e.code == 304:
                return 304, dict(e.headers), b""
            raise RuntimeError(f"GitHub 返回 {e.code}") from None

    def _get_json(self, url: str, etag: str = "", accept: str = "application/vnd.github+json"):
        for attempt in range(3):
            try:
                if accept != "application/vnd.github+json" and self.http == self._http:
                    status, headers, body = self._http(url, etag, accept=accept)
                else:
                    status, headers, body = self.http(url, etag)
                if status == 304:
                    return 304, headers, None
                return status, headers, json.loads((body or b"[]").decode("utf-8"))
            except (OSError, http.client.HTTPException, ValueError) as e:
                if attempt == 2:
                    raise RuntimeError(f"网络中断（{type(e).__name__}）") from None
                time.sleep(2 * (attempt + 1))

    # ---- 过滤与去重 ----
    def is_external(self, user: str, repo: str) -> bool:
        """排除仓库作者本人、常见 bot 及 community_ignore_users。"""
        u = (user or "").strip().lower()
        if not u:
            return False
        owner = (repo or "").split("/")[0].strip().lower()
        if owner and u == owner:
            return False
        if u.endswith("[bot]") or u in BOT_USERS:
            return False
        ignore = {str(x).strip().lower() for x in (self.b.cfg.get("community_ignore_users") or []) if x}
        return u not in ignore

    def _mark_once(self, key: str) -> bool:
        seen = self.state.setdefault("notified", [])
        if key in seen:
            return False
        seen.append(key)
        return True

    def _target_groups(self) -> list[str]:
        b = self.b
        chats: list[str] = []
        ann = (b.cfg.get("announce_to") or "").strip()
        if ann:
            try:
                chats.append(b.resolve_chat(ann))
            except Exception:
                pass
        if not chats:
            for g in (b.cfg.get("feedback_groups") or []) + (b.cfg.get("assistant_groups") or []):
                try:
                    c = b.resolve_chat(g) if not g.endswith("@chatroom") else g
                except Exception:
                    continue
                if c not in chats:
                    chats.append(c)
        return [c for c in chats if b._allowed_chat(c)]

    def _send_owner(self, text: str) -> None:
        if hasattr(self.b, "notify_owner"):
            self.b.notify_owner(text)
            return
        to = self.b.owner_chat() if hasattr(self.b, "owner_chat") else "filehelper"

        def go():
            job = self.b.send(SendJob(chat=to, text=text, source="control"))
            if not job.ok:
                log.warning("社区 PR 私聊通知没发出去（%s）：%s", to, job.error)
        threading.Thread(target=go, name="comm-owner", daemon=True).start()

    # ---- 同步插件市场仓库 ----
    def sync_plugins(self, repo: str | None = None, now: float | None = None, flush: bool = True) -> str:
        repo = (repo or self.b.cfg.get("plugins_repo") or "").strip()
        if not repo:
            return "未设置插件市场仓库"
        now = now or time.time()
        with self._lock:
            changed_repo = repo != self.state.get("plugins_repo")
            first = changed_repo or not self.state.get("plugins_synced_at")
            etag = "" if first else (self.state.get("plugins_etag") or "")
            try:
                status, headers, data = self._get_json(API.format(repo=repo), etag)
            except Exception as e:
                self._fail_streak += 1
                wait = FAIL_BACKOFF[min(self._fail_streak - 1, len(FAIL_BACKOFF) - 1)]
                self._retry_after = now + wait
                self.state["last_error"] = str(e)[:160]
                self._save()
                raise
            self._fail_streak = 0
            self._retry_after = 0.0
            self.state["plugins_synced_at"] = now
            self.state["last_error"] = ""
            if changed_repo:
                self.state["plugins_repo"] = repo
                self.state["plugins_prs"] = {}
            if status == 304:
                self._save()
                return f"{repo}：无新变化"
            new_etag = headers.get("ETag") or headers.get("etag") or ""
            if new_etag:
                self.state["plugins_etag"] = new_etag
            prev_map: dict = self.state.setdefault("plugins_prs", {})
            owner_msgs: list[str] = []
            queued = 0
            for raw in data or []:
                num = raw.get("number")
                if not num:
                    continue
                cur = {
                    "number": num,
                    "title": raw.get("title") or "",
                    "user": (raw.get("user") or {}).get("login") or "",
                    "state": raw.get("state") or "",
                    "draft": bool(raw.get("draft")),
                    "merged_at": raw.get("merged_at"),
                    "html_url": raw.get("html_url") or "",
                    "body": (raw.get("body") or "")[:800],
                }
                prev = prev_map.get(str(num))
                prev_map[str(num)] = cur
                if first or not self.is_external(cur["user"], repo):
                    continue
                # 1) 外部新 PR（非 draft，或由 draft 转为 ready）→ 立刻私聊主人
                became_ready = prev is not None and prev.get("draft") and not cur["draft"] and cur["state"] == "open"
                is_new_open = prev is None and cur["state"] == "open" and not cur["draft"]
                if (is_new_open or became_ready) and self._mark_once(f"{repo}#{num}:opened"):
                    owner_msgs.append(self._fmt_owner_opened("plugin", repo, cur))
                # 2) 外部 PR 合并（上架）→ 私聊主人 + 入群播报队列
                if cur.get("merged_at") and not (prev or {}).get("merged_at") and self._mark_once(f"{repo}#{num}:merged"):
                    owner_msgs.append(self._fmt_owner_merged("plugin", repo, cur))
                    pkg_id = _extract_plugin_id(cur.get("body") or "")
                    already_announced = bool(pkg_id and not self._mark_once(f"market:{repo}:{pkg_id}"))
                    if self.b.cfg.get("community_notify") and not already_announced:
                        self._enqueue_group("plugin", repo, cur, now)
                        queued += 1
            self._save()
        if owner_msgs:
            self._send_owner("\n\n".join(owner_msgs))
        if queued and flush:
            self.flush_group(now)
        return f"{repo}：已同步（缓存 {len(prev_map)} 个 PR，新通知 {len(owner_msgs)} 条）"

    def sync_market_index(self, repo: str | None = None, now: float | None = None, flush: bool = True) -> str:
        """监控插件市场 index.v3.json 新上架插件（覆盖官方插件上架、维护者直接合入或社区上架后的完整元数据），
        首次同步仅建基线不刷旧插件；已由对应 PR 播报过的插件按 plugin_id 自动去重。"""
        repo = (repo or self.b.cfg.get("plugins_repo") or "").strip()
        if not repo:
            return "未设置插件市场仓库"
        now = now or time.time()
        with self._lock:
            changed_repo = repo != self.state.get("market_index_repo")
            first = changed_repo or not self.state.get("market_index_synced_at")
            etag = "" if first else (self.state.get("market_index_etag") or "")
            try:
                status, headers, data = self._get_json(
                    INDEX_API.format(repo=repo), etag, accept="application/vnd.github.raw+json",
                )
            except Exception:
                self._index_retry_after = now + FAIL_BACKOFF[0]
                raise
            self._index_retry_after = 0.0
            self.state["market_index_synced_at"] = now
            if changed_repo:
                self.state["market_index_repo"] = repo
                self.state["market_plugins"] = {}
            if status == 304:
                self._save()
                return f"{repo} index：无变化"
            new_etag = headers.get("ETag") or headers.get("etag") or ""
            if new_etag:
                self.state["market_index_etag"] = new_etag
            if not isinstance(data, dict) or not isinstance(data.get("plugins"), list):
                self._save()
                return f"{repo} index：格式忽略"
            known: dict = self.state.setdefault("market_plugins", {})
            pending: list = self.state.setdefault("pending_group", [])
            queued = 0
            for raw in data["plugins"]:
                if not isinstance(raw, dict):
                    continue
                pid = str(raw.get("name") or "").strip()
                if not pid:
                    continue
                versions = raw.get("versions") or []
                latest = versions[-1] if versions and isinstance(versions[-1], dict) else {}
                manifest = latest.get("manifest") if isinstance(latest.get("manifest"), dict) else {}
                pub = raw.get("publisher") if isinstance(raw.get("publisher"), dict) else {}
                display = _pick_zh(manifest.get("displayName")) or pid
                desc = _pick_zh(manifest.get("description"))
                ver = str(latest.get("version") or "").strip()
                author = str(pub.get("github") or "").strip()
                official = bool(pub.get("official"))
                url = str(latest.get("repository") or "").strip() or f"https://github.com/{repo}"
                is_new = pid not in known
                known[pid] = {
                    "display": display, "version": ver, "desc": desc[:200],
                    "user": author, "official": official, "url": url,
                }
                # 若同轮刚由 PR 入队但正文仅含发布模板，趁 flush 前补全中文名、版本和简介
                for item in pending:
                    if item.get("kind") == "plugin" and item.get("plugin_id") == pid:
                        if display:
                            item["title"] = display
                        if ver and not item.get("version"):
                            item["version"] = ver
                        if not item.get("summary") and desc:
                            item["summary"] = self._summarize_pr(
                                "plugin", {"title": display, "body": desc, "number": item.get("number", 0)},
                            )
                if first or not is_new:
                    continue
                if not self._mark_once(f"market:{repo}:{pid}"):
                    continue
                if self.b.cfg.get("community_notify"):
                    pr_like = {
                        "number": 0, "plugin_id": pid, "title": display, "version": ver,
                        "user": author, "official": official, "body": desc, "html_url": url,
                    }
                    self._enqueue_group("plugin", repo, pr_like, now)
                    queued += 1
            self._save()
        if queued and flush:
            self.flush_group(now)
        return f"{repo} index：已同步（共 {len(known)} 个插件，新上架 {queued} 个）"

    # ---- 接入主仓库 PR 事件（由 groupwork._fuyu_events 调用） ----
    def on_main_events(self, events: list[dict], repo: str, now: float | None = None) -> None:
        if not events:
            return
        now = now or time.time()
        owner_msgs: list[str] = []
        queued = 0
        with self._lock:
            for e in events:
                t = e.get("type")
                if t not in ("pr_opened", "pr_merged"):
                    continue
                user = e.get("user") or ""
                if not self.is_external(user, repo):
                    continue
                num = e.get("number")
                cur = {
                    "number": num,
                    "title": e.get("title") or "",
                    "user": user,
                    "draft": bool(e.get("draft")),
                    "html_url": e.get("url") or f"https://github.com/{repo}/pull/{num}",
                    "body": e.get("body") or "",
                }
                if t == "pr_opened" and not cur["draft"] and self._mark_once(f"{repo}#{num}:opened"):
                    owner_msgs.append(self._fmt_owner_opened("main", repo, cur))
                elif t == "pr_merged" and self._mark_once(f"{repo}#{num}:merged"):
                    owner_msgs.append(self._fmt_owner_merged("main", repo, cur))
                    if self.b.cfg.get("community_notify"):
                        self._enqueue_group("main", repo, cur, now)
                        queued += 1
            if owner_msgs or queued:
                self._save()
        if owner_msgs:
            self._send_owner("\n\n".join(owner_msgs))
        if queued:
            self.flush_group(now)

    # ---- 文案与群播报队列 ----
    @staticmethod
    def _fmt_owner_opened(kind: str, repo: str, pr: dict) -> str:
        tag = "插件市场新 PR" if kind == "plugin" else "主仓库外部新 PR"
        summary = _clean_summary(pr.get("body") or "", 100)
        lines = [f"【{tag}】{repo} #{pr['number']}（by @{pr['user']}）", pr["title"]]
        if summary:
            lines.append(f"简介：{summary}")
        lines.append(pr["html_url"])
        where = "插件市场 " if kind == "plugin" else ""
        lines.append(f"（回复「让 mac 看下{where}#{pr['number']} PR」可让电脑上的 Claude 帮你审完私发意见）")
        return "\n".join(lines)

    @staticmethod
    def _fmt_owner_merged(kind: str, repo: str, pr: dict) -> str:
        tag = "插件已上架合并" if kind == "plugin" else "外部 PR 已合并"
        return f"【{tag}】{repo} #{pr['number']}（by @{pr['user']}）：{pr['title']}\n{pr['html_url']}"

    def _summarize_pr(self, kind: str, pr: dict) -> str:
        """为合并播报生成一句话中文介绍：优先用内核模型按标题+正文提炼，不可用或失败时退回正文清洗摘要。"""
        title = (pr.get("title") or "").strip()
        body = (pr.get("body") or "").strip()
        fallback = _clean_summary(body, 75)
        # 插件市场 PR 正文若只有 fuyu-plugin publish 模板元数据，跳过模型猜测，等待 index.v3.json 的真实简介
        if kind == "plugin":
            if not fallback:
                return ""
            if len(fallback) <= 45 and re.search(r"[\u4e00-\u9fff]", fallback):
                return fallback
        kernel = getattr(self.b, "kernel", None)
        complete = getattr(kernel, "complete", None) if kernel is not None else None
        if callable(complete) and (title or body):
            label = "插件市场新上架插件" if kind == "plugin" else "浮屿主仓库 PR"
            src_body = fallback if kind == "plugin" else body[:1200]
            prompt = f"类型：{label}\nPR 标题：{title}\nPR 正文：\n{src_body or '（无正文）'}"
            try:
                raw = str(complete(PR_SUMMARY_SYSTEM, prompt, 120) or "").strip()
                first = next((ln.strip() for ln in raw.splitlines() if ln.strip()), "")
                first = re.sub(r"^(?:简介|说明|摘要)\s*[:：]\s*", "", first).strip("「」\"' ")
                if 4 <= len(first) <= 80:
                    return first
            except Exception as e:
                log.debug("PR #%s 一句话总结生成失败，退回正文摘要：%s", pr.get("number"), e)
        return fallback

    def _enqueue_group(self, kind: str, repo: str, pr: dict, now: float) -> None:
        q = self.state.setdefault("pending_group", [])
        pid = str(pr.get("plugin_id") or _extract_plugin_id(pr.get("body") or "") or "").strip()
        num = int(pr.get("number") or 0)
        key = f"{repo}#{num}" if num else f"{repo}:{pid or pr.get('title')}"
        if any((f"{x['repo']}#{x['number']}" if int(x.get("number") or 0) else f"{x['repo']}:{x.get('plugin_id') or x.get('title')}") == key for x in q):
            return
        title = str(pr.get("title") or "").strip()
        version = str(pr.get("version") or "").strip()
        if kind == "plugin" and not version:
            parsed_name, parsed_ver = _parse_listing_title(title)
            if parsed_ver:
                title, version = parsed_name, parsed_ver
        # 若 index 缓存里已有该插件中文简介，补充给摘要器使用
        body = str(pr.get("body") or "")
        cached_meta = (self.state.get("market_plugins") or {}).get(pid) if pid else None
        if kind == "plugin" and cached_meta and not _clean_summary(body, 40) and cached_meta.get("desc"):
            body = cached_meta["desc"]
            if cached_meta.get("display"):
                title = cached_meta["display"]
        summary = self._summarize_pr(kind, {**pr, "title": title, "body": body})
        q.append({
            "kind": kind, "repo": repo, "number": num, "plugin_id": pid,
            "title": title, "version": version, "user": pr.get("user") or "",
            "official": bool(pr.get("official")), "summary": summary,
            "url": pr.get("html_url") or "", "queued_at": now,
        })

    @staticmethod
    def _render_group_announcement(items: list[dict]) -> str:
        plugins = [x for x in items if x["kind"] == "plugin"]
        mains = [x for x in items if x["kind"] != "plugin"]
        blocks: list[str] = []
        if plugins:
            if len(plugins) == 1:
                p = plugins[0]
                is_official = bool(p.get("official")) or not p.get("user") or (
                    p.get("repo", "").split("/")[0].lower() == str(p.get("user") or "").lower()
                )
                header = ("🎉 浮屿插件市场上新啦！" if is_official
                          else f"🎉 浮屿插件市场上新啦！感谢 @{p['user']} 贡献～")
                meta_parts = []
                if p.get("version"):
                    meta_parts.append(f"v{p['version'].lstrip('v')}")
                if is_official:
                    meta_parts.append("官方插件")
                meta = f"（{' · '.join(meta_parts)}）" if meta_parts else ""
                lines = [header, ""]
                if p.get("summary"):
                    lines.append(f"📌 {p['summary']}")
                lines.append(f"• 插件：{p['title']}{meta}")
                if int(p.get("number") or 0) > 0:
                    lines.append(f"• PR #{p['number']}：{p['url']}")
                elif p.get("url"):
                    lines.append(f"• 链接：{p['url']}")
                lines.extend(["", "在浮屿「设置 → 插件市场」里刷新即可搜索安装～"])
                blocks.append("\n".join(lines))
            else:
                lines = ["🎉 浮屿插件市场上新啦！", ""]
                for idx, p in enumerate(plugins, 1):
                    is_official = bool(p.get("official")) or not p.get("user") or (
                        p.get("repo", "").split("/")[0].lower() == str(p.get("user") or "").lower()
                    )
                    meta_parts = []
                    if p.get("version"):
                        meta_parts.append(f"v{p['version'].lstrip('v')}")
                    meta_parts.append("官方插件" if is_official else f"by @{p['user']}")
                    entry = [f"{idx}. {p['title']}（{' · '.join(meta_parts)}）"]
                    if p.get("summary"):
                        entry.append(f"   📌 {p['summary']}")
                    if int(p.get("number") or 0) > 0:
                        entry.append(f"   PR #{p['number']}：{p['url']}")
                    elif p.get("url"):
                        entry.append(f"   链接：{p['url']}")
                    lines.append("\n".join(entry))
                lines.extend(["", "在浮屿「设置 → 插件市场」里刷新即可搜索安装～"])
                blocks.append("\n".join(lines))
        if mains:
            if len(mains) == 1:
                m = mains[0]
                lines = [f"🎉 感谢社区贡献者 @{m['user']} 为浮屿带来新更新！", ""]
                if m.get("summary"):
                    lines.append(f"📌 {m['summary']}")
                lines.append(f"• PR #{m['number']}：{m['title']}")
                lines.append(f"• 链接：{m['url']}")
                lines.extend(["", "已合入主分支，将在下个版本发布～"])
                blocks.append("\n".join(lines))
            else:
                lines = ["🎉 感谢社区贡献者为浮屿带来新更新！", ""]
                for idx, m in enumerate(mains, 1):
                    entry = [f"{idx}. PR #{m['number']}（by @{m['user']}）"]
                    if m.get("summary"):
                        entry.append(f"   简介：{m['summary']}")
                    entry.append(f"   标题：{m['title']}")
                    entry.append(f"   链接：{m['url']}")
                    lines.append("\n".join(entry))
                lines.extend(["", "已合入主分支，将在下个版本发布～"])
                blocks.append("\n".join(lines))
        return "\n\n".join(blocks)

    def flush_group(self, now: float | None = None) -> int:
        now = now or time.time()
        b = self.b
        night = getattr(b, "night", None)
        offline = bool(night is not None and (getattr(night, "busy", False) or night.active(b, now)))
        if not b.cfg.get("community_notify") or b.paused or getattr(b, "halted", "") or b.in_quiet_hours() or offline:
            return 0
        with self._lock:
            pending = list(self.state.get("pending_group") or [])
            if not pending:
                return 0
            # 丢弃超过 3 天的陈旧条目
            fresh = [x for x in pending if now - float(x.get("queued_at") or 0) <= 3 * 86400]
            if not fresh:
                self.state["pending_group"] = []
                self._save()
                return 0
            text = self._render_group_announcement(fresh)
            chats = self._target_groups()
            if not chats:
                return 0
            self.state["pending_group"] = []
            self._save()

        def go():
            for chat in chats:
                job = b.send(SendJob(chat=chat, text=text, source="control"))
                if job.ok:
                    log.info("社区 PR 播报已发到 %s（%d 条）", b.name_of(chat), len(fresh))
                else:
                    log.warning("社区 PR 播报没发到 %s：%s", b.name_of(chat), job.error)
        threading.Thread(target=go, name="comm-group", daemon=True).start()
        return len(fresh)

    def tick(self, now: float | None = None) -> None:
        now = now or time.time()
        repo = (self.b.cfg.get("plugins_repo") or "").strip()
        if (repo and now >= self._retry_after
                and now - float(self.state.get("plugins_synced_at") or 0) >= SYNC_EVERY):
            try:
                log.info("插件市场：%s", self.sync_plugins(repo, now, flush=False))
            except Exception as e:
                log.warning("插件市场同步失败（%d 分钟后再试）：%s",
                            max(1, int((self._retry_after - now) // 60)), e)
        if (repo and now >= self._retry_after and now >= self._index_retry_after
                and now - float(self.state.get("market_index_synced_at") or 0) >= SYNC_EVERY):
            try:
                log.info("插件市场索引：%s", self.sync_market_index(repo, now, flush=False))
            except Exception as e:
                log.warning("插件市场索引同步失败：%s", e)
        self.flush_group(now)

    def brief(self) -> str:
        repo = self.state.get("plugins_repo") or self.b.cfg.get("plugins_repo") or "未设置"
        ts = self.state.get("plugins_synced_at") or 0
        when = time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "未同步"
        cnt = len(self.state.get("plugins_prs") or {})
        pend = len(self.state.get("pending_group") or [])
        extra = f"，待群播报 {pend} 条" if pend else ""
        err = f"（上次出错：{self.state['last_error']}）" if self.state.get("last_error") else ""
        return f"{repo}：{cnt} 个 PR，同步于 {when}{extra}{err}"
