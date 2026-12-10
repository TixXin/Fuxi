"""反馈自动驾驶（服务器侧）：Mac 上的 scripts/fuxi-autopilot.py 来领活、回写结果，这里存进反馈条目并私聊主人。

分工（设计见 docs/feedback-autopilot.md）：
  Mac   轮询 GET /autopilot 领要分诊 / 主人批准开工的条目，用 agy 分诊、修、开 draft PR；
        每走一步 POST /feedback/N/autopilot 回写（triage / start / pr / stuck）。
  这里  把结果存到条目的 autopilot 字段（fuxi-fb show、/fb N 看得到），按 owner_notify_hours 私聊主人；
        主人用 /做 N、/别做 N 对「先问你」的方案拍板，/autopilot 看状态、暂停、换模式。

模式（设置「自动驾驶」）：off 关；triage 只分诊、私聊报告；pr 规则放行的直接修并出 draft PR；
merge 再对闸门放行的那些开 GitHub 自动合并（CI 全过才合，不绕过检查）；beta 再每天按时自动发 beta。
你 /做 批准的「先问你」那类只出 PR，合并仍要你回「合并」。
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import tempfile
import threading
import time
from collections import Counter
from typing import TYPE_CHECKING

from . import feedback as fb
from .fuyu import _ts as fuyu_ts, tokens as fuyu_tokens

if TYPE_CHECKING:
    from .app import Bridge

log = logging.getLogger("fuxi.autopilot")

MODES = {"off": "关闭", "triage": "只分诊", "pr": "分诊并自动出 PR", "merge": "自动出 PR 并自动合并",
         "beta": "自动合并并自动发 beta"}
FIXING = ("pr", "merge", "beta")     # 这些模式下闸门放行的会自动开工
WATCH_DAYS = 14
CI_FIX_MAX = 2            # 一个 PR 的 CI 最多自动修 / 重跑几轮
REBASE_MAX = 1            # 一个 PR 与 main 冲突最多自动 rebase 几轮
URGENT_BETA_COOLDOWN_SEC = 3 * 3600   # 加急 beta 车次与上一班至少间隔 3 小时
YANK_WINDOW_SEC = 48 * 3600           # 自动 beta 发布后哨兵监控窗口（48 小时）
MODULE_COOLDOWN_SEC = 7 * 86400       # 同一模块 48h 内 2 次重开后冻结自动合并 7 天
CRASH_SIGNAL_RE = re.compile(
    r"(?:闪退|崩溃|白屏|打不开|启动不了|起不来|无法启动|卡死|一打开就退|"
    r"\b(?:crash(?:es|ed|ing)?|won'?t\s+(?:start|open|launch)|blank\s+screen|segfault|panic)\b)",
    re.I,
)
VERDICTS = {"go": "开工", "skip": "跳过", "hold": "要你定", "merge": "合并", "rerun": "重跑", "fix": "修",
            "give_up": "放弃"}
STAGE_WORDS = {"triaged": "分诊完了", "approved": "批准了，等开工", "running": "在修", "pr": "出了 PR，等合并",
               "merged": "已合并，等发版", "released": "已随 beta 发出", "closed": "PR 被关了", "stuck": "没修成",
               "coalesced": "并到别的条目一起修", "handed_off": "已由其他代理接手", "external_done": "已由其他代理修完"}
AUTOPILOT_CLAIMANTS = frozenset({"autopilot", "orca"})


class ConflictError(ValueError):
    """认领或状态冲突（HTTP 409）：条目已被自动驾驶或另一个代理占用/处理。"""

    def __init__(self, msg: str, **extra):
        super().__init__(msg)
        self.extra = extra
DECISIONS = {"auto_fix": "直接修", "propose": "先问你", "needs_info": "要群友补信息", "reply": "回复就行",
             "ignore": "不用处理"}
LEVELS = {"low": "低", "medium": "中", "high": "高"}
SIZES = {"S": "小", "M": "中", "L": "大"}
KINDS = {"bug": "bug", "ux": "体验", "feature": "新功能", "question": "提问", "noise": "无关"}
TRIAGE_DAYS = 3            # 只分诊最近 3 天有动静的，刚打开时不把积压的旧反馈全跑一遍
GH_TRIAGE_DAYS = 7         # 仓库外部 issue：只自动拉取最近 7 天新建/更新的，避免刚开时涌入几百条历史 issue
GH_SKIP_LABELS = frozenset({
    "from-wechat", "wontfix", "invalid", "duplicate", "autopilot-skip", "claude-stuck", "fixed-in-beta",
})
MEDIA_WAIT_SEC = 360       # 群反馈附件还在等高清原图 / 视频时最多暂缓 6 分钟，覆盖 1m/5m 两轮升级且不饿死
MAX_GH_WAKEUPS = 2         # 单个 GitHub Issue 因新评论自动唤醒重跑的上限，防对话死循环
MAX_FB_WAKEUPS = 2         # 单条群反馈因群友补充新描述/截图/回复而自动重分诊的上限
CROSS_DUP_DAYS = 14        # 跨渠道 FB-N ↔ GH-N 同故障自动绑定回看天数
CROSS_DUP_SCORE = 0.62     # 跨渠道标题 / 描述分词 Dice 重合度阈值
CROSS_DUP_CUE_RE = re.compile(r"(?:同一(?:个)?问题|同故障|同源|重复|duplicate)", re.I)


def _extract_cross_dup_target(is_gh: bool, t: dict) -> int:
    dup_raw = str(t.get("duplicate_of") or "")
    pat = r"\bFB-(\d+)\b" if is_gh else r"(?:\bGH-(\d+)\b|#(\d+)\b)"
    m = re.search(pat, dup_raw, re.I)
    if m:
        return int(next(g for g in m.groups() if g))
    blob = f"{t.get('reason') or ''}\n{t.get('summary') or ''}"
    if CROSS_DUP_CUE_RE.search(blob):
        m2 = re.search(pat, blob, re.I)
        if m2:
            return int(next(g for g in m2.groups() if g))
    return 0
STALE_RUN_SEC = 3 * 3600   # 开工 3 小时没回写，当作 Mac 那边断了，可以重新领
TEXT_LIMIT = 600


def _dice_sim(a: str, b: str) -> float:
    ta, tb = fuyu_tokens(a), fuyu_tokens(b)
    if len(ta) < 3 or len(tb) < 3:
        return 0.0
    ca, cb = Counter(ta), Counter(tb)
    return (2.0 * sum((ca & cb).values())) / (len(ta) + len(tb))


def _extract_modules(files: list[str]) -> list[str]:
    mods: list[str] = []
    for raw in files or []:
        f = str(raw or "").strip().replace("\\", "/")
        m = re.match(r"^(src/features/[^/]+|src-tauri/src/[^/.]+|packages/[^/]+)", f)
        if m and m.group(1) not in mods:
            mods.append(m.group(1))
    return mods


def gh_code(number: int) -> str:
    return f"GH-{number}"


BATCH_WAIT = 30 * 60   # 攒卡：最早那件等了这么久就发
AWAIT_SEC = 24 * 3600   # 「做」「按你推荐来」只对应一天内发出的卡
BATCH_MAX = 6          # 攒卡：攒够这么多件就发
BATCH_CARD_ITEMS = 10  # 一张卡最多列几件，多的下一张
FEED_KEEP = 200        # 管理台「最近动态」留多少条
DM_MODES = {"each": "每条都私聊", "batch": "攒成一张", "auto": "多了再攒"}
TRIAGE_CARD_RE = re.compile(r"^🤖 (?:FB|GH)-\d+ 分诊：")
BETA_LATE_SEC = 2 * 3600   # 回群说修好了时离发版超过这么久，就说「之前发的那版里已经修好了」

# 批准开工的来源：桥接批准时记下，开工后也不清（go 一开工就清了，守护进程不能拿它判断批没批过）
APPROVAL_SOURCES = ("owner_command", "decision_agent", "silence_auto_go", "auto_fix_rule")
GO_NOTE = "按分诊推荐的方案做；要取舍的地方选最稳妥、改动最小的，并在提交说明里写清选了什么"
PLUGIN_NOTE = "分诊路线是官方插件：做成浮屿 v3 官方插件，不改主程序"
# 「/做 58 开工」里的「开工」不是补充说明，跟没写一样（12-07 FB-60 存下的说明就是「开工」）
FILLER_NOTE_RE = re.compile(
    r"^(?:开工|开干|开始|做|做吧|干吧|修吧|开工吧|开始吧|好|好的|可以|行|ok|"
    r"按(?:你的?)?推荐(?:的方案|的)?(?:来|做|办)?|按你说的(?:来|做|办)|照推荐(?:的)?(?:来|做)?)[吧呗了啊。！!~～\s]*$",
    re.I,
)

# 「/做 72 和 71」「/做 71 72」「/做 71、72」「/别做 71,72」：开头连着的编号都算
_REF = r"(?:fb-?\d+|gh-?\d+|issue-?\d+|i\d+|#\d+|\d+)"
_REF_END = r"(?=$|\s|[,，、/&+;；。.!！?？]|和|跟|与|及|还有|以及|and\b)"
REF_HEAD_RE = re.compile(_REF + _REF_END, re.I)
REF_STRONG_RE = re.compile(r"\s*(?:[、/&+]|和|跟|与|以及|及|还有|and\b)\s*(" + _REF + ")" + _REF_END, re.I)
REF_WEAK_RE = re.compile(r"(?:\s+|\s*[,，;；]\s*)(" + _REF + ")" + _REF_END, re.I)
REF_TAIL_RE = re.compile(r"(?:(?:\s+|\s*[,，、;；]\s*)" + _REF + r")*\s*", re.I)


def approval_source(ap: dict) -> str:
    """这条怎么批准开工的（APPROVAL_SOURCES 之一，没批是空串）。老条目没记 approved_by 的按留下的痕迹推；
    /别做 了的算没批。守护进程 fuxi-autopilot.py 的 approval_of 和这里同一套规则。"""
    if ap.get("rejected"):
        return ""
    src = ap.get("approved_by") or ""
    if src in APPROVAL_SOURCES:
        return src
    if ap.get("decided_go"):
        return "decision_agent"
    if ap.get("auto_go"):
        return "silence_auto_go"
    if ap.get("go") or ap.get("owner_override_kind") == "go":
        return "owner_command"
    return "auto_fix_rule" if ap.get("gate") == "auto_fix" else ""


def _bj(ts: float) -> str:
    """北京时间 月-日 时:分（容器时区不一定是东八区）。"""
    return time.strftime("%m-%d %H:%M", time.gmtime(float(ts) + 8 * 3600))


NET_ERR = re.compile(r"unable to access|SSL_ERROR|SSL_connect|Could not resolve host|Connection (?:reset|refused|timed out)|"
                     r"Remote end closed|Operation timed out|TLS handshake|early EOF|RPC failed", re.I)


def plain_reason(reason) -> str:
    """Mac 回报的出错原因 → 给主人看的人话：网络错误不贴原文，去掉 JSON 和多余空白。
    复盘时卡片里直接贴了「LibreSSL SSL_connect: SSL_ERROR_SYSCALL…」和 agy 的 JSON。"""
    t = str(reason or "")
    if NET_ERR.search(t):
        head = t.split("：", 1)[0] if "：" in t[:40] else ""
        return (head + "：" if head and not NET_ERR.search(head) else "") + "连不上 GitHub（网络抖动），不是代码的问题"
    t = re.sub(r"\{[^{}]{40,}\}", "（详情见管理台）", t)
    t = re.sub(r"`([^`]*)`", r"\1", t)
    return re.sub(r"\s+", " ", t).strip()


def item_code(it: dict) -> str:
    if it.get("source") == "github":
        return gh_code(int(it["id"]))
    return fb.fb_code(int(it["id"]))


def item_cmd_ref(it: dict) -> str:
    return f"#{it['id']}" if it.get("source") == "github" else str(it["id"])


def _dur(sec: int) -> str:
    if sec % 3600 == 0:
        return f"{sec // 3600} 小时"
    if sec % 60 == 0:
        return f"{sec // 60} 分钟"
    return f"{sec} 秒"


def _clip(v, n: int = TEXT_LIMIT) -> str:
    s = str(v or "").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _clean_triage(t: dict) -> dict:
    """只留已知字段、截断长文本：模型输出要进私聊和 /state，不能原样信任。"""
    out: dict = {}
    for k in ("kind", "decision", "risk", "effort", "verifiable", "severity", "route"):
        if t.get(k) is not None:
            out[k] = _clip(t[k], 40)
    for k in ("valid", "product_call"):
        if k in t:
            out[k] = bool(t[k])
    try:
        out["confidence"] = max(0.0, min(1.0, float(t.get("confidence") or 0)))
    except (TypeError, ValueError):
        out["confidence"] = 0.0
    for k in ("summary", "reason", "root_cause", "duplicate_of", "fixed_in", "reply_draft", "question",
              "title_en", "release_note", "release_note_en"):
        if t.get(k):
            out[k] = _clip(t[k])
    for k in ("files", "plan", "checks"):
        v = t.get(k)
        if isinstance(v, list):
            out[k] = [_clip(x, 200) for x in v[:10] if str(x or "").strip()]
    return out


class Autopilot:
    def __init__(self, bridge: "Bridge", path: str):
        self.b = bridge
        self.path = path
        self._lock = threading.RLock()   # 记事件时整段拿着锁，里面还会记动态、攒卡
        self._sending: set[str] = set()
        self.sync_send = False     # 测试里同步发
        self.meta = self._load()

    # ---- 状态 ----
    def _load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_meta(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.meta, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("保存自动驾驶状态失败：%s", e)

    def mode(self) -> str:
        m = self.b.cfg.get("autopilot_mode")
        return m if m in MODES else "off"

    @staticmethod
    def ap(it: dict) -> dict:
        return it.get("autopilot") or {}

    def _set(self, it: dict, **kw) -> dict:
        ap = dict(self.ap(it))
        ap.update(kw)
        if it.get("source") == "github":
            self._set_gh(int(it["id"]), ap)
            it["autopilot"] = ap
            return ap
        self.b.feedback.set_fields(it, autopilot=ap)
        return ap

    def _gh_map(self) -> dict[str, dict]:
        m = self.meta.setdefault("gh_issues", {})
        if not isinstance(m, dict):
            m = {}
            self.meta["gh_issues"] = m
        return m

    def _set_gh(self, num: int, ap: dict) -> dict:
        self._gh_map()[str(num)] = ap
        self._save_meta()
        return ap

    def _gh_issue_raw(self, num: int) -> dict | None:
        fuyu = getattr(self.b, "fuyu", None)
        issues = getattr(fuyu, "issues", None)
        if isinstance(issues, dict):
            return issues.get(num)
        return None

    def _gh_item_view(self, num: int, raw: dict | None = None) -> dict:
        raw = raw if raw is not None else self._gh_issue_raw(num)
        ap = dict(self._gh_map().get(str(num)) or {})
        title = (raw.get("title") if raw else "") or ap.get("title") or f"Issue #{num}"
        url = (raw.get("html_url") if raw else "") or ap.get("url") or ""
        return {
            "source": "github",
            "id": num,
            "code": gh_code(num),
            "issue": num,
            "title": title,
            "detail": (raw.get("body") if raw else "") or "",
            "labels": list(raw.get("labels") or []) if raw else [],
            "author": (raw.get("user") if raw else "") or ap.get("author") or "",
            "html_url": url,
            "created_at": (raw.get("created_at") if raw else "") or "",
            "updated_at": (raw.get("updated_at") if raw else "") or "",
            "comments": int(raw.get("comments") or 0) if raw else int(ap.get("triaged_comments") or 0),
            "status": "new" if (not raw or raw.get("state") == "open") else "fixed",
            "count": 1,
            "quotes": [],
            "media": [],
            "autopilot": ap,
        }

    def get_gh(self, num: int) -> dict | None:
        raw = self._gh_issue_raw(num)
        if raw is None and str(num) not in self._gh_map():
            return None
        return self._gh_item_view(num, raw)

    def repo(self) -> str:
        return self.b.cfg.get("knowledge_repo") or getattr(getattr(self.b, "fuyu", None), "repo", "") or "TixXin/Fuyu"

    def _bind_matching_fb(self, gh_num: int, raw: dict, now: float) -> bool:
        """新外部 GitHub Issue 与近 14 天未绑定 Issue 的群反馈高度重合时，自动合并绑定，只跑一次修复、双端通知。"""
        gh_title = str(raw.get("title") or "").strip()
        gh_full = f"{gh_title} {(raw.get('body') or '')[:300]}"
        best_score = 0.0
        best_it = None
        for it in self.b.feedback.items:
            if it.get("issue") or it.get("category") == "question" or it.get("status") not in ("new", "known", "in_progress"):
                continue
            if float(it.get("last_seen") or 0) < now - CROSS_DUP_DAYS * 86400:
                continue
            if self.ap(it).get("stage") in ("running", "pr", "merged", "released"):
                continue
            fb_title = str(it.get("title") or "").strip()
            t_sim = _dice_sim(fb_title, gh_title)
            f_sim = _dice_sim(f"{fb_title} {it.get('detail') or ''}", gh_full)
            score = max(t_sim, f_sim if t_sim >= 0.5 else 0.0)
            if score >= CROSS_DUP_SCORE and score > best_score:
                best_score, best_it = score, it
        if best_it is None:
            return False
        self.b.feedback.set_fields(best_it, issue=gh_num)
        log.info("跨渠道去重：%s 自动绑定同故障 GH-%d（重合度 %.2f）", fb.fb_code(best_it["id"]), gh_num, best_score)
        return True

    def _gh_eligible_items(self, now: float) -> list[dict]:
        """仓库缓存里符合自动驾驶条件的外部 GitHub issue（排除仓库主人自己提的、微信群已建单的、已有 PR 的、带跳过标签的）。"""
        if not self.b.cfg.get("autopilot_github_issues"):
            return []
        fuyu = getattr(self.b, "fuyu", None)
        issues = getattr(fuyu, "issues", None)
        if not isinstance(issues, dict) or not issues:
            return []
        linked = {int(it["issue"]) for it in self.b.feedback.items if it.get("issue")}
        tracked = self._gh_map()
        fixes_for = getattr(fuyu, "fixes_for", None)
        owner = self.repo().split("/")[0].lower()
        out: list[dict] = []
        for num in sorted(issues, reverse=True):
            raw = issues[num]
            if not isinstance(raw, dict) or num in linked:
                continue
            ap = tracked.get(str(num)) or {}
            labels = {str(lb).lower() for lb in raw.get("labels") or []}
            # 发 beta 后 issue 直接关（留言写明随哪个测试版发出）：关着的也要接新评论（「还是不行」重开再查）；
            # 守护进程刚重开、缓存还没同步成 open 的也照接
            allow_beta_followup = (
                bool(ap) and ap.get("stage") == "released" and "fixed-in-beta" in labels
                and not ((labels - {"fixed-in-beta"}) & GH_SKIP_LABELS)
            )
            if raw.get("state") != "open" and not (allow_beta_followup or ap.get("stage") == "reopened"):
                # 已跟踪且在 watch/merged 中的仍保留视图给 queue 的 watch/merged 用；不新领活
                continue
            user = str(raw.get("user") or "")
            if user.endswith("[bot]") or (owner and user.lower() == owner):
                continue
            if (labels & GH_SKIP_LABELS) and not allow_beta_followup:
                continue
            if not ap:
                ts = max(fuyu_ts(raw.get("updated_at")), fuyu_ts(raw.get("created_at")))
                if ts and ts < now - GH_TRIAGE_DAYS * 86400:
                    continue
                if callable(fixes_for):
                    try:
                        if any(p.get("state") == "open" or p.get("merged_at") for p in fixes_for(num)):
                            continue
                    except Exception:
                        pass
                if self._bind_matching_fb(num, raw, now):
                    linked.add(num)
                    continue
            out.append(self._gh_item_view(num, raw))
        return out

    def _all_gh_views(self) -> list[dict]:
        seen: set[int] = set()
        out: list[dict] = []
        for k in list(self._gh_map()):
            if str(k).isdigit():
                num = int(k)
                seen.add(num)
                out.append(self._gh_item_view(num))
        return out

    def started_today(self, now: float | None = None) -> int:
        day = time.strftime("%Y-%m-%d", time.localtime(now or time.time()))
        fb_cnt = sum(1 for it in self.b.feedback.items
                     if self.ap(it).get("started_at")
                     and time.strftime("%Y-%m-%d", time.localtime(self.ap(it)["started_at"])) == day)
        gh_cnt = sum(1 for ap in self._gh_map().values()
                     if isinstance(ap, dict) and ap.get("started_at")
                     and time.strftime("%Y-%m-%d", time.localtime(ap["started_at"])) == day)
        return fb_cnt + gh_cnt

    def gh_author_active_today(self, author: str, exclude_id: int = 0, now: float | None = None) -> int:
        """统计同一外部 GitHub 账号今日已自动开工或已排入自动开工的条目数，防单账号刷爆配额。"""
        who = (author or "").strip().lower()
        if not who:
            return 0
        now = now or time.time()
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        cnt = 0
        for k, ap in self._gh_map().items():
            if not isinstance(ap, dict) or (str(k).isdigit() and int(k) == exclude_id):
                continue
            raw = self._gh_issue_raw(int(k)) if str(k).isdigit() else None
            ap_author = str(ap.get("author") or (raw.get("user") if raw else "") or "").strip().lower()
            if ap_author != who:
                continue
            if ap.get("started_at") and time.strftime("%Y-%m-%d", time.localtime(ap["started_at"])) == day:
                cnt += 1
            elif ap.get("rejected") or ap.get("author_capped"):
                continue
            elif ap.get("stage") == "approved" or (
                ap.get("stage") == "triaged" and ap.get("gate") == "auto_fix"
                and ap.get("triaged_at") and time.strftime("%Y-%m-%d", time.localtime(ap["triaged_at"])) == day
            ):
                cnt += 1
        return cnt

    # ---- Mac 领活 ----
    def _media_upgrading(self, it: dict, now: float) -> bool:
        """群反馈附件仍在等微信高清原图 / 完整视频（且距首次出现不足 6 分钟）时暂缓一轮分诊。"""
        imgs = it.get("images") or []
        if not imgs:
            return False
        pend = self.b.feedback.meta.get("media_pending") or {}
        if not pend or now - float(it.get("first_seen") or now) >= MEDIA_WAIT_SEC:
            return False
        return any(f in pend for f in imgs)

    # ---- 与其他代理认领的互斥 ----
    def _linked_fb_for_gh(self, gh_num: int, ap: dict | None = None) -> list[dict]:
        out: list[dict] = []
        seen: set[int] = set()
        peer_fb = int((ap or {}).get("peer_fb") or 0)
        if peer_fb > 0:
            hit = self.b.feedback.get(peer_fb)
            if hit:
                out.append(hit)
                seen.add(int(hit["id"]))
        for f in self.b.feedback.items:
            if int(f.get("issue") or 0) == int(gh_num) and int(f["id"]) not in seen:
                out.append(f)
                seen.add(int(f["id"]))
        return out

    def _external_claimer(self, it: dict) -> str:
        """条目（或同源群反馈）正被自动驾驶/Orca 以外的代理认领时，返回认领者标识，否则空串。"""
        ap = self.ap(it)
        if it.get("source") == "github":
            if ap.get("hands_off") and ap.get("external_claimed_by"):
                return str(ap["external_claimed_by"])
            for f in self._linked_fb_for_gh(int(it["id"]), ap):
                who = self._external_claimer(f)
                if who:
                    return who
            return ""
        if it.get("status") == "in_progress":
            who = str(it.get("claimed_by") or "").strip()
            if who and who.lower() not in AUTOPILOT_CLAIMANTS:
                return who
        return ""

    def _externally_resolved(self, it: dict) -> bool:
        ap = self.ap(it)
        if ap.get("stage") == "external_done":
            return True
        if it.get("source") == "github":
            return any(f.get("status") in ("fixed", "answered", "ignored") for f in self._linked_fb_for_gh(int(it["id"]), ap))
        return it.get("status") in ("fixed", "answered", "ignored")

    def _can_reset_fb_status(self, it: dict) -> bool:
        """自动驾驶回退状态时，只有确实还是自己占着 in_progress 才允许改回 new/known，绝不覆盖外部代理的认领或结单。"""
        if it.get("status") != "in_progress":
            return False
        who = str(it.get("claimed_by") or "").strip().lower()
        return not who or who in AUTOPILOT_CLAIMANTS

    def _linked_gh_nums(self, it: dict) -> list[int]:
        nums: list[int] = []
        ap = self.ap(it)
        for raw in (it.get("issue"), ap.get("issue"), ap.get("peer_gh")):
            if str(raw or "").isdigit() and int(raw) > 0 and int(raw) not in nums:
                nums.append(int(raw))
        return nums

    def claim_conflict(self, iid: int, by: str, now: float | None = None) -> tuple[str, dict]:
        """外部代理调用 /feedback/<id>/claim 前做互斥检查：返回 (冲突提示, 结构化详情)；无冲突返回 ("", {})。"""
        now = now or time.time()
        it = self.b.feedback.get(iid)
        if not it:
            return "", {}
        ap = self.ap(it)
        code = fb.fb_code(iid)
        want = (by or "").strip().lower()
        st = it.get("status") or ""
        ap_stage = ap.get("stage") or ""
        if st == "fixed" or ap_stage in ("merged", "released", "external_done"):
            pr = it.get("agent_pr") or ap.get("pr")
            pr_txt = f"（PR #{pr}）" if pr else ""
            return f"{code} 已处理完成{pr_txt}，无需重复认领；如确需重新接管请加 --force。", {
                "conflict": True, "owner": it.get("claimed_by") or "done", "stage": ap_stage or st, "pr": pr,
            }
        if ap_stage == "running":
            started = float(ap.get("started_at") or 0)
            if not started or now - started <= STALE_RUN_SEC:
                owner = "orca" if self.is_orca(ap) else "autopilot"
                br = f"（分支 {ap['branch']}）" if ap.get("branch") else ""
                who_zh = "Orca 代理" if owner == "orca" else "浮汐自动驾驶"
                return f"{code} 正由{who_zh}修复中{br}，请勿重复认领；若确认要强行接管请加 --force。", {
                    "conflict": True, "owner": owner, "stage": "running", "branch": ap.get("branch") or "",
                }
        if ap_stage == "pr" and ap.get("pr") and not ap.get("hands_off"):
            pr = ap["pr"]
            url = f" {ap['pr_url']}" if ap.get("pr_url") else ""
            return f"{code} 自动驾驶已开 PR #{pr}{url}，请先查看该 PR；若确认要接管另修请加 --force。", {
                "conflict": True, "owner": "autopilot", "stage": "pr", "pr": pr, "pr_url": ap.get("pr_url") or "",
            }
        if st == "in_progress":
            cur_by = str(it.get("claimed_by") or "").strip()
            if cur_by and cur_by.lower() != want and cur_by.lower() not in AUTOPILOT_CLAIMANTS:
                br = f"（分支 {it['claimed_branch']}）" if it.get("claimed_branch") else ""
                return f"{code} 已被 {cur_by} 认领处理中{br}；若确认要接管请加 --force。", {
                    "conflict": True, "owner": cur_by, "stage": "in_progress", "branch": it.get("claimed_branch") or "",
                }
        return "", {}

    def on_external_claim(self, iid: int, by: str, branch: str = "", note: str = "",
                          now: float | None = None) -> None:
        """外部代理成功认领后，立刻让自动驾驶（含关联的 GH-N）让路：清掉待开工/待合/待补发卡片，并标记 hands_off。"""
        now = now or time.time()
        it = self.b.feedback.get(iid)
        if not it:
            return
        who = _clip(by or "local-agent", 60)
        with self._lock:
            ap = self.ap(it)
            cur_stage = ap.get("stage") or ""
            patch: dict = {
                "go": False, "auto_go": False, "decided_go": False, "merge_go": False,
                "ci_fix_due": False, "rebase_due": False, "retry_after": None,
                "silence_merge": False, "outbox": [],
                "hands_off": now, "hands_off_by": who,
                "external_claimed_by": who, "external_claimed_at": now,
            }
            if cur_stage == "pr":
                patch["merge_hold"] = True
                if ap.get("auto_merge"):
                    patch["disable_auto_merge"] = True
            elif cur_stage not in ("merged", "released"):
                patch["stage"] = "handed_off"
            self._set(it, **patch)
            for gh_num in self._linked_gh_nums(it):
                if str(gh_num) not in self._gh_map():
                    continue
                gh_it = self._gh_item_view(gh_num)
                gh_ap = self.ap(gh_it)
                gh_patch = dict(patch)
                if gh_ap.get("stage") == "pr":
                    gh_patch.pop("stage", None)
                    gh_patch["merge_hold"] = True
                    if gh_ap.get("auto_merge"):
                        gh_patch["disable_auto_merge"] = True
                elif gh_ap.get("stage") in ("merged", "released"):
                    continue
                else:
                    gh_patch["stage"] = "handed_off"
                self._set(gh_it, **gh_patch)

    def on_external_done(self, iid: int, pr: int | None = None, issue: int | None = None, note: str = "",
                         now: float | None = None) -> None:
        """外部代理结单后，终止自动驾驶对该条（及同源 GH-N）的后续排期、自动合并与卡片催办。"""
        now = now or time.time()
        it = self.b.feedback.get(iid)
        if not it:
            return
        with self._lock:
            ap = self.ap(it)
            if ap.get("stage") not in ("merged", "released"):
                patch: dict = {
                    "go": False, "auto_go": False, "decided_go": False, "merge_go": False,
                    "ci_fix_due": False, "rebase_due": False, "retry_after": None,
                    "silence_merge": False, "merge_hold": True, "outbox": [],
                    "hands_off": now, "stage": "external_done", "external_done_at": now,
                }
                if pr:
                    patch["external_pr"] = int(pr)
                if ap.get("stage") == "pr" and ap.get("pr") and (not pr or int(ap["pr"]) != int(pr)):
                    patch["superseded_pr"] = ap["pr"]
                    if ap.get("auto_merge"):
                        patch["disable_auto_merge"] = True
                self._set(it, **patch)
            gh_nums = self._linked_gh_nums(it)
            if issue and int(issue) not in gh_nums:
                gh_nums.append(int(issue))
            for gh_num in gh_nums:
                if str(gh_num) not in self._gh_map():
                    continue
                gh_it = self._gh_item_view(gh_num)
                gh_ap = self.ap(gh_it)
                if gh_ap.get("stage") in ("merged", "released"):
                    continue
                gh_patch: dict = {
                    "go": False, "auto_go": False, "decided_go": False, "merge_go": False,
                    "ci_fix_due": False, "rebase_due": False, "retry_after": None,
                    "silence_merge": False, "merge_hold": True, "outbox": [],
                    "hands_off": now, "stage": "external_done", "external_done_at": now,
                }
                if pr:
                    gh_patch["external_pr"] = int(pr)
                if gh_ap.get("stage") == "pr" and gh_ap.get("pr") and (not pr or int(gh_ap["pr"]) != int(pr)):
                    gh_patch["superseded_pr"] = gh_ap["pr"]
                    if gh_ap.get("auto_merge"):
                        gh_patch["disable_auto_merge"] = True
                self._set(gh_it, **gh_patch)

    def on_external_release(self, iid: int, now: float | None = None) -> None:
        """外部代理主动释放认领后，解除自动驾驶让路标记。"""
        it = self.b.feedback.get(iid)
        if not it:
            return
        with self._lock:
            def _clear(target: dict) -> None:
                ap = self.ap(target)
                if not ap:
                    return
                patch: dict = {"hands_off": None, "hands_off_by": None,
                               "external_claimed_by": None, "external_claimed_at": None}
                if ap.get("stage") == "handed_off":
                    patch["stage"] = "triaged" if ap.get("triaged_at") else None
                self._set(target, **patch)
            _clear(it)
            for gh_num in self._linked_gh_nums(it):
                if str(gh_num) in self._gh_map():
                    _clear(self._gh_item_view(gh_num))

    @staticmethod
    def _fb_has_new_evidence(it: dict, ap: dict) -> bool:
        """群反馈上次分诊之后是否收到了新的群友补充（新消息、原话更新或新附件）。"""
        done_at = float(ap.get("triaged_at") or 0)
        if not done_at:
            return False
        seen_base = max(done_at, float(ap.get("triaged_last_seen") or 0))
        if float(it.get("last_seen") or 0) > seen_base:
            return True
        if "triaged_count" in ap and int(it.get("count") or 0) > int(ap.get("triaged_count") or 0):
            return True
        if "triaged_media" in ap and len(it.get("images") or []) > int(ap.get("triaged_media") or 0):
            return True
        if "triaged_quotes" in ap and len(it.get("quotes") or []) > int(ap.get("triaged_quotes") or 0):
            return True
        return False

    def _needs_triage(self, it: dict, now: float) -> bool:
        if self._external_claimer(it) or self._externally_resolved(it):
            return False
        ap = self.ap(it)
        if ap.get("hands_off") or ap.get("stage") in ("handed_off", "external_done"):
            return False
        if it.get("source") == "github":
            if ap.get("stage") == "running" or ap.get("rejected"):
                return False
            if not ap.get("triaged_at"):
                return True
            if ap.get("stage") == "reopened" and (ap.get("reopened_at") or 0) > (ap.get("triaged_at") or 0):
                return True
            if (ap.get("stage") == "triaged" and ap.get("gate") == "needs_info"
                    and int(ap.get("wakeup_count") or 0) < MAX_GH_WAKEUPS
                    and int(it.get("comments") or 0) > int(ap.get("triaged_comments") or 0)):
                return True
            return False
        if it.get("status") not in ("new", "reopened") or it.get("category") == "question":
            return False
        if self.b.cfg.get("intake_enabled") and self.b.cfg.get("feedback_groups"):
            return False   # 群反馈已交由 Mac Orca 专属 agy 会话静默 5 分钟后深度整理建单，自动驾驶不抢跑分诊
        if it.get("last_seen", 0) < now - TRIAGE_DAYS * 86400:
            return False
        if ap.get("stage") == "running":
            return False
        if self._media_upgrading(it, now):
            return False
        done_at = float(ap.get("triaged_at") or 0)
        if not done_at:
            # 群友常分多条发细节/链接/录屏（12-08 FB-91）：首次分诊等静默 settle 秒后再发车，最长不超过 2 倍防饿死
            settle = int(self.b.cfg.get("autopilot_triage_settle_sec") or 0)
            last_seen = float(it.get("last_seen") or 0)
            first_seen = float(it.get("first_seen") or last_seen)
            if (settle > 0 and not ap.get("approved_at") and last_seen > 0
                    and 0 <= now - last_seen < settle and now - first_seen < settle * 2):
                return False
            return True
        if it.get("status") == "reopened" and float(it.get("reopened_at") or 0) > done_at:
            return True
        if (ap.get("stage") == "triaged"
                and not ap.get("approved_at") and not ap.get("rejected") and not ap.get("owner_override")
                and int(ap.get("wakeup_count") or 0) < MAX_FB_WAKEUPS
                and (ap.get("gate") == "needs_info" or ap.get("decided") == "hold"
                     or (ap.get("triage") or {}).get("valid") is False)
                and self._fb_has_new_evidence(it, ap)):
            return True
        return False

    def _needs_gh_followup(self, it: dict) -> bool:
        """已发 beta（带 fixed-in-beta，发版时已关闭）的 GitHub Issue 收到新评论时，排入跟进核验。"""
        if it.get("source") != "github":
            return False
        ap = self.ap(it)
        if ap.get("stage") != "released" or int(ap.get("wakeup_count") or 0) >= MAX_GH_WAKEUPS:
            return False
        baseline = ap.get("beta_checked_comments")
        if baseline is None:
            baseline = ap.get("released_comments", 0)
        return int(it.get("comments") or 0) > int(baseline or 0)

    def health_metrics(self, now: float | None = None) -> dict:
        """Slop Meter 健康度面板与模块 7 天冷却熔断计算。"""
        now = now or time.time()
        items = self._all_items()
        pr_items = [
            it for it in items
            if self.ap(it).get("pr") and float(self.ap(it).get("finished_at") or 0) > now - 7 * 86400
        ]
        pr_total = len(pr_items)
        ci_first = sum(1 for it in pr_items if int(self.ap(it).get("ci_rounds") or 0) == 0)
        ci_rate = (ci_first / pr_total) if pr_total else 1.0

        released_recent = [
            it for it in items
            if float(self.ap(it).get("released_at") or 0) > now - 7 * 86400
        ]
        slop_items = []
        for it in items:
            ap = self.ap(it)
            rel_at = float(ap.get("released_at") or ap.get("merged_at") or 0)
            reop_at = float(ap.get("reopened_at") or it.get("reopened_at") or 0)
            if rel_at > now - 7 * 86400 and reop_at > rel_at and (reop_at - rel_at) <= YANK_WINDOW_SEC:
                slop_items.append(it)
            elif ap.get("stage") == "closed" and not ap.get("resolved_by_reporter") and float(ap.get("closed_at") or 0) > now - 7 * 86400:
                slop_items.append(it)
        denom = max(len(released_recent), len(slop_items), 1) if (released_recent or slop_items) else 0
        slop_rate = (len(slop_items) / denom) if denom else 0.0

        # 模块级熔断：过去 7 天内，同一模块若有 >= 2 条不同条目在发布/合入后被 reopened（且距离最近一次 <= 7 天），冻结该模块自动合并
        mod_reopens: dict[str, list[float]] = {}
        for it in items:
            ap = self.ap(it)
            reop_at = float(ap.get("reopened_at") or it.get("reopened_at") or 0)
            if reop_at <= now - MODULE_COOLDOWN_SEC or not ap.get("pr"):
                continue
            files = (ap.get("triage") or {}).get("files") or []
            for mod in _extract_modules(files):
                mod_reopens.setdefault(mod, []).append(reop_at)
        cooled: list[str] = []
        for mod, times in sorted(mod_reopens.items()):
            times_sorted = sorted(times)
            if len(times_sorted) >= 2 and any(times_sorted[i] - times_sorted[i - 1] <= YANK_WINDOW_SEC for i in range(1, len(times_sorted))):
                cooled.append(mod)
        prs_24h = sum(1 for it in items if self.ap(it).get("pr") and float(self.ap(it).get("finished_at") or 0) > now - 86400)
        merged_24h = sum(1 for it in items if self.ap(it).get("stage") in ("merged", "released") and float(self.ap(it).get("merged_at") or self.ap(it).get("released_at") or 0) > now - 86400)
        timed_prs = [self.ap(it).get("metrics") for it in pr_items if isinstance(self.ap(it).get("metrics"), dict) and int((self.ap(it).get("metrics") or {}).get("total_sec") or 0) > 0]
        avg_cycle_min = round(sum(float(m["total_sec"]) for m in timed_prs) / 60.0 / len(timed_prs), 1) if timed_prs else 0.0
        avg_rounds = round(sum(int(m.get("rounds") or 0) for m in timed_prs) / len(timed_prs), 1) if timed_prs else 0.0
        ci_rerun_only = sum(1 for it in pr_items if int(self.ap(it).get("ci_rounds") or 0) > 0
                            and int(self.ap(it).get("ci_reruns") or 0) > 0 and not int(self.ap(it).get("ci_fixes") or 0))
        ci_code_fix = sum(1 for it in pr_items if int(self.ap(it).get("ci_fixes") or 0) > 0)
        decided = [it for it in items if float(self.ap(it).get("triaged_at") or 0) > now - 7 * 86400]
        overrides = sum(1 for it in decided if float(self.ap(it).get("owner_override") or 0) > now - 7 * 86400)
        conf = {}
        try:
            conf = self.b.feedback.confirm_stats(days=30, now=now)
        except Exception:
            pass
        return {
            "ci_rerun_only_7d": ci_rerun_only,
            "ci_code_fix_7d": ci_code_fix,
            "triaged_7d": len(decided),
            "owner_override_7d": overrides,
            "owner_override_rate_7d": round(overrides / len(decided), 3) if decided else 0.0,
            "confirm_asked_30d": int(conf.get("asked") or 0),
            "confirm_rate_30d": conf.get("rate"),
            "pr_total_7d": pr_total,
            "prs_24h": prs_24h,
            "merged_24h": merged_24h,
            "avg_cycle_min_7d": avg_cycle_min,
            "avg_rounds_7d": avg_rounds,
            "ci_first_pass_rate_7d": round(ci_rate, 3),
            "released_total_7d": len(released_recent),
            "slop_count_7d": len(slop_items),
            "slop_rate_7d": round(slop_rate, 3),
            "cooled_modules": cooled,
        }

    def orca_on(self) -> bool:
        """「交给 Orca」路由开着没（设置 autopilot_orca，默认开）。"""
        return bool(self.b.cfg.get("autopilot_orca"))

    @staticmethod
    def is_orca(ap: dict) -> bool:
        return (ap or {}).get("impl_route") == "orca"

    def _wants_work(self, it: dict, now: float) -> bool:
        ap = self.ap(it)
        if it.get("status") in ("ignored", "fixed", "answered") or ap.get("rejected"):
            return False
        if self._external_claimer(it) or self._externally_resolved(it) or ap.get("hands_off"):
            return False
        # 交给 Orca 的：开工、等 PR 都走 queue 里的 orca 段，不进 agy 的 work；
        # 还没交出去时路由被关了，就按普通的 /做 走 agy
        if self.is_orca(ap) and (ap.get("stage") == "running" or (ap.get("stage") == "approved" and self.orca_on())):
            return False
        if ap.get("stage") not in ("running", "pr") and self._dup_busy(it):
            return False
        if ap.get("stage") == "running":
            return now - (ap.get("started_at") or 0) > STALE_RUN_SEC
        if ap.get("stage") == "pr":
            fixing = ap.get("ci_fixing")
            rebasing = ap.get("rebasing")
            return bool(
                ap.get("ci_fix_due")
                or (fixing and now - fixing > STALE_RUN_SEC)
                or ap.get("rebase_due")
                or (rebasing and now - rebasing > STALE_RUN_SEC)
            )
        if ap.get("stage") in ("stuck", "merged", "closed", "released", "coalesced", "handed_off", "external_done"):
            return False
        if float(ap.get("retry_after") or 0) > now:
            return False
        if ap.get("go"):
            return True
        return self.mode() in FIXING and ap.get("gate") == "auto_fix" and it.get("status") in ("new", "known", "reopened")

    def _reconcile_external_resolved(self, now: float) -> None:
        """外部已结单（status=fixed / 关联 issue 已由其他 PR 关闭）但 autopilot 还停在 approved/running/pr 时，
        自动收口成 external_done，避免列表残留「自动:待开工」（12-08 FB-71）或继续给废弃 PR 跑冲突消解（FB-82/FB-87）。"""
        f = self.b.feedback
        fuyu = getattr(self.b, "fuyu", None)
        issues = getattr(fuyu, "issues", None) or {}
        changed = False
        for it in f.items:
            ap = it.get("autopilot")
            if not isinstance(ap, dict):
                continue
            st = ap.get("stage") or ""
            if st not in ("triaged", "approved", "running", "pr"):
                continue
            resolved = it.get("status") in ("fixed", "answered", "ignored")
            if not resolved and it.get("issue"):
                iss = issues.get(int(it["issue"]))
                if iss and iss.get("state") == "closed":
                    resolved = st != "pr" or (
                        bool(it.get("agent_pr")) and int(it.get("agent_pr") or 0) != int(ap.get("pr") or 0)
                    )
            if not resolved:
                continue
            if st == "pr" and ap.get("pr"):
                ap["disable_auto_merge"] = True
                ap["merge_hold"] = True
                ap.pop("conflict_at", None)
                ap.pop("ci_fixing", None)
                ap.pop("rebasing", None)
            ap["stage"] = "external_done"
            ap["go"] = False
            ap["auto_go"] = False
            ap.pop("started_at", None)
            ap["external_done_at"] = ap.get("external_done_at") or now
            changed = True
        if changed:
            f._save()

    def queue(self, now: float | None = None) -> dict:
        from .handlers import _feedback_row
        now = now or time.time()
        self._reconcile_external_resolved(now)
        mode = self.mode()
        f = self.b.feedback
        try:
            self.resend_pending(now)
            self.auto_go(now)
            self.silence_merge(now)
        except Exception as e:
            log.warning("自动驾驶补发私聊 / 自动开工失败：%s", e)
        triage, work, gh_followup = [], [], []
        gh_eligible = self._gh_eligible_items(now) if mode != "off" else []
        if mode != "off":
            triage = [(_feedback_row(f, it, quote_limit=12) | {"source": "feedback"})
                      for it in f.items if self._needs_triage(it, now)]
            triage += [it for it in gh_eligible if self._needs_triage(it, now)]
            work = [(_feedback_row(f, it, quote_limit=12) | {"source": "feedback"})
                    for it in f.items if self._wants_work(it, now)]
            work += [it for it in gh_eligible if self._wants_work(it, now)]
            gh_followup = [it for it in gh_eligible if self._needs_gh_followup(it)]
        cap = int(self.b.cfg.get("autopilot_daily_cap") or 0)
        watch: list[dict] = []
        for it in f.items:
            ap = self.ap(it)
            if (ap.get("stage") == "pr" or (ap.get("stage") == "external_done" and ap.get("disable_auto_merge"))) \
                    and ap.get("pr") and (ap.get("finished_at") or 0) > now - WATCH_DAYS * 86400:
                row = {"id": it["id"], "pr": ap["pr"], "auto_merge": bool(ap.get("auto_merge")),
                       "ci_failed": bool(ap.get("ci_failed_at")), "merge_go": bool(ap.get("merge_go"))}
                if ap.get("reviewed_sha"):
                    row["reviewed_sha"] = ap["reviewed_sha"]
                if ap.get("disable_auto_merge"):
                    row["disable_auto_merge"] = True
                if ap.get("merge_hold") or ap.get("rejected") or ap.get("hands_off"):
                    row["merge_hold"] = True
                if ap.get("conflict_at"):
                    row["conflict_pending"] = True
                watch.append(row)
        for it in self._all_gh_views():
            ap = self.ap(it)
            if (ap.get("stage") == "pr" or (ap.get("stage") == "external_done" and ap.get("disable_auto_merge"))) \
                    and ap.get("pr") and (ap.get("finished_at") or 0) > now - WATCH_DAYS * 86400:
                row = {"source": "github", "id": it["id"], "pr": ap["pr"], "auto_merge": bool(ap.get("auto_merge")),
                       "ci_failed": bool(ap.get("ci_failed_at")), "merge_go": bool(ap.get("merge_go"))}
                if ap.get("reviewed_sha"):
                    row["reviewed_sha"] = ap["reviewed_sha"]
                if ap.get("disable_auto_merge"):
                    row["disable_auto_merge"] = True
                if ap.get("merge_hold") or ap.get("rejected") or ap.get("hands_off"):
                    row["merge_hold"] = True
                if ap.get("conflict_at"):
                    row["conflict_pending"] = True
                watch.append(row)
        merged: list[dict] = []
        for it in f.items:
            ap = self.ap(it)
            if ap.get("stage") == "merged":
                merged.append({"source": "feedback", "id": it["id"],
                               "issue": int(it.get("issue") or ap.get("issue") or 0),
                               "pr": ap.get("pr"), "sha": ap.get("merge_sha", ""), "title": it.get("title", "")})
        for it in self._all_gh_views():
            ap = self.ap(it)
            if ap.get("stage") == "merged":
                merged.append({"source": "github", "id": it["id"], "issue": it["id"],
                               "pr": ap.get("pr"), "sha": ap.get("merge_sha", ""), "title": it.get("title", "")})
        orca = self._orca_rows(now) if mode != "off" else {"enabled": self.orca_on(), "handoff": [], "watch": []}
        health = self.health_metrics(now)
        manual_beta = bool(self.meta.get("manual_beta_due"))
        follow = bool(self.b.cfg.get("autopilot_beta_follow"))
        idle_ok = bool(
            self.b.cfg.get("autopilot_idle_backlog")
            and mode in FIXING
            and not triage and not work
            and not any(self.ap(x).get("stage") == "running" for x in self._all_items())
            and (now - float(self.meta.get("idle_patrol_at") or 0)) >= 12 * 3600
        )
        return {"mode": mode, "daily_cap": cap, "daily_cap_ample": max(cap, int(self.b.cfg.get("autopilot_cap_ample") or 0)),
                "started_today": self.started_today(now),
                "deny_paths": list(self.b.cfg.get("autopilot_deny_paths") or []),
                "cooled_modules": health["cooled_modules"],
                "health": health,
                "repo": self.repo(),
                "triage": triage[:5], "work": work[:6], "gh_followup": gh_followup[:5],
                "beta_due": (manual_beta or self.beta_due(now)) and not follow,
                "beta_follow": follow,
                "checks_remote": bool(self.b.cfg.get("autopilot_checks_remote")),
                "beta_seen_tag": (self.meta.get("beta_last") or {}).get("tag", "")
                if (self.meta.get("beta_last") or {}).get("event") == "released" else "",
                "beta_force": manual_beta,
                "allow_noted_others": bool(self.b.cfg.get("autopilot_beta_ride_along")),
                "idle_due": idle_ok,
                "yank_due": self._check_auto_yank_due(now),
                "graduate_due": self._graduate_due(),
                "nightly_due": self.nightly_due(now),
                "watch": watch, "merged": merged, "orca": orca}

    def _orca_rows(self, now: float) -> dict:
        """交给 Orca 的条目：handoff = 等 Mac 开 issue、在 Orca 起 worktree 交出去；watch = 已交出去、等 agent 出 PR。"""
        from .handlers import _feedback_row
        f = self.b.feedback
        on = self.orca_on()
        handoff, watch = [], []
        for it in self._all_items():
            ap = self.ap(it)
            if (not self.is_orca(ap) or it.get("status") in ("ignored", "fixed", "answered")
                    or ap.get("rejected") or ap.get("hands_off")
                    or self._external_claimer(it) or self._externally_resolved(it)
                    or ap.get("stage") in ("handed_off", "external_done")):
                continue
            row = it if it.get("source") == "github" else (_feedback_row(f, it, quote_limit=12) | {"source": "feedback"})
            if ap.get("stage") == "approved" and ap.get("go") and on and float(ap.get("retry_after") or 0) <= now:
                handoff.append(row)
            elif ap.get("stage") == "running" and ap.get("orca"):
                watch.append(row)
        return {"enabled": on, "handoff": handoff[:3], "watch": watch[:10]}

    # ---- beta 车次、加急止血、秒级撤回与正式版毕业 ----
    def _has_urgent_merged(self, now: float) -> bool:
        if not self.b.cfg.get("autopilot_urgent_beta"):
            return False
        last_at = float((self.meta.get("beta_last") or {}).get("at") or 0)
        if last_at and now - last_at < URGENT_BETA_COOLDOWN_SEC:
            return False
        for it in self._all_items():
            ap = self.ap(it)
            if ap.get("stage") != "merged" or ap.get("urgent_attempted"):
                continue
            t = ap.get("triage") or {}
            if t.get("kind") == "bug" and t.get("severity") == "high":
                return True
        return False

    def _has_batch_merged(self, now: float) -> bool:
        batch_n = int(self.b.cfg.get("autopilot_beta_batch") or 0)
        if batch_n <= 0:
            return False
        last_at = float((self.meta.get("beta_last") or {}).get("at") or 0)
        if last_at and now - last_at < URGENT_BETA_COOLDOWN_SEC:
            return False
        cnt = sum(1 for it in self._all_items() if self.ap(it).get("stage") == "merged" and not self.ap(it).get("batch_attempted"))
        return cnt >= batch_n

    @staticmethod
    def _parse_beta_slots(raw: str) -> list[tuple[int, int]]:
        slots: list[tuple[int, int]] = []
        for part in re.split(r"[,，]+", (raw or "").strip()):
            part = part.strip()
            if re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", part):
                h, m = (int(x) for x in part.split(":"))
                if (h, m) not in slots:
                    slots.append((h, m))
        slots.sort()
        return slots

    def _active_beta_slot_key(self, now: float) -> tuple[str, int]:
        slots = self._parse_beta_slots(self.b.cfg.get("autopilot_beta_time") or "")
        if not slots:
            return "", 0
        lt = time.localtime(now)
        reached = [s for s in slots if (lt.tm_hour, lt.tm_min) >= s]
        if not reached:
            return "", len(slots)
        h, m = reached[-1]
        return f"{time.strftime('%Y-%m-%d', lt)}@{h:02d}:{m:02d}", len(slots)

    def beta_due(self, now: float | None = None) -> bool:
        """beta 模式下：到了每日定时窗口（支持多班次如 12:30,21:00）、攒满指定合并数、或有高危崩溃修复合入时自动发车。"""
        now = now or time.time()
        if self.mode() != "beta":
            return False
        if self._has_urgent_merged(now) or self._has_batch_merged(now):
            return True
        slot_key, n_slots = self._active_beta_slot_key(now)
        if not slot_key:
            return False
        day_str = slot_key.split("@", 1)[0]
        if self.meta.get("beta_slot") == slot_key:
            return False
        if n_slots == 1 and not self.meta.get("beta_slot") and self.meta.get("beta_day") == day_str:
            return False
        return True

    def _is_scheduled_beta_window(self, now: float) -> bool:
        slot_key, n_slots = self._active_beta_slot_key(now)
        return True if n_slots == 0 else bool(slot_key)

    def beta(self, body: dict, now: float | None = None) -> dict:
        """Mac 回写 beta 车次与紧急撤回：started / skipped / released / failed / yanked / yank_dismissed / yank_failed。"""
        now = now or time.time()
        ev = str(body.get("event") or "")
        tag = _clip(body.get("tag"), 40)
        text = _clip(body.get("text"), 900)
        slot_key, _ = self._active_beta_slot_key(now)
        if ev in ("started", "skipped"):
            with self._lock:
                self.meta.pop("manual_beta_due", None)
                # 若是在定时窗口内（或已正式 started），记下当前班次防止同窗口重复发车
                if ev == "started" or self._is_scheduled_beta_window(now):
                    self.meta["beta_day"] = time.strftime("%Y-%m-%d", time.localtime(now))
                    if slot_key:
                        self.meta["beta_slot"] = slot_key
                for it in self._all_items():
                    if self.ap(it).get("stage") == "merged":
                        self._set(it, urgent_attempted=True, batch_attempted=True)
                prev_last = self.meta.get("beta_last") or {}
                prev_good = prev_last.get("tag") if prev_last.get("event") == "released" else prev_last.get("prev_tag", "")
                self.meta["beta_last"] = {"event": ev, "tag": tag, "prev_tag": prev_good, "at": now, "text": text}
                self._save_meta()
            if ev == "skipped" and body.get("tell"):
                self.notice(f"🤖 今天的自动 beta 不发：{text}", now)
        elif ev == "released":
            ids = [int(x) for x in body.get("items") or [] if str(x).isdigit()]
            gh_ids = [int(x) for x in body.get("gh_items") or [] if str(x).isdigit()]
            prev_tag = _clip(body.get("prev_tag"), 40)
            dur_sec = int(body.get("duration_sec") or 0)
            for iid in ids:
                if self.b.feedback.get(iid):
                    self.record(iid, {"event": "released", "tag": tag}, now)
            for num in gh_ids:
                self.record_gh(num, {"event": "released", "tag": tag}, now)
            with self._lock:
                self.meta.pop("manual_beta_due", None)
                self.meta["beta_day"] = time.strftime("%Y-%m-%d", time.localtime(now))
                if slot_key:
                    self.meta["beta_slot"] = slot_key
                self.meta["beta_last"] = {"event": ev, "tag": tag, "prev_tag": prev_tag, "at": now,
                                          "duration_sec": dur_sec, "text": text}
                self._save_meta()
            codes = "、".join([fb.fb_code(i) for i in ids] + [gh_code(i) for i in gh_ids])
            if body.get("external"):
                if codes:   # 别处（Orca）发的版本：带上了自动驾驶修复才说
                    self.notice(f"🤖 浮屿 {tag} 已发布，带上了 {codes}：已回 issue、回群通知反馈人", now)
            else:
                self.notice(f"🤖 自动 beta {tag} 已发布" + (f"，带上了 {codes}" if codes else "") + (f"\n{text}" if text else ""), now)
            if ids:
                self._notify_beta_groups(tag, ids, now)
            self._trigger_post_beta_sync(tag, text, ids, gh_ids)
        elif ev == "failed":
            with self._lock:
                self.meta.pop("manual_beta_due", None)
                prev_last = self.meta.get("beta_last") or {}
                self.meta["beta_last"] = {"event": ev, "tag": tag, "prev_tag": prev_last.get("prev_tag", ""),
                                          "at": now, "text": text}
                self._save_meta()
            self.notice(f"🤖 自动 beta {tag} 没发成：{text}", now)
        elif ev == "yanked":
            bad_tag = _clip(body.get("bad_tag") or tag, 40)
            good_tag = _clip(body.get("good_tag"), 40)
            cur_mode = self.mode()
            with self._lock:
                self.meta.pop("yank_request", None)
                last = dict(self.meta.get("beta_last") or {})
                last.update(yanked_at=now, yanked_to=good_tag, yank_reason=text)
                self.meta["beta_last"] = last
                if cur_mode in ("beta", "merge"):
                    self.meta["pre_yank_mode"] = cur_mode
                self._save_meta()
            if cur_mode in ("beta", "merge"):
                self.b.cfg.set("autopilot_mode", "pr")
            self.notice(
                f"🚨 紧急止损：已将 beta-channel 清单从 {bad_tag} 切回 {good_tag}，自动驾驶已自动降档为「分诊并自动出 PR」。\n"
                f"原因：{text}\n排查修好后发 /恢复beta 可恢复原模式。",
                now,
            )
        elif ev == "yank_dismissed":
            with self._lock:
                self.meta.pop("yank_request", None)
                last = dict(self.meta.get("beta_last") or {})
                last["auto_yank_checked_cnt"] = int(body.get("reporter_count") or 0)
                self.meta["beta_last"] = last
                self._save_meta()
        elif ev == "yank_failed":
            bad_tag = _clip(body.get("bad_tag") or tag, 40)
            with self._lock:
                self.meta.pop("yank_request", None)
                self._save_meta()
            self.notice(f"⚠️ 尝试撤回测试版 {bad_tag} 失败：{text}", now)
        elif ev == "auth_needed":
            self.notice(
                f"⚠️ 浮汐自动驾驶暂停领活：{text or '本机隔离用户 fuxiauto 的 agy 登录态已失效'}。\n"
                "队列中的任务已保留不丢（不会误标失败），请在 Mac 弹出的终端（或运行 sudo -u fuxiauto -i agy）完成一次登录即可自动恢复。",
                now,
            )
        else:
            raise ValueError(
                "event 只能是 started / skipped / released / failed / yanked / yank_dismissed / yank_failed / auth_needed"
            )
        return {"beta_last": self.meta.get("beta_last")}

    def _trigger_post_beta_sync(self, tag: str, text: str, fb_ids: list[int], gh_ids: list[int]) -> None:
        """测试版发布后即时刷新仓库缓存、知识库，并把本次更新摘要写入群聊内核记忆（避免群友马上问起时答错）。"""
        fuyu = getattr(self.b, "fuyu", None)
        kb = getattr(self.b, "knowledge", None)
        memo = getattr(self.b, "memo", None)
        if type(fuyu).__module__.startswith("unittest.mock") or type(kb).__module__.startswith("unittest.mock"):
            return
        if not any(callable(getattr(x, "sync", None)) for x in (fuyu, kb)) and not callable(getattr(memo, "bot_sent", None)):
            return

        def worker():
            if fuyu is not None and callable(getattr(fuyu, "sync", None)):
                try:
                    fuyu.sync()
                except Exception as e:
                    log.debug("自动 beta 后同步 fuyu 失败：%s", e)
            if kb is not None and callable(getattr(kb, "sync", None)):
                try:
                    kb.sync()
                except Exception as e:
                    log.debug("自动 beta 后同步知识库失败：%s", e)
            if memo is not None and callable(getattr(memo, "bot_sent", None)):
                codes = "、".join([fb.fb_code(i) for i in fb_ids] + [gh_code(i) for i in gh_ids])
                note = (f"（系统同步：浮屿测试版 {tag} 刚刚自动发布"
                        + (f"，包含修复 {codes}" if codes else "")
                        + (f"。\n更新说明：\n{text}" if text else "。")
                        + "）")
                chats = set(self.b.cfg.get("assistant_groups") or []) | set(self.b.cfg.get("feedback_groups") or [])
                resolve = getattr(self.b, "resolve_chat", None)
                for raw_c in sorted(chats):
                    chat_id = raw_c
                    if callable(resolve) and not (raw_c.endswith("@chatroom") or raw_c.startswith("wxid_")):
                        try:
                            chat_id = resolve(raw_c)
                        except Exception:
                            chat_id = raw_c
                    try:
                        memo.bot_sent(chat_id, text=note[:1200], source="api")
                    except Exception as e:
                        log.debug("自动 beta 记忆注入 %s 失败：%s", chat_id, e)

        threading.Thread(target=worker, name="post-beta-sync", daemon=True).start()

    def _check_auto_yank_due(self, now: float) -> dict | None:
        """检查是否有人工 /撤回beta 请求，或新 beta 在 48h 观察窗内出现 >= 2 位不同用户报告严重崩溃。"""
        manual_req = self.meta.get("yank_request")
        if isinstance(manual_req, dict) and manual_req.get("good_tag"):
            return dict(manual_req)
        if not self.b.cfg.get("autopilot_auto_yank") or self.mode() == "off":
            return None
        last = self.meta.get("beta_last") or {}
        if last.get("event") != "released" or last.get("yanked_at"):
            return None
        tag = str(last.get("tag") or "").strip()
        prev_tag = str(last.get("prev_tag") or "").strip()
        rel_at = float(last.get("at") or 0)
        if not tag or not prev_tag or rel_at <= 0 or not (0 <= now - rel_at <= YANK_WINDOW_SEC):
            return None
        reporters: set[str] = set()
        reports: list[dict] = []
        for it in self.b.feedback.items:
            if it.get("status") == "ignored" or float(it.get("last_seen") or 0) < rel_at:
                continue
            blob = f"{it.get('title') or ''}\n{it.get('detail') or ''}\n" + "\n".join((it.get("quotes") or [])[-3:])
            if not CRASH_SIGNAL_RE.search(blob):
                continue
            r_ids = [f"wx:{r.get('wxid') or r.get('name')}" for r in (it.get("reporters") or []) if r.get("wxid") or r.get("name")]
            if not r_ids:
                r_ids = [f"fb:{it['id']}"]
            reporters.update(r_ids)
            reports.append({"code": fb.fb_code(it["id"]), "title": it.get("title"), "detail": _clip(blob, 240)})
        seen_gh: set[int] = set()
        for it in [*self._gh_eligible_items(now), *self._all_gh_views()]:
            if it.get("source") != "github" or int(it["id"]) in seen_gh:
                continue
            seen_gh.add(int(it["id"]))
            ts = max(fuyu_ts(it.get("updated_at")), fuyu_ts(it.get("created_at")), float(self.ap(it).get("reopened_at") or 0))
            if ts < rel_at:
                continue
            blob = f"{it.get('title') or ''}\n{it.get('detail') or ''}\n{self.ap(it).get('reopen_reason') or ''}"
            if not CRASH_SIGNAL_RE.search(blob):
                continue
            who = str(it.get("author") or f"gh-{it['id']}").lower()
            reporters.add(f"gh:{who}")
            reports.append({"code": gh_code(it["id"]), "title": it.get("title"), "detail": _clip(blob, 240)})
        checked = int(last.get("auto_yank_checked_cnt") or 0)
        if len(reporters) < 2 or len(reporters) <= checked:
            return None
        return {
            "bad_tag": tag,
            "good_tag": prev_tag,
            "manual": False,
            "reporter_count": len(reporters),
            "reports": reports[:6],
            "reason": f"{tag} 发布后收到 {len(reporters)} 位用户报告崩溃/无法启动",
        }

    def request_yank(self, arg: str = "", now: float | None = None) -> str:
        now = now or time.time()
        last = self.meta.get("beta_last") or {}
        bad_tag = str(last.get("tag") or "").strip()
        good_tag = arg.strip() or str(last.get("prev_tag") or "").strip()
        if not good_tag:
            return "用法：/撤回beta v0.3.16-beta.2（当前没有记录到上一健康版本号，请显式指定）"
        if not re.fullmatch(r"v?\d+\.\d+\.\d+(?:-beta\.\d+)?", good_tag):
            return f"版本号格式不对：{good_tag}（示例：v0.3.16-beta.2）"
        if not good_tag.startswith("v"):
            good_tag = "v" + good_tag
        with self._lock:
            self.meta["yank_request"] = {
                "bad_tag": bad_tag or "当前测试版",
                "good_tag": good_tag,
                "manual": True,
                "at": now,
                "reason": "主人手动下达 /撤回beta",
            }
            self._save_meta()
        return f"已排入紧急撤回任务：Mac 守护进程下一轮将把 beta-channel 清单切回 {good_tag} 并降级自动驾驶模式。"

    def request_beta(self, _arg: str = "", now: float | None = None) -> str:
        now = now or time.time()
        if self.mode() == "off":
            return "自动驾驶已暂停，请先 /autopilot 恢复。"
        if self.b.cfg.get("autopilot_beta_follow"):
            return ("现在浮屿的 beta 由别处（Orca 每小时那条）发，浮汐不发车，只在新版本发出后回 issue、回群通知。"
                    "要浮汐自己发，先 /设置 beta由别处发 关。")
        with self._lock:
            self.meta["manual_beta_due"] = True
            self.meta["manual_beta_at"] = now
            self._save_meta()
        return "好，已排入立即发 beta 车次：Mac 守护进程下一轮轮询（≤60s）即启动打包发布。"

    def record_quota(self, body: dict, now: float | None = None) -> dict:
        """Mac 守护进程报的 agy 额度和路由：{pools: {池: {pct, reset}}, holds: {池: 冷却到}, routes: {triage, impl}, ample}。"""
        now = now or time.time()
        pools = {str(p)[:20]: {"pct": int((v or {}).get("pct") or 0), "reset": float((v or {}).get("reset") or 0)}
                 for p, v in (body.get("pools") or {}).items() if isinstance(v, dict)}
        holds = {str(p)[:20]: float(t) for p, t in (body.get("holds") or {}).items() if isinstance(t, (int, float))}
        routes = {k: _clip((body.get("routes") or {}).get(k), 60) for k in ("triage", "impl")}
        with self._lock:
            self.meta["quota"] = {"pools": pools, "holds": holds, "routes": routes,
                                  "ample": bool(body.get("ample")), "at": now}
            self._save_meta()
        return {"quota": self.meta["quota"]}

    def daily_cap(self, now: float | None = None) -> int:
        """今天的开工上限：Mac 刚报过额度充足就用「额度充足时修复上限」，否则「自动修复上限」。"""
        now = now or time.time()
        cap = int(self.b.cfg.get("autopilot_daily_cap") or 0)
        q = self.meta.get("quota") or {}
        if q.get("ample") and now - float(q.get("at") or 0) < 3600:
            cap = max(cap, int(self.b.cfg.get("autopilot_cap_ample") or 0))
        return cap

    def quota_brief(self, now: float | None = None) -> str:
        now = now or time.time()
        q = self.meta.get("quota") or {}
        if not q.get("pools"):
            return ""
        zh = {"gemini": "Gemini", "claude": "Claude/GPT"}
        pools = "、".join(f"{zh.get(p, p)} {v['pct']}%" for p, v in q["pools"].items())
        held = [f"{zh.get(p, p)} 冷却到 {time.strftime('%m-%d %H:%M', time.localtime(t))}"
                for p, t in (q.get("holds") or {}).items() if t > now]
        r = q.get("routes") or {}
        stale = "（Mac 超过 1 小时没报了）" if now - float(q.get("at") or 0) > 3600 else ""
        return (f"agy 额度：{pools}" + (f"（{'；'.join(held)}）" if held else "")
                + f"；分诊走 {r.get('triage') or '排队'}，实现走 {r.get('impl') or '排队'}{stale}")

    def record_idle_patrol(self, _body: dict, now: float | None = None) -> dict:
        now = now or time.time()
        with self._lock:
            self.meta["idle_patrol_at"] = now
            self._save_meta()
        return {"idle_patrol_at": now}

    def resume_beta(self, _arg: str = "") -> str:
        with self._lock:
            self.meta.pop("yank_request", None)
            target = self.meta.pop("pre_yank_mode", None) or "beta"
            if target not in MODES or target == "off":
                target = "beta"
            self._save_meta()
        self.b.cfg.set("autopilot_mode", target)
        return f"已解除撤回冻结，自动驾驶模式恢复为：{MODES[target]}"

    def on_prerelease(self, tag: str, at_iso: str = "", now: float | None = None, notify: bool = True) -> list[int]:
        """手动发的测试版（main 上有非自动驾驶提交、主人自己发版）Mac 不会回写 released：按发版时间把之前已合并的
        FB / GH 条目记成随这一版发出，并在群里 @ 原反馈人（12-06～12-07 的 beta.5～7 都是手动发的，修好的反馈没人通知）。
        自动 beta 的条目 Mac 已回写成 released，不会再记；群通知也按 tag 去重。返回记上的 FB 编号。"""
        now = now or time.time()
        tag = (tag or "").strip()
        if not tag or "-" not in tag:
            return []
        if self.b.cfg.get("autopilot_beta_follow"):
            return []   # 「beta 由别处发」时由 Mac 按提交是否在这个 tag 里判断，连 issue 回复、关闭一起做，这里不抢
        from .fuyu import _ts
        cut = _ts(at_iso) or now

        def due(it: dict) -> bool:
            ap = self.ap(it)
            return ap.get("stage") == "merged" and 0 < float(ap.get("merged_at") or 0) <= cut

        ids = [it["id"] for it in self.b.feedback.items if due(it)]
        gh_ids = [int(it["id"]) for it in self._all_gh_views() if due(it)]
        for iid in ids:
            self.record(iid, {"event": "released", "tag": tag}, now)
        for num in gh_ids:
            self.record_gh(num, {"event": "released", "tag": tag}, now)
        if ids or gh_ids:
            codes = "、".join([fb.fb_code(i) for i in ids] + [gh_code(i) for i in gh_ids])
            log.info("测试版 %s（不是自动 beta 发的）带上了 %s", tag, codes)
            self.notice(f"🤖 测试版 {tag} 不是自动驾驶发的，带上了 {codes}" + ("，已在群里通知原反馈人" if ids and notify else ""), now)
        if ids and notify:
            self._notify_beta_groups(tag, ids, now, released_at=cut)
        return ids

    def on_stable_release(self, stable_tag: str, now: float | None = None) -> int:
        """正式版发布毕业钩子：把此前在测试版修好且未重开的 FB-N 标 fixed_in，并把关联 GitHub Issue 排入毕业关单队列。"""
        now = now or time.time()
        tag = (stable_tag or "").strip()
        if not tag or "-" in tag:
            return 0
        grad_items: list[dict] = []
        with self._lock:
            for it in self.b.feedback.items:
                ap = self.ap(it)
                if ap.get("stage") != "released" or ap.get("graduated_in") or it.get("status") == "reopened":
                    continue
                self.b.feedback.set_fields(it, fixed_in=tag, status="fixed")
                ap_new = dict(ap, graduated_in=tag, graduated_at=now)
                self.b.feedback.set_fields(it, autopilot=ap_new)
                iss = int(it.get("issue") or ap.get("issue") or 0)
                if iss > 0:
                    grad_items.append({"source": "feedback", "id": it["id"], "issue": iss})
            for it in self._all_gh_views():
                ap = self.ap(it)
                if ap.get("stage") != "released" or ap.get("graduated_in") or ap.get("reopened_at"):
                    continue
                self._set_gh(int(it["id"]), {**ap, "graduated_in": tag, "graduated_at": now})
                grad_items.append({"source": "github", "id": it["id"], "issue": int(it["id"])})
            if grad_items:
                self.meta["graduate_queue"] = {"tag": tag, "items": grad_items, "at": now}
                self._save_meta()
        return len(grad_items)

    def _graduate_due(self) -> dict | None:
        q = self.meta.get("graduate_queue")
        return dict(q) if isinstance(q, dict) and q.get("items") else None

    def record_graduate(self, body: dict, now: float | None = None) -> dict:
        now = now or time.time()
        closed = [int(x) for x in (body.get("closed_issues") or []) if str(x).isdigit()]
        tag = _clip(body.get("tag"), 40)
        with self._lock:
            self.meta.pop("graduate_queue", None)
            for num in closed:
                if str(num) in self._gh_map():
                    ap = dict(self._gh_map()[str(num)])
                    ap.update(stage="closed", closed_at=now, graduated_in=tag)
                    self._set_gh(num, ap)
            self._save_meta()
        if closed:
            more = " 等" if len(closed) > 10 else ""
            self.notice(f"🎓 正式版 {tag} 毕业闭环：已自动留言并关闭 {len(closed)} 个测试版已验证 Issue（"
                        + "、".join(f"#{n}" for n in closed[:10]) + f"{more}）。", now)
        return {"closed": closed}

    # ---- 凌晨 03:30 夜审飞轮（LESSONS.md + IMPOSSIBLE.md）----
    def nightly_due(self, now: float | None = None) -> bool:
        now = now or time.time()
        if self.mode() == "off":
            return False
        at = (self.b.cfg.get("autopilot_nightly_review_time") or "").strip()
        if not at:
            return False
        lt = time.localtime(now)
        h, m = (int(x) for x in at.split(":"))
        return (lt.tm_hour, lt.tm_min) >= (h, m) and self.meta.get("nightly_day") != time.strftime("%Y-%m-%d", lt)

    def nightly_material(self, now: float | None = None) -> dict:
        now = now or time.time()
        since = now - 86400
        friction: list[dict] = []
        impossible: list[dict] = []
        for it in self._all_items():
            ap = self.ap(it)
            code = item_code(it)
            t = ap.get("triage") or {}
            files = t.get("files") or []
            mods = _extract_modules(files)
            mod_label = mods[0] if mods else (t.get("kind") or "general")
            fin_at = float(ap.get("finished_at") or ap.get("triaged_at") or 0)
            reop_at = float(ap.get("reopened_at") or it.get("reopened_at") or 0)
            if (int(ap.get("ci_rounds") or 0) > 0 and fin_at > since) or reop_at > since or (
                (ap.get("rejected") or ap.get("merge_hold")) and fin_at > since
            ):
                friction.append({
                    "code": code,
                    "title": _clip(it.get("title"), 120),
                    "module": mod_label,
                    "ci_rounds": int(ap.get("ci_rounds") or 0),
                    "ci_last": _clip(ap.get("ci_last"), 240),
                    "review": _clip(ap.get("review"), 240),
                    "reopen_reason": _clip(ap.get("reopen_reason"), 240),
                    "rejected": bool(ap.get("rejected")),
                    "merge_hold": bool(ap.get("merge_hold")),
                })
            is_stuck = ap.get("stage") == "stuck" or (ap.get("ci_last") and not ap.get("ci_fix_due") and ap.get("ci_failed"))
            if is_stuck and not ap.get("impossible_archived") and fin_at > now - 7 * 86400:
                iss = int(it["id"]) if it.get("source") == "github" else int(it.get("issue") or ap.get("issue") or 0)
                if iss > 0:
                    impossible.append({
                        "code": code,
                        "source": it.get("source") or "feedback",
                        "id": int(it["id"]),
                        "issue": iss,
                        "module": mod_label,
                        "title": _clip(it.get("title"), 80),
                        "reason": _clip(ap.get("stuck") or ap.get("ci_last") or "自动修复受阻", 140),
                        "model": _clip(ap.get("model"), 40),
                    })
        return {"friction": friction, "impossible": impossible}

    def record_nightly(self, body: dict, now: float | None = None) -> dict:
        now = now or time.time()
        ev = str(body.get("event") or "skipped")
        with self._lock:
            self.meta["nightly_day"] = time.strftime("%Y-%m-%d", time.localtime(now))
            archived = set(body.get("archived_codes") or [])
            if archived:
                for it in self._all_items():
                    if item_code(it) in archived:
                        self._set(it, impossible_archived=True)
            self.meta["nightly_last"] = {
                "event": ev,
                "at": now,
                "pr_url": _clip(body.get("pr_url"), 200),
                "summary": _clip(body.get("summary"), 300),
            }
            self._save_meta()
        if ev == "opened":
            promos = body.get("promotions") or []
            promo_txt = ("\n⚡ 以下教训已累计触发 ≥ 3 次，建议晋升进 AGENTS.md 或 pnpm check 静态门禁：\n"
                         + "\n".join(f"  {p}" for p in promos[:4])) if promos else ""
            self.notice(
                f"🌙 夜审飞轮已完成：更新 LESSONS.md {int(body.get('lessons_changed') or 0)} 处，"
                f"归档 IMPOSSIBLE.md {len(body.get('archived_codes') or [])} 条。\n"
                f"{body.get('pr_url') or ''}\n{body.get('summary') or ''}{promo_txt}".strip(),
                now,
            )
        return {"nightly_last": self.meta.get("nightly_last")}

    def _notify_beta_groups(self, tag: str, fb_ids: list[int], now: float, released_at: float = 0.0) -> None:
        """自动 beta 发布并核对资产齐备后，按群 @ 原反馈人通知可切测试版体验。
        released_at 是这版真正发布的时间：补发的通知离发布超过 BETA_LATE_SEC，就说清是之前发的那版、已经更新的不用再更新
        （12-07 15:51 才补通知 01:00 发的 beta.7，群友以为又发了一版，已经是 beta.7 的找不到可升级的版本、来问是不是发错了）。"""
        if not self.b.cfg.get("autopilot_beta_notify") or not self.b.cfg.get("feedback_groups"):
            return
        is_fb_group = getattr(self.b, "is_feedback_group", None)
        if not callable(is_fb_group):
            return
        by_chat: dict[str, list[dict]] = {}
        for iid in fb_ids:
            it = self.b.feedback.get(iid)
            if not it or it.get("status") == "ignored":
                continue
            if self.ap(it).get("beta_notified_tag") == tag:
                continue
            for chat in it.get("chats") or []:
                if is_fb_group(chat):
                    by_chat.setdefault(chat, []).append(it)
        if not by_chat:
            return
        from .sending import SendJob
        outreach = getattr(self.b, "outreach", None)
        reader = getattr(self.b, "reader", None)

        def member_name(chat: str, wxid: str) -> str:
            if not wxid or reader is None or not hasattr(reader, "member_name"):
                return ""
            try:
                return reader.member_name(chat, wxid) or ""
            except Exception:
                return ""

        for chat, its in by_chat.items():
            names: list[str] = []
            for it in its:
                for r in it.get("reporters") or []:
                    n = member_name(chat, r.get("wxid") or "") or r.get("name") or ""
                    if n and n not in names:
                        names.append(n)
            at = names[0] if names else ""
            others = " ".join("@" + n for n in names[1:8])
            lines = [f"{k}. {it['title']}" for k, it in enumerate(its, 1)]
            if released_at and now - released_at > BETA_LATE_SEC:
                text = (f"{others + ' ' if others else ''}之前发的测试版 {tag}（{_bj(released_at)} 发布）里已经修好了之前反馈的：\n"
                        + "\n".join(lines)
                        + f"\n已经是 {tag} 的不用再更新；还没更新的在 设置 → 关于 → 版本 里切到「测试版」通道就行，"
                          "好了还是还不行都回我一句～")
            else:
                text = (f"{others + ' ' if others else ''}浮屿测试版 {tag} 已发布，修好了之前反馈的：\n"
                        + "\n".join(lines)
                        + "\n在 设置 → 关于 → 版本 里切到「测试版」通道即可更新体验，好了还是还不行都回我一句～")
            job = self.b.send(SendJob(chat=chat, text=text, at=at, source="api"))
            if job.ok:
                for it in its:
                    self._set(it, beta_notified_tag=tag)
                self.b.feedback.ask_confirm(its, tag, now)
                if outreach is not None and hasattr(outreach, "bot_posted"):
                    outreach.bot_posted(chat, now)
                log.info("自动 beta 通知 %s 已发到 %s（%d 条）", tag, chat, len(its))
            else:
                log.warning("自动 beta 群通知没发出去（%s）：%s", chat, job.error)

    # ---- Mac 回写 ----
    def record(self, iid: int, body: dict, now: float | None = None) -> dict:
        now = now or time.time()
        it = self.b.feedback.get(iid)
        if not it:
            raise KeyError(f"没有 {fb.fb_code(iid)}")
        return self._record_item(it, body, now)

    def record_gh(self, num: int, body: dict, now: float | None = None) -> dict:
        now = now or time.time()
        it = self._gh_item_view(num)
        return self._record_item(it, body, now)

    def _record_item(self, it: dict, body: dict, now: float) -> dict:
        is_gh = it.get("source") == "github"
        iid = int(it["id"])
        code = item_code(it)
        ref = item_cmd_ref(it)
        ev = str(body.get("event") or "")
        with self._lock:
            base_extra = (
                {"title": _clip(it.get("title"), 160), "url": _clip(it.get("html_url"), 240),
                 "author": _clip(body.get("author") or it.get("author") or self.ap(it).get("author"), 80)}
                if is_gh else {}
            )
            if ev == "triage":
                prev_ap = self.ap(it)
                was_triaged = bool(prev_ap.get("triaged_at"))
                t = _clean_triage(body.get("triage") or {})
                gate = str(body.get("gate") or t.get("decision") or "propose")
                gate = gate if gate in DECISIONS else "propose"
                why = [_clip(x, 120) for x in (body.get("gate_why") or [])[:6]]
                peer_extra: dict = {}
                dup_target = _extract_cross_dup_target(is_gh, t)
                if is_gh and dup_target:
                    fb_hit = self.b.feedback.get(dup_target)
                    if fb_hit and fb_hit.get("status") != "ignored":
                        ap_fb = self.ap(fb_hit)
                        self._set(fb_hit, peer_gh=iid)
                        peer_extra["peer_fb"] = dup_target
                        fb_stage = ap_fb.get("stage")
                        if not fb_hit.get("issue") and fb_stage not in ("running", "pr", "merged", "released"):
                            self.b.feedback.set_fields(fb_hit, issue=iid)
                        elif fb_stage == "merged":
                            peer_extra.update(
                                stage="merged", go=False, pr=ap_fb.get("pr"), pr_url=ap_fb.get("pr_url", ""),
                                merged_at=ap_fb.get("merged_at") or now, merge_sha=ap_fb.get("merge_sha", ""),
                                coalesced_to=fb.fb_code(dup_target),
                            )
                        elif fb_stage in ("running", "pr") or ap_fb.get("go"):
                            peer_extra.update(stage="coalesced", go=False, coalesced_to=fb.fb_code(dup_target))
                elif not is_gh and dup_target:
                    gh_hit = self.get_gh(dup_target)
                    if gh_hit:
                        ap_gh = self.ap(gh_hit)
                        self._set(gh_hit, peer_fb=iid)
                        peer_extra["peer_gh"] = dup_target
                        gh_stage = ap_gh.get("stage")
                        if gh_stage == "merged":
                            peer_extra.update(
                                stage="merged", go=False, pr=ap_gh.get("pr"), pr_url=ap_gh.get("pr_url", ""),
                                merged_at=ap_gh.get("merged_at") or now, merge_sha=ap_gh.get("merge_sha", ""),
                                coalesced_to=gh_code(dup_target),
                            )
                            self.b.feedback.done(iid, pr=ap_gh.get("pr"), note=f"并轨至 GH-{dup_target} PR #{ap_gh.get('pr')}")
                        elif gh_stage in ("running", "pr") or ap_gh.get("go"):
                            peer_extra.update(stage="coalesced", go=False, coalesced_to=gh_code(dup_target))
                author_capped = False
                if is_gh:
                    author = str(base_extra.get("author") or "").strip()
                    author_cap = int(self.b.cfg.get("autopilot_gh_author_daily_cap") or 0)
                    if author_cap > 0 and author and gate in ("auto_fix", "propose"):
                        if self.gh_author_active_today(author, exclude_id=iid, now=now) >= author_cap:
                            author_capped = True
                            if gate == "auto_fix":
                                gate = "propose"
                                why = [*why, f"同一账号 @{author} 今日已达自动修复上限（{author_cap} 条）"][:6]
                gh_triage_extra = {}
                if is_gh:
                    cmts = body.get("comments")
                    gh_triage_extra["triaged_comments"] = int(cmts if cmts is not None else (it.get("comments") or 0))
                    gh_triage_extra["author_capped"] = author_capped
                    if was_triaged:
                        gh_triage_extra["wakeup_count"] = int(prev_ap.get("wakeup_count") or 0) + 1
                else:
                    gh_triage_extra["triaged_count"] = int(it.get("count") or 0)
                    gh_triage_extra["triaged_media"] = len(it.get("images") or [])
                    gh_triage_extra["triaged_quotes"] = len(it.get("quotes") or [])
                    gh_triage_extra["triaged_last_seen"] = float(it.get("last_seen") or 0)
                    if was_triaged:
                        gh_triage_extra["wakeup_count"] = int(prev_ap.get("wakeup_count") or 0) + 1
                # 分诊出来之前主人已经 /做 了（12-07 FB-71、FB-72 都是先批后分诊）：还是批准状态，卡片不再问你；
                # 没批过的新一轮分诊，上一轮的批准和旧的 hold 判定都不再沿用
                ext_taken = bool(self._external_claimer(it) or self._externally_resolved(it) or prev_ap.get("hands_off"))
                if ext_taken:
                    keep_stage = "external_done" if self._externally_resolved(it) else "handed_off"
                    ap = self._set(it, **base_extra, **gh_triage_extra, triage=t, gate=gate, gate_why=why,
                                   triaged_at=now, stage=keep_stage, go=False, model=_clip(body.get("model"), 60))
                else:
                    already_go = bool(prev_ap.get("go")) and not prev_ap.get("rejected")
                    reset_stale = ({} if already_go else
                                   {"approved_by": None, "approved_at": None,
                                    **({"decided": None, "decided_reason": "", "decided_choice": "",
                                        "notified_at": None, "batched_at": None} if was_triaged else {})})
                    ap = self._set(it, **base_extra, **gh_triage_extra, triage=t, gate=gate, gate_why=why,
                                   triaged_at=now, stage="approved" if already_go else "triaged", model=_clip(body.get("model"), 60),
                                   **reset_stale)
                    if already_go and approval_source(prev_ap) == "owner_command":   # 批的时候还没有分诊，现在补上路线
                        note = self._go_note(ap, "", "主人回了 /做，没带说明")
                        if note != (ap.get("note") or ""):
                            ap = self._set(it, note=note)
                    d = body.get("decided") or {}
                    verdict = d.get("verdict") if d.get("verdict") in ("go", "skip", "hold") else ""
                    if peer_extra.get("coalesced_to"):
                        ap = self._set(it, **peer_extra)
                    elif verdict and not ap.get("rejected") and not ap.get("go"):
                        if author_capped and verdict == "go":
                            extra = {"decided": "hold", **peer_extra,
                                     "decided_reason": f"同一账号 @{base_extra.get('author')} 今日已达自动修复上限，需你手动回 /做 {ref} 确认"}
                        else:
                            extra = {"decided": verdict, **peer_extra, "decided_reason": _clip(d.get("reason"), 300),
                                     "decided_choice": _clip(d.get("choice"), 300)}
                            if verdict == "go":
                                extra.update(go=True, stage="approved", decided_go=True,
                                             approved_by="decision_agent", approved_at=now,
                                             note=ap.get("note") or extra["decided_choice"]
                                             or self._go_note(ap, "", "决策 agent 判了做", always=True))
                            elif verdict == "skip":
                                extra.update(rejected=True)
                        ap = self._set(it, **extra)
                    elif peer_extra:
                        ap = self._set(it, **peer_extra)
                    self._notify(it, self.card(it, ap), now, kind=self._card_kind(ap))
            elif ev == "gh_replied":
                prev_cmts = int(self.ap(it).get("triaged_comments") or it.get("comments") or 0)
                cmts = int(body["comments"]) if body.get("comments") is not None else prev_cmts + 1
                ap = self._set(it, **base_extra, gh_replied=True, gh_replied_at=now,
                               gh_reply_kind=_clip(body.get("kind"), 40), triaged_comments=cmts)
            elif ev == "gh_comments_synced":
                cmts = int(body.get("comments") or it.get("comments") or 0)
                ap = self._set(it, **base_extra, triaged_comments=cmts, beta_checked_comments=cmts)
            elif ev == "gh_closed_resolved":
                cmts = int(body.get("comments") or it.get("comments") or 0)
                ap = self._set(it, **base_extra, stage="closed", closed_at=now, resolved_by_reporter=True,
                               beta_checked_comments=cmts)
                self._notify(it, f"🤖 {code} 提单人已确认测试版修复有效，已自动关闭 Issue。", now, kind="info")
            elif ev == "reopened":
                cmts = int(body.get("comments") or it.get("comments") or 0)
                ap = self._set(it, **base_extra, stage="reopened", reopened_at=now, go=False, rejected=False,
                               approved_by=None, approved_at=None,
                               wakeup_count=int(self.ap(it).get("wakeup_count") or 0) + 1,
                               beta_checked_comments=cmts, reopen_reason=_clip(body.get("reason"), 300))
                self._notify(it, f"🤖 {code} 提单人反馈测试版仍未解决，已重新排入调查：{ap.get('reopen_reason') or it.get('title', '')}",
                             now, kind="info")
            elif ev == "start":
                ext = self._external_claimer(it)
                if ext:
                    raise ConflictError(f"{code} 已被 {ext} 认领处理中，自动驾驶放弃开工", owner=ext, stage="in_progress")
                if self._externally_resolved(it):
                    raise ConflictError(f"{code} 已处理完成，自动驾驶放弃开工", owner="done", stage=it.get("status") or "fixed")
                cur = self.ap(it)
                if cur.get("rejected"):
                    raise ConflictError(f"{code} 已被 /别做 跳过，自动驾驶放弃开工", owner="owner", stage="rejected")
                if cur.get("hands_off"):
                    raise ConflictError(f"{code} 已由 {cur.get('hands_off_by') or '其他代理'} 接管，自动驾驶放弃开工",
                                        owner=cur.get("hands_off_by") or "external", stage="handed_off")
                dup = self._dup_busy(it)
                if dup:
                    raise ConflictError(f"{code} 同源条目 {dup} 正在处理或已完成，自动驾驶放弃开工", owner=dup, stage="duplicate")
                # go 只表示「排着等开工」，开工就清；批准来源 approved_by 留着，解冲突、修 CI 的复审靠它
                # （12-07 FB-60 #1578 解完冲突复审拿到 go=false、approval_source=pending，判成「越权开工」退回）
                src = approval_source(cur)
                keep = ({"approved_by": src, "approved_at": cur.get("approved_at") or now}
                        if src and cur.get("approved_by") != src else {})
                ap = self._set(it, **base_extra, stage="running", started_at=now,
                               branch=_clip(body.get("branch"), 120), go=False, fresh_start=None, **keep)
                if not is_gh:
                    self.b.feedback.claim(iid, by="autopilot", branch=ap["branch"], note="自动驾驶在修")
            elif ev == "issue":
                ap = self._set(it, **base_extra, issue=int(body.get("issue") or 0) or None)
            elif ev == "orca_started":
                ext = self._external_claimer(it)
                if ext:
                    raise ConflictError(f"{code} 已被 {ext} 认领处理中，Orca 路由放弃开工", owner=ext, stage="in_progress")
                if self._externally_resolved(it):
                    raise ConflictError(f"{code} 已处理完成，Orca 路由放弃开工", owner="done", stage=it.get("status") or "fixed")
                cur = self.ap(it)
                if cur.get("rejected"):
                    raise ConflictError(f"{code} 已被 /别做 跳过，Orca 路由放弃开工", owner="owner", stage="rejected")
                if cur.get("hands_off"):
                    raise ConflictError(f"{code} 已由 {cur.get('hands_off_by') or '其他代理'} 接管，Orca 路由放弃开工",
                                        owner=cur.get("hands_off_by") or "external", stage="handed_off")
                dup = self._dup_busy(it)
                if dup:
                    raise ConflictError(f"{code} 同源条目 {dup} 正在处理或已完成，Orca 路由放弃开工", owner=dup, stage="duplicate")
                # Mac 开好 issue、在 Orca 起了 worktree 和 agent：算开工，等 agent 出 PR（守护进程按分支轮询）
                src = approval_source(cur)
                keep = ({"approved_by": src, "approved_at": cur.get("approved_at") or now}
                        if src and cur.get("approved_by") != src else {})
                orca = {k: _clip(body.get(k), 240) for k in ("worktree", "session", "handle", "agent", "name", "path")
                        if body.get(k)}
                ap = self._set(it, **base_extra, stage="running", started_at=now, go=False, fresh_start=None,
                               branch=_clip(body.get("branch"), 120), orca=orca,
                               issue=int(body.get("issue") or 0) or cur.get("issue"), **keep)
                if not is_gh:
                    self.b.feedback.claim(iid, by="orca", branch=ap.get("branch") or "", note="交给 Orca 在修")
                self._notify(it, f"🛠 {code} 交给 Orca 了（{orca.get('agent') or 'agent'}，工作区 {orca.get('name') or '?'}）："
                                 f"issue #{ap.get('issue') or '?'}，出了 PR 照常审查、合并、发 beta 回群。", now, kind="info")
            elif ev == "orca_fallback":
                # Orca 不可用（没开、CLI 报错、找不到浮屿仓库）：退回普通的 agy 路线，私聊主人说一声
                reason = _clip(plain_reason(body.get("reason")), 300)
                if self._external_claimer(it) or self._externally_resolved(it) or self.ap(it).get("hands_off"):
                    ap = self._set(it, **base_extra, impl_route=None, orca_fallback=reason, go=False)
                else:
                    ap = self._set(it, **base_extra, impl_route=None, orca_fallback=reason, stage="approved", go=True,
                                   started_at=None, stuck=None)
                    self._notify(it, f"🛠 {code} 没交给 Orca：{reason}\n已改走自动驾驶自己的 agy 路线，出了 PR 照常告诉你。", now)
            elif ev == "pr":
                pr = int(body.get("pr") or 0)
                vis_url = _clip(body.get("visual_url"), 240)
                raw_m = body.get("metrics")
                clean_m = {}
                if isinstance(raw_m, dict):
                    for mk in ("total_sec", "code_sec", "gate_sec", "visual_sec", "review_sec", "rounds", "prod_lines"):
                        if str(raw_m.get(mk, "")).lstrip("-").isdigit():
                            clean_m[mk] = max(0, int(raw_m[mk]))
                if body.get("branch"):
                    base_extra = {**base_extra, "branch": _clip(body.get("branch"), 120)}
                cur_ap = self.ap(it)
                if self._external_claimer(it) or self._externally_resolved(it) or cur_ap.get("hands_off"):
                    keep_stage = "external_done" if self._externally_resolved(it) else "handed_off"
                    ap = self._set(it, **base_extra, stage=keep_stage, go=False, auto_merge=False,
                                   silence_merge=False, merge_hold=True,
                                   superseded_pr=pr, superseded_pr_url=_clip(body.get("url"), 200),
                                   superseded_at=now, **({"metrics": clean_m} if clean_m else {}))
                    ap = {**ap, "superseded": True}
                else:
                    ap = self._set(it, **base_extra, stage="pr", pr=pr, pr_url=_clip(body.get("url"), 200), finished_at=now,
                                   reviewed_sha=_clip(body.get("reviewed_sha"), 64),
                                   visual_url=vis_url,
                                   **({"metrics": clean_m} if clean_m else {}),
                                   review=_clip(body.get("review"), 300), tests=_clip(body.get("tests"), 300),
                                   auto_merge=bool(body.get("auto_merge")), why_manual=_clip(body.get("why_manual"), 200),
                                   silence_merge=not body.get("auto_merge") and self.merge_wait() > 0
                                   and body.get("decided_merge") != "hold",
                                   merge_go=False, merge_hold=body.get("decided_merge") == "hold",
                                   decided_merge=_clip(body.get("decided_merge"), 20),
                                   decided_reason=_clip(body.get("decided_reason"), 300) or self.ap(it).get("decided_reason", ""))
                    if not is_gh:
                        self.b.feedback.set_fields(it, agent_pr=pr, claimed_note=f"自动驾驶出了 draft PR #{pr}")
                    if body.get("visual_base64"):
                        self._send_owner_preview_image(str(body.get("visual_base64")), now)
                    self._notify(it, self._pr_text(it, ap), now, kind="info" if ap.get("auto_merge") else "decide")
            elif ev == "auto_merge_on":
                ap = self._set(it, auto_merge=True, merge_go=False, disable_auto_merge=False, auto_merge_at=now)
                self._notify(it, f"🤖 {code} 的 PR #{ap.get('pr')} 等了 {_dur(self.merge_wait())}没回复，"
                                 f"开了自动合并：CI 全过就合，合上了告诉你。", now, kind="info")
            elif ev == "auto_merge_off":
                ap = self._set(it, auto_merge=False, merge_go=False, disable_auto_merge=False, merge_hold=True)
                self._notify(it, f"🤖 {code} 的 PR #{ap.get('pr')} 已关掉 GitHub 自动合并（合并拦着），等你回「合并」。",
                             now, kind="info")
            elif ev == "sha_refreshed":
                ap = self._set(it, reviewed_sha=_clip(body.get("reviewed_sha"), 64))
            elif ev == "auto_merge_failed":
                ap = self._set(it, merge_go=False, merge_hold=True, auto_merge_error=_clip(body.get("error"), 300))
                self._notify(it, f"🤖 {code} 的 PR #{ap.get('pr')} 没开成自动合并：{ap['auto_merge_error']}\n"
                                 f"{ap.get('pr_url', '')}\n要合就回「合并」。", now)
            elif ev == "stuck":
                if self._external_claimer(it) or self._externally_resolved(it) or self.ap(it).get("hands_off"):
                    ap = self.ap(it)
                else:
                    ap = self._set(it, **base_extra, stage="stuck", finished_at=now, stuck=_clip(plain_reason(body.get("reason")), 400))
                    if not is_gh and self._can_reset_fb_status(it):
                        self.b.feedback.release(iid)
                    hint = (f"要人接手就看 {it.get('html_url') or f'issue #{iid}'}，或补充说明后 /做 {ref} 再试一次。"
                            if is_gh else f"要人接手就 fuxi-fb claim {iid}，或补充说明后 /做 {iid} 再试一次。")
                    self._notify(it, f"🤖 {code} 没修成：{ap['stuck']}\n{hint}", now)
            elif ev == "retry_hold":
                cur_ap = self.ap(it)
                if self._external_claimer(it) or self._externally_resolved(it) or cur_ap.get("hands_off"):
                    ap = cur_ap
                else:
                    retries = int(cur_ap.get("auto_retries") or 0) + 1
                    ap = self._set(
                        it, **base_extra, stage="approved", go=True, started_at=None, stuck=None,
                        auto_retries=retries, retry_after=now + 120,
                        last_retry_reason=_clip(body.get("reason"), 300),
                    )
                    if not is_gh and self._can_reset_fb_status(it):
                        self.b.feedback.release(iid)
            elif ev == "interrupted":
                # Mac 守护进程重启时放回上次开了工、没做完的；只认还停在「在修」的（已出 PR、卡住、已被接管的不动）
                ap = self.ap(it)
                if (ap.get("stage") == "running" and not self._external_claimer(it)
                        and not self._externally_resolved(it) and not ap.get("hands_off")):
                    ap = self._set(it, **base_extra, stage="approved", go=True, started_at=None, stuck=None)
                    if not is_gh and self._can_reset_fb_status(it):
                        self.b.feedback.release(iid)
            elif ev in ("auth_hold", "quota_hold"):
                cur_ap = self.ap(it)
                if self._external_claimer(it) or self._externally_resolved(it) or cur_ap.get("hands_off"):
                    ap = cur_ap
                elif cur_ap.get("stage") == "pr":
                    extra_rb: dict = {}
                    if cur_ap.get("ci_fixing"):
                        extra_rb.update(ci_fixing=None, ci_fix_due=True,
                                        ci_rounds=max(0, int(cur_ap.get("ci_rounds") or 1) - 1))
                    if cur_ap.get("rebasing"):
                        extra_rb.update(rebasing=None, rebase_due=True,
                                        rebase_rounds=max(0, int(cur_ap.get("rebase_rounds") or 1) - 1))
                    ap = self._set(it, **base_extra, **extra_rb)
                else:
                    ap = self._set(it, **base_extra, stage="approved", go=True, started_at=None, stuck=None)
                    if not is_gh and self._can_reset_fb_status(it):
                        self.b.feedback.release(iid)
            elif ev == "merged":
                m_sha = _clip(body.get("sha"), 64)
                ap = self._set(it, **base_extra, stage="merged", merged_at=now, merge_sha=m_sha)
                if not is_gh:
                    self.b.feedback.done(iid, pr=ap.get("pr"), note=f"自动驾驶 PR #{ap.get('pr')} 已合并")
                    peer_gh = int(ap.get("peer_gh") or 0)
                    if peer_gh > 0:
                        gh_peer = self.get_gh(peer_gh)
                        if gh_peer and self.ap(gh_peer).get("stage") not in ("released", "closed"):
                            self._set(gh_peer, stage="merged", go=False, pr=ap.get("pr"), pr_url=ap.get("pr_url", ""),
                                      merged_at=now, merge_sha=m_sha, coalesced_to=code)
                else:
                    peer_fb = int(ap.get("peer_fb") or 0)
                    if peer_fb > 0:
                        fb_peer = self.b.feedback.get(peer_fb)
                        if fb_peer and self.ap(fb_peer).get("stage") not in ("released", "closed"):
                            self._set(fb_peer, stage="merged", go=False, pr=ap.get("pr"), pr_url=ap.get("pr_url", ""),
                                      merged_at=now, merge_sha=m_sha, coalesced_to=code)
                            self.b.feedback.done(peer_fb, pr=ap.get("pr"), note=f"并轨 {code} PR #{ap.get('pr')} 已合并")
                nxt = "，会随下一班 beta 发出" if self.mode() == "beta" else "，等你发版"
                self._notify(it, f"🤖 {code} 的 PR #{ap.get('pr')} 已合并{nxt}：{it.get('title', '')}", now, kind="info")
            elif ev == "closed":
                if self._externally_resolved(it) or self.ap(it).get("stage") == "external_done":
                    ap = self._set(it, **base_extra, closed_at=now, disable_auto_merge=False)
                else:
                    ap = self._set(it, **base_extra, stage="closed", closed_at=now)
                    if not is_gh and self._can_reset_fb_status(it):
                        self.b.feedback.release(iid)
                    self._notify(it, f"🤖 {code} 的 PR #{ap.get('pr')} 被关掉了，没合并。要重做回 /做 {ref}。", now, kind="info")
            elif ev == "hands_off":
                # 别的会话或人正在这个 PR 分支上推（12-07 统管给 #1621 推合并提交）：不自动 rebase、不自动修 CI
                on = bool(body.get("on", True))
                ap = self._set(it, hands_off=now if on else None, hands_off_by=_clip(body.get("by"), 60) if on else None,
                               **({"rebase_due": False, "ci_fix_due": False} if on else {}))
            elif ev == "ci_failed":
                rounds = int(self.ap(it).get("ci_rounds") or 0)
                due = rounds < CI_FIX_MAX and self.mode() != "off" and not self.ap(it).get("hands_off")
                ap = self._set(it, ci_failed_at=now, ci_failed=_clip(body.get("checks"), 300), ci_fix_due=due)
                tail = (f"Mac 自动处理第 {rounds + 1} 轮（决策 agent 判断是重跑还是改代码）。" if due
                        else f"已经自动处理 {rounds} 轮还没过，要人看一下。")
                self._notify(it, f"🤖 {code} 的 PR #{ap.get('pr')} CI 没过：{ap['ci_failed']}\n"
                                 f"{ap.get('pr_url', '')}\n{tail}", now, kind="info" if due else "decide")
            elif ev == "ci_fix_start":
                if self.ap(it).get("hands_off") or self._external_claimer(it) or self._externally_resolved(it):
                    raise ConflictError(f"{code} 已由其他代理接管或结单，跳过自动修 CI",
                                        owner=self._external_claimer(it) or self.ap(it).get("hands_off_by") or "external",
                                        stage=self.ap(it).get("stage") or "handed_off")
                ap = self._set(it, ci_fix_due=False, ci_fixing=now, ci_rounds=int(self.ap(it).get("ci_rounds") or 0) + 1)
            elif ev in ("ci_rerun", "ci_fix_pushed"):
                extra_sha = {"reviewed_sha": _clip(body.get("reviewed_sha"), 64)} if body.get("reviewed_sha") else {}
                kind_key = "ci_reruns" if ev == "ci_rerun" else "ci_fixes"
                extra_sha[kind_key] = int(self.ap(it).get(kind_key) or 0) + 1
                ap = self._set(it, ci_fixing=None, ci_failed_at=None, ci_failed=None,
                               ci_last=_clip(body.get("reason"), 300), **extra_sha)
                what = "重跑了失败的任务" if ev == "ci_rerun" else "改了代码推到同一个 PR"
                self._notify(it, f"🤖 {code} 的 PR #{ap.get('pr')} CI 第 {ap.get('ci_rounds')} 轮：{what}。"
                                 f"\n{ap['ci_last']}", now, kind="info")
            elif ev == "ci_gave_up":
                ap = self._set(it, ci_fixing=None, ci_fix_due=False, ci_last=_clip(plain_reason(body.get("reason")), 300))
                self._notify(it, f"🤖 {code} 的 PR #{ap.get('pr')} CI 不自动修了：{ap['ci_last']}\n"
                                 f"{ap.get('pr_url', '')}\n要人看一下。", now)
            elif ev == "conflict_detected":
                rounds = int(self.ap(it).get("rebase_rounds") or 0)
                due = rounds < REBASE_MAX and self.mode() != "off" and not self.ap(it).get("hands_off")
                ap = self._set(it, conflict_at=now, rebase_due=due, **({} if due else {"merge_hold": True}))
                if due:
                    self._notify(it, f"🤖 {code} 的 PR #{ap.get('pr')} 与最新 main 产生冲突，Mac 自动排入沙盒 Rebase 消解。",
                                 now, kind="info")
                else:
                    self._notify(it, f"🤖 {code} 的 PR #{ap.get('pr')} 再次冲突，已暂停自动合并，请人工处理：\n{ap.get('pr_url', '')}", now)
            elif ev == "rebase_start":
                if self.ap(it).get("hands_off") or self._external_claimer(it) or self._externally_resolved(it):
                    raise ConflictError(f"{code} 已由其他代理接管或结单，跳过自动解冲突",
                                        owner=self._external_claimer(it) or self.ap(it).get("hands_off_by") or "external",
                                        stage=self.ap(it).get("stage") or "handed_off")
                ap = self._set(it, rebase_due=False, rebasing=now, rebase_rounds=int(self.ap(it).get("rebase_rounds") or 0) + 1)
            elif ev == "rebased":
                ap = self._set(it, rebasing=None, conflict_at=None, rebase_due=False,
                               reviewed_sha=_clip(body.get("reviewed_sha"), 64))
                self._notify(it, f"🤖 {code} 的 PR #{ap.get('pr')} 已自动基于最新 main 消解冲突并通过门禁审查，CI 重跑中。",
                             now, kind="info")
            elif ev == "rebase_gave_up":
                ap = self._set(it, rebasing=None, rebase_due=False, merge_hold=True,
                               rebase_error=_clip(plain_reason(body.get("reason")), 300))
                self._notify(it, f"🤖 {code} 的 PR #{ap.get('pr')} 自动消解冲突未成功：{ap['rebase_error']}\n"
                                 f"{ap.get('pr_url', '')}\n需要人工处理。", now)
            elif ev == "decided_merge":
                ap = self._set(it, decided_merge=_clip(body.get("verdict"), 20), decided_reason=_clip(body.get("reason"), 300),
                               **({"merge_hold": True} if body.get("verdict") == "hold" else {}))
            elif ev == "released":
                rel_extra = {}
                if is_gh:
                    cmts = body.get("comments")
                    rel_extra["released_comments"] = int(cmts) if cmts is not None else int(it.get("comments") or 0) + 1
                    rel_extra["beta_checked_comments"] = None
                ap = self._set(it, **base_extra, **rel_extra, stage="released", released_at=now,
                               released_in=_clip(body.get("tag"), 40))
            else:
                raise ValueError("event 不认识：" + ev)
        if not is_gh and hasattr(self.b, "events"):
            self.b.events.publish("feedback", {"id": iid})
        return ap

    def _send_owner_preview_image(self, b64: str, now: float) -> None:
        from . import outreach
        from .sending import SendJob
        window = (self.b.cfg.get("owner_notify_hours") or "").strip()
        if window and not outreach.in_window(window, now):
            return
        try:
            raw = base64.b64decode(b64, validate=True)
        except ValueError:
            return
        if not raw or len(raw) > 8 << 20:
            return
        fd, path = tempfile.mkstemp(prefix="autopilot-vis-", suffix=".png")
        os.close(fd)
        with open(path, "wb") as f:
            f.write(raw)

        def send_img():
            try:
                self.b.send(SendJob(chat=self.b.owner_chat(), image=path, source="control"))
            finally:
                try:
                    os.remove(path)
                except OSError:
                    pass

        if self.sync_send:
            send_img()
        else:
            threading.Thread(target=send_img, name="autopilot-vis-dm", daemon=True).start()

    # ---- 私聊主人（持久发件箱）----
    # 先记进条目的 autopilot.outbox 再发，微信确认发出才删；桥接重启、发送失败都不会丢，
    # Mac 每 2 分钟来领活时（queue）顺手补发。2026-12-04 FB-51 的卡片就是刚交给发送线程桥接就被重新部署，丢了。
    def _notify(self, it: dict, text: str, now: float | None = None, kind: str = "decide") -> None:
        """kind：decide（要你拍板 / 出了岔子要人看）或 info（进展）。都记进管理台「最近动态」；
        私聊多了（见 batching）时 info 不再私聊，decide 攒成一张卡（flush_batch）。"""
        now = now or time.time()
        self._feed(it, text, now, kind)
        entry = self._entry(it, text, now, kind)
        if self.batching(now):
            if kind == "info":
                self._set(it, notified_at=now)   # 和单条私聊送达时一样记下时间
                with self._lock:
                    self.meta["held_info"] = int(self.meta.get("held_info") or 0) + 1
                    self._save_meta()
                return
            code = item_code(it)
            self._set(it, batched_at=now)   # 攒着等合成一张，不是没送达：resend_pending 别再单发一遍
            with self._lock:
                q = [x for x in self.meta.get("decide_q") or [] if not (x["code"] == code and x["text"] == text)]
                q.append({"code": code, **entry})
                self.meta["decide_q"] = q[-40:]
                self._save_meta()
            self.flush_batch(now)
            return
        self._log_dm(now)
        box = list(self.ap(it).get("outbox") or [])
        if text not in [m["text"] for m in box]:
            box.append(entry)
        self._set(it, outbox=box[-5:])
        self._deliver(it, now)

    def _entry(self, it: dict, text: str, now: float, kind: str) -> dict:
        """发件箱 / 攒卡里的一条私聊。要你拍板的记下当时的阶段和「决定」快照（_mark），真正发出前拿来比。"""
        x: dict = {"text": text, "at": now}
        if kind == "decide":
            ap = self.ap(it)
            x.update(kind="decide", stage=ap.get("stage") or "", mark=self._mark(ap))
        return x

    @staticmethod
    def _mark(ap: dict) -> list:
        """批准、主人改决定、重新分诊都会改这几个时间：快照对不上，就是这条私聊发出前已经有了新决定。"""
        return [ap.get("approved_at"), ap.get("owner_override"), ap.get("triaged_at")]

    def _still_open(self, x: dict) -> bool:
        """一条要你拍板的私聊，在真正发出那一刻还用不用问你。条目已经有了决定就不问：批了（/做、静默自动开工、
        决策 agent）、否了、开工了 / 出了 PR（阶段变了）、主人改过决定、又分诊出了新卡。
        12-07 主人 13:27、13:33 已经 /做 58、/做 60，13:56 的攒卡又把这两件列成待拍板，主人只好再批一遍；
        15:44 那张又列了 15:00 就批过的 FB-71。"""
        it = self._resolve_target(x.get("code") or "")[0]
        if it is None or it.get("status") in ("ignored", "fixed", "answered"):
            return False
        if self._external_claimer(it) or self._externally_resolved(it):
            return False
        ap = self.ap(it)
        if ap.get("hands_off") or ap.get("stage") in ("handed_off", "external_done"):
            return False
        at = float(x.get("at") or 0)
        mark = x.get("mark")
        if isinstance(mark, list):
            if mark != self._mark(ap):
                return False
        elif max(float(ap.get("approved_at") or 0), float(ap.get("owner_override") or 0)) >= at:
            return False   # 上线前攒下的没有快照，按时间比
        stage0 = x.get("stage")
        if stage0 == "triaged" or (stage0 is None and TRIAGE_CARD_RE.match(x.get("text") or "")):
            return (ap.get("stage") == "triaged" and not ap.get("go") and not ap.get("rejected")
                    and not ap.get("coalesced_to") and ap.get("decided") not in ("go", "skip")
                    and float(ap.get("triaged_at") or 0) <= at)
        if stage0 is not None:
            return (ap.get("stage") or "") == stage0
        return ap.get("stage") not in ("merged", "released", "closed")

    def stashed_text(self, ref: dict, text: str) -> str:
        """时段外交给主人提醒暂存的要你拍板的私聊，到点汇总发出前（assist.flush_owner_notify）再核一遍：
        已经有决定的不发（返回空串），攒卡只留还没定的那几件。"""
        if isinstance(ref.get("batch"), list):
            items = [x for x in ref["batch"] if self._still_open(x)]
            if len(items) == len(ref["batch"]):
                return text
            return self._batch_text(items, int(ref.get("info") or 0)) if items else ""
        return text if self._still_open(ref) else ""

    def _deliver(self, it: dict, now: float | None = None) -> None:
        code = item_code(it)
        box = list(self.ap(it).get("outbox") or [])
        keep = [m for m in box if m.get("kind") != "decide" or self._still_open({**m, "code": code})]
        if len(keep) != len(box):   # 补发前再核一遍：已经批了、否了的卡不再发
            self._set(it, outbox=keep)

        def put(box: list, sent: float | None, queued: bool = False) -> None:
            if queued:   # 时段外只是进了主人提醒暂存，人还没看到：到点发出后才开始算「自动开工等待」
                self._set(it, outbox=box, card_queued_at=sent)
            else:
                self._set(it, outbox=box, **({"notified_at": sent} if sent else {}))
        self._send_box(code, lambda: self.ap(it).get("outbox") or [], put, now,
                       ref_of=lambda m: {**m, "code": code} if m.get("kind") == "decide" else None)

    # ---- 私聊多了就攒卡 ----
    @staticmethod
    def _card_kind(ap: dict) -> str:
        """分诊卡：要你定的（先问你、高风险）是 decide；直接修、决策代理已定、你已经批过、回复就行、要群友补信息是 info。"""
        if ap.get("decided_go") or ap.get("rejected") or ap.get("go"):
            return "info"
        risk = str((ap.get("triage") or {}).get("risk") or "")
        return "decide" if ap.get("gate") == "propose" or risk == "high" else "info"

    def _feed(self, it: dict | None, text: str, now: float, kind: str) -> None:
        with self._lock:
            feed = list(self.meta.get("feed") or [])
            feed.append({"at": now, "code": item_code(it) if it else "", "text": text[:800], "kind": kind})
            self.meta["feed"] = feed[-FEED_KEEP:]
            self._save_meta()

    def _log_dm(self, now: float) -> None:
        with self._lock:
            self.meta["dm_log"] = [t for t in self.meta.get("dm_log") or [] if t > now - 86400] + [now]
            self._save_meta()

    def dm_mode(self) -> str:
        m = self.b.cfg.get("autopilot_dm_mode") or "auto"
        return m if m in DM_MODES else "auto"

    def dm_24h(self, now: float | None = None) -> int:
        now = now or time.time()
        return sum(1 for t in self.meta.get("dm_log") or [] if t > now - 86400)

    def batching(self, now: float | None = None) -> bool:
        mode = self.dm_mode()
        if mode != "auto":
            return mode == "batch"
        return self.dm_24h(now) >= int(self.b.cfg.get("autopilot_batch_at") or 15)

    @staticmethod
    def _batch_text(q: list[dict], info: int) -> str:
        head = f"🤖 自动驾驶攒了 {len(q)} 件要你拍板" + (f"（另有 {info} 条进展记在管理台「自动驾驶」页）" if info else "") + "："
        lines = [head]
        for i, x in enumerate(q, 1):
            body = x["text"].replace("🤖 ", "", 1).strip().splitlines()
            lines.append(f"{i}. " + "\n   ".join(body[:5])[:400])
        lines.append("逐件回：/做 编号、/别做 编号（几条一起：/做 58 60）、合并 #PR号；/为什么 编号 看细节，/autopilot 看全部。")
        return "\n\n".join(lines)

    def _batch_entry(self, items: list[dict], info: int, at: float) -> dict:
        return {"text": self._batch_text(items, info), "at": at, "codes": sorted({x["code"] for x in items}),
                "items": items, "info": info}

    def flush_batch(self, now: float | None = None, force: bool = False) -> int:
        """攒着的 decide 够 BATCH_MAX 件、或最早那件等了 BATCH_WAIT，就合成一张卡发出（force 立刻发）。
        合卡前先去掉已经有决定的（_still_open）。返回这张卡列了几件，没发是 0。"""
        now = now or time.time()
        with self._lock:
            raw = list(self.meta.get("decide_q") or [])
            q = [x for x in raw if self._still_open(x)]
            if len(q) != len(raw):
                self.meta["decide_q"] = q
                self._save_meta()
            if not q:
                return 0
            if not force and len(q) < BATCH_MAX and now - min(x["at"] for x in q) < BATCH_WAIT:
                return 0
            take, rest = q[:BATCH_CARD_ITEMS], q[BATCH_CARD_ITEMS:]
            info = int(self.meta.get("held_info") or 0)   # 攒卡期间没私聊的进展
            box = list(self.meta.get("batch_outbox") or [])
            box.append(self._batch_entry(take, info, now))
            self.meta.update(batch_outbox=box[-5:], decide_q=rest, batch_sent_at=now, held_info=0)
            self._save_meta()
        self._log_dm(now)
        self._deliver_batch(now)
        return len(take)

    def _deliver_batch(self, now: float | None = None) -> None:
        with self._lock:   # 真正发出前再核一遍：合卡之后（发送失败等重试、时段外等到点）才批的也去掉
            box = list(self.meta.get("batch_outbox") or [])
            fresh = []
            for m in box:
                if not isinstance(m.get("items"), list):
                    fresh.append(m)
                    continue
                items = [x for x in m["items"] if self._still_open(x)]
                if items:
                    fresh.append(m if len(items) == len(m["items"])
                                 else self._batch_entry(items, int(m.get("info") or 0), m["at"]))
            if fresh != box:
                self.meta["batch_outbox"] = fresh
                self._save_meta()

        def get() -> list:
            return list(self.meta.get("batch_outbox") or [])

        def put(box: list, sent: float | None, queued: bool = False) -> None:
            with self._lock:
                old = list(self.meta.get("batch_outbox") or [])
                self.meta["batch_outbox"] = box
                self._save_meta()
            for m in old:
                if m in box:
                    continue
                for code in m.get("codes") or []:
                    it, _ = self._resolve_target(code)
                    if it is not None:
                        self._set(it, **({"card_queued_at": sent} if queued else {"notified_at": sent}))
        self._send_box("decide-batch", get, put, now,
                       ref_of=lambda m: ({"batch": m["items"], "info": int(m.get("info") or 0)}
                                         if isinstance(m.get("items"), list) else None))

    def notice(self, text: str, now: float | None = None) -> None:
        """不属于某条反馈的私聊（beta 车次），同样先进持久发件箱。"""
        now = now or time.time()
        with self._lock:
            box = list(self.meta.get("outbox") or [])
            if text not in [m["text"] for m in box]:
                box.append({"text": text, "at": now})
            self.meta["outbox"] = box[-10:]
            self._save_meta()
        self._deliver_meta(now)

    def _deliver_meta(self, now: float | None = None) -> None:
        def put(box: list, sent: float | None, queued: bool = False) -> None:
            with self._lock:
                self.meta["outbox"] = box
                self._save_meta()
        self._send_box("beta", lambda: list(self.meta.get("outbox") or []), put, now)

    def _send_box(self, key: str, get, put, now: float | None = None, ref_of=None) -> None:
        from . import outreach
        from .sending import SendJob

        now = now or time.time()
        if key in self._sending or not get():
            return
        window = (self.b.cfg.get("owner_notify_hours") or "").strip()
        if window and not outreach.in_window(window, now):
            for m in get():   # 时段外交给主人提醒的持久暂存，到点汇总发
                ref = ref_of(m) if ref_of else None
                if ref:   # 要你拍板的带上出处，到点发出前再核一遍（stashed_text）
                    self.b.notify_owner(m["text"], now, ref=ref)
                else:
                    self.b.notify_owner(m["text"], now)
            put([], now, queued=True)
            return
        self._sending.add(key)

        def go():
            try:
                for m in list(get()):
                    job = self.b.send(SendJob(chat=self.b.owner_chat(), text=m["text"], source="control"))
                    if not job.ok:
                        log.warning("自动驾驶私聊（%s）没发出去：%s（Mac 下次来领活时重试）", key, job.error)
                        return
                    put([x for x in get() if x["text"] != m["text"]], now)
            except Exception as e:
                log.warning("自动驾驶私聊（%s）出错：%s", key, e)
            finally:
                self._sending.discard(key)

        if self.sync_send:
            go()
        else:
            threading.Thread(target=go, name=f"autopilot-dm-{key}", daemon=True).start()

    def _all_items(self) -> list[dict]:
        return list(self.b.feedback.items) + self._all_gh_views()

    def awaiting(self, now: float | None = None, within: float = AWAIT_SEC) -> list[dict]:
        """等主人回 /做 /别做 的分诊卡（先问你、决策 agent 说要你定），最近发出的在前。
        主人在私聊里只回「做」「按你推荐来」「别做」时就对应这些卡。"""
        now = now or time.time()
        out = []
        for it in self._all_items():
            ap = self.ap(it)
            if (ap.get("stage") != "triaged" or ap.get("go") or ap.get("rejected") or ap.get("coalesced_to")
                    or ap.get("hands_off") or self._external_claimer(it) or self._externally_resolved(it)):
                continue
            d = ap.get("decided")
            if not (d == "hold" or (ap.get("gate") == "propose" and d not in ("go", "skip"))):
                continue
            at = float(ap.get("notified_at") or ap.get("card_queued_at") or 0)
            if at and now - at <= within:
                out.append((at, it))
        return [it for _, it in sorted(out, key=lambda x: -x[0])]

    def card_at(self, it: dict) -> float:
        ap = self.ap(it)
        return float(ap.get("notified_at") or ap.get("card_queued_at") or 0)

    def resend_pending(self, now: float | None = None) -> int:
        now = now or time.time()
        n = 0
        for it in self._all_items():
            ap = self.ap(it)
            # 发件箱上线前分诊、没送达的补一张；攒卡里等着合成一张的、已经批了否了的不算
            # （12-07 FB-58、FB-60 分诊完在这里先单发了一遍，13:56 的攒卡又列了一遍）
            if (ap.get("stage") == "triaged" and not ap.get("notified_at") and not ap.get("outbox")
                    and not ap.get("card_queued_at") and (ap.get("triaged_at") or 0) > now - 86400
                    and float(ap.get("batched_at") or 0) < float(ap.get("triaged_at") or 0)
                    and not ap.get("go") and not ap.get("rejected")
                    and not ap.get("hands_off") and not self._external_claimer(it)
                    and not self._externally_resolved(it)):
                self._set(it, outbox=[self._entry(it, self.card(it, ap), now, self._card_kind(ap))])
            box = self.ap(it).get("outbox") or []
            if box and now - min(m.get("at", 0) for m in box) > 60:
                self._deliver(it, now)
                n += 1
        box = self.meta.get("outbox") or []
        if box and now - min(m.get("at", 0) for m in box) > 60:
            self._deliver_meta(now)
            n += 1
        if self.flush_batch(now):
            n += 1
        box = self.meta.get("batch_outbox") or []
        if box and now - min(m.get("at", 0) for m in box) > 60:
            self._deliver_batch(now)
            n += 1
        return n

    # ---- PR 通知没回复就自动合并 ----
    def merge_wait(self) -> int:
        try:
            return max(0, int(self.b.cfg.get("autopilot_merge_wait") or 0))
        except (TypeError, ValueError):
            return 0

    def silence_merge(self, now: float | None = None) -> list[int]:
        """要你回「合并」的 PR 通知送到后等够「自动合并等待」秒没回复：叫 Mac 开 GitHub 自动合并（CI 全过才合）。"""
        now = now or time.time()
        wait = self.merge_wait()
        if not wait or self.mode() == "off":
            return []
        due = []
        for it in self._all_items():
            ap = self.ap(it)
            if (ap.get("stage") != "pr" or not ap.get("silence_merge") or ap.get("auto_merge") or ap.get("merge_go")
                    or ap.get("merge_hold") or ap.get("rejected") or ap.get("hands_off") or ap.get("outbox")
                    or self._external_claimer(it) or self._externally_resolved(it)):
                continue
            seen = self.seen_at(it, now)
            if not seen or seen < (ap.get("finished_at") or 0) or now - seen < wait:
                continue
            self._set(it, merge_go=True)
            due.append(it["id"])
        return due

    def _resolve_target(self, token: str) -> tuple[dict | None, str]:
        """解析目标编号：51 / FB-51 查群反馈；GH-123 / #123 优先查仓库 issue，也兼容未加前缀的 issue 号。"""
        s = (token or "").strip()
        if not s:
            return None, ""
        m_gh = re.fullmatch(r"(?:gh-?|issue-?|i)(\d+)", s, re.I)
        if m_gh:
            num = int(m_gh.group(1))
            return self.get_gh(num), gh_code(num)
        m_fb = re.fullmatch(r"fb-?(\d+)", s, re.I)
        if m_fb:
            iid = int(m_fb.group(1))
            return self.b.feedback.get(iid), fb.fb_code(iid)
        m_hash = re.fullmatch(r"#(\d+)", s)
        if m_hash:
            num = int(m_hash.group(1))
            gh = self.get_gh(num)
            if gh is not None:
                return gh, gh_code(num)
            return self.b.feedback.get(num), fb.fb_code(num)
        if s.isdigit():
            num = int(s)
            hit = self.b.feedback.get(num)
            if hit is not None:
                return hit, fb.fb_code(num)
            gh = self.get_gh(num)
            if gh is not None:
                return gh, gh_code(num)
            return None, fb.fb_code(num)
        return None, ""

    def _dup_busy(self, it: dict) -> str:
        """同一个问题的另一条（群反馈 ↔ 仓库 issue）已经在做或做完了，返回它的编号，免得两边各修一遍。"""
        mine = item_code(it)
        is_gh = it.get("source") == "github"
        cands: list = []
        dup = str((self.ap(it).get("triage") or {}).get("duplicate_of") or "")
        for tok in re.findall(r"(?:FB-|GH-|#)\d+", dup, re.I):
            cands.append(self._resolve_target(tok)[0])
        if is_gh:
            cands += [f for f in self.b.feedback.items if int(f.get("issue") or 0) == int(it["id"])]
        elif it.get("issue"):
            cands.append(self.get_gh(int(it["issue"])))
        for c in cands:
            if not c or item_code(c) == mine:
                continue
            a = self.ap(c)
            if self._external_claimer(c) or self._externally_resolved(c):
                return item_code(c)
            if a.get("stage") in ("running", "pr", "merged", "released", "handed_off", "external_done"):
                return item_code(c)
            if a.get("go") or a.get("stage") == "approved":
                other_gh = c.get("source") == "github"
                if (is_gh and not other_gh) or (is_gh == other_gh and int(c["id"]) < int(it["id"])):
                    return item_code(c)
        return ""

    def work_brief(self, now: float | None = None) -> str:
        """/任务 用：自动驾驶这会儿在做和排着的（一行）。"""
        now = now or time.time()
        items = self._all_items()
        by: dict[str, list[str]] = {}
        for it in items:
            st = self.ap(it).get("stage") or ""
            if st in ("running", "approved", "pr"):
                by.setdefault(st, []).append(item_code(it))
        parts = [f"{STAGE_WORDS[k]} {'、'.join(v[:6])}" for k, v in by.items() if v]
        return "自动驾驶：" + ("；".join(parts) if parts else "没有在跑的") + "（/为什么 编号 看来龙去脉）"

    def explain(self, ref: str) -> str:
        """「为什么没修 / 为什么这么分诊」：把条目在自动驾驶里每一步的结论和理由按顺序摆出来（只用记录，不推测）。"""
        it, label = self._resolve_target(ref)
        if not label:
            return "用法：/为什么 51（或 FB-51、GH-1234）"
        if not it:
            return f"没有 {label}"
        ap = self.ap(it)
        code = item_code(it)
        t = ap.get("triage") or {}
        when = lambda k: time.strftime("%m-%d %H:%M", time.localtime(float(ap[k])))  # noqa: E731
        lines = [f"{code}「{_clip(it.get('title'), 60)}」：" + STAGE_WORDS.get(ap.get("stage") or "", "还没进自动驾驶")]
        if not ap.get("triaged_at"):
            why = []
            if self.mode() == "off":
                why.append("自动驾驶关着")
            if it.get("status") in ("fixed", "answered", "ignored"):
                why.append(f"条目状态是 {it.get('status')}，不需要修")
            last = float(it.get("last_seen") or it.get("updated_at") or 0)
            if last and last < time.time() - TRIAGE_DAYS * 86400:
                why.append(f"最近 {TRIAGE_DAYS} 天没动静，不分诊旧反馈")
            lines.append("还没分诊" + ("：" + "；".join(why) if why else "，排在队列里等下一轮"))
            return "\n".join(lines)
        meta = "、".join(f"{zh}{LEVELS.get(t.get(k), SIZES.get(t.get(k), t.get(k)))}" for k, zh in
                         (("risk", "风险"), ("effort", "工作量"), ("severity", "严重度")) if t.get(k))
        lines.append(f"分诊（{when('triaged_at')}，{ap.get('model') or '模型'}）：{KINDS.get(t.get('kind'), t.get('kind') or '')}"
                     + (f"，{meta}" if meta else "") + (f"，可验证性 {t['verifiable']}" if t.get("verifiable") else "")
                     + f"；建议「{DECISIONS.get(t.get('decision'), t.get('decision') or '?')}」")
        if t.get("root_cause") or t.get("reason"):
            lines.append("  判断：" + _clip(t.get("root_cause") or t.get("reason"), 240))
        gate = ap.get("gate") or ""
        why = ap.get("gate_why") or []
        why = "；".join(str(x) for x in why) if isinstance(why, list) else str(why)
        lines.append(f"闸门：{DECISIONS.get(gate, gate or '?')}" + (f"（{_clip(why, 200)}）" if why else ""))
        if ap.get("decided"):
            lines.append(f"决策代理：{ {'go': '开工', 'skip': '不做', 'hold': '等你拍板'}.get(ap['decided'], ap['decided'])}"
                         + (f"——{_clip(ap.get('decided_reason'), 200)}" if ap.get("decided_reason") else ""))
        if ap.get("owner_override"):
            kind = {"no": "/别做", "hold": "/别合", "go": "/做"}.get(ap.get("owner_override_kind"), "手动改了决定")
            lines.append(f"你：{when('owner_override')} {kind}")
        src = approval_source(ap)
        if src and (ap.get("go") or ap.get("stage") not in ("triaged", "reopened", None)):
            lines.append("开工批准：" + {"owner_command": "你 /做", "decision_agent": "决策 agent 判的",
                                       "silence_auto_go": "卡片没回复按推荐方案自动开工",
                                       "auto_fix_rule": "规则放行直接修"}[src])
        if ap.get("pr"):
            ci = int(ap.get("ci_rounds") or 0)
            lines.append(f"PR #{ap['pr']}：CI 自动处理 {ci} 轮（重跑 {int(ap.get('ci_reruns') or 0)}、改代码 {int(ap.get('ci_fixes') or 0)}）"
                         + (f"；最近一次：{_clip(ap.get('ci_last'), 120)}" if ap.get("ci_last") else ""))
        if ap.get("decided_merge"):
            lines.append(f"合并决定：{ap['decided_merge']}" + (f"——{_clip(ap.get('decided_reason'), 160)}"
                                                               if ap.get("decided_merge") != ap.get("decided") else ""))
        if ap.get("merge_hold"):
            lines.append("合并：拦着，等你回「合并」")
        ext = self._external_claimer(it) or ap.get("hands_off_by")
        if ext and (ap.get("hands_off") or ap.get("stage") == "handed_off"):
            lines.append(f"外部接管：{ext} 处理中，自动驾驶已让路")
        if ap.get("external_pr"):
            lines.append(f"外部代理已修完：PR #{ap['external_pr']}")
        if ap.get("superseded_pr"):
            lines.append(f"已作废的自动驾驶 PR：#{ap['superseded_pr']}（其他代理已接管/修完）")
        if ap.get("stuck") or ap.get("error"):
            lines.append("卡住：" + _clip(ap.get("stuck") or ap.get("error"), 200))
        return "\n".join(lines)

    def hold_merge(self, arg: str) -> str:
        parts = arg.strip().split()
        it, label = self._resolve_target(parts[0]) if parts else (None, "")
        if not label:
            return "用法：/别合 51（或 FB-51、#1234、GH-1234）"
        if not it:
            return f"没有 {label}"
        code = item_code(it)
        ap = self.ap(it)
        if ap.get("stage") != "pr":
            return f"{code} 现在没有等合并的 PR。"
        self._set(it, merge_hold=True, merge_go=False, owner_override=time.time(), owner_override_kind="hold",
                  **({"disable_auto_merge": True} if ap.get("auto_merge") else {}))
        if ap.get("auto_merge"):
            return f"好，已拦下 {code} 的 PR #{ap.get('pr')}，Mac 守护进程下一轮自动关掉 GitHub 自动合并。"
        return f"好，{code} 的 PR #{ap.get('pr')} 不自动合并，等你回「合并」。"

    def release_merge(self, arg: str) -> str:
        """主人放行已拦下的 PR：清掉合并保持和 hands-off，记成已开自动合并。
        GitHub 上的自动合并由代办的会话自己开（gh pr merge --auto），守护进程不再去关它、也不拿旧审查 sha 重开。"""
        parts = arg.strip().split()
        it, label = self._resolve_target(parts[0]) if parts else (None, "")
        if not label:
            return "用法：给 51（或 FB-51、#1234、GH-1234）"
        if not it:
            return f"没有 {label}"
        code = item_code(it)
        ap = self.ap(it)
        if ap.get("stage") != "pr":
            return f"{code} 现在没有等合并的 PR。"
        now = time.time()
        self._set(it, merge_hold=False, merge_go=False, disable_auto_merge=False, rejected=False,
                  hands_off=None, hands_off_by=None, auto_merge=True, auto_merge_at=now,
                  owner_override=now, owner_override_kind="merge")
        return f"好，{code} 的 PR #{ap.get('pr')} 放行了，GitHub 自动合并开着就 CI 全过后合。"

    # ---- 没回复就自动开工 ----
    def auto_go_wait(self) -> int:
        try:
            return max(0, int(self.b.cfg.get("autopilot_auto_go") or 0))
        except (TypeError, ValueError):
            return 0

    def seen_at(self, it: dict, now: float) -> float:
        """卡片真正到主人微信的时间；时段外暂存的，进入通知时段后才算送到。"""
        from . import outreach
        ap = self.ap(it)
        if ap.get("notified_at"):
            return ap["notified_at"]
        if ap.get("card_queued_at"):
            window = (self.b.cfg.get("owner_notify_hours") or "").strip()
            if not window or outreach.in_window(window, now):
                self._set(it, notified_at=now)
                return now
        return 0

    def auto_go(self, now: float | None = None) -> list[int]:
        """「先问你」（和只分诊模式下的「直接修」）卡片送到后等够「自动开工等待」秒没回复，按分诊推荐方案开工。"""
        now = now or time.time()
        wait = self.auto_go_wait()
        if not wait or self.mode() == "off":
            return []
        started = []
        for it in self._all_items():
            ap = self.ap(it)
            if (ap.get("stage") != "triaged" or ap.get("go") or ap.get("rejected") or ap.get("decided") == "hold"
                    or ap.get("author_capped") or ap.get("hands_off")
                    or self._external_claimer(it) or self._externally_resolved(it)
                    or ap.get("gate") not in ("auto_fix", "propose")
                    or it.get("status") not in ("new", "known", "reopened")):
                continue
            if ap.get("gate") == "auto_fix" and self.mode() in FIXING:
                continue   # 本来就会自动修
            if self._dup_busy(it):
                continue
            seen = self.seen_at(it, now)
            if not seen or now - seen < wait:
                continue
            ref = item_cmd_ref(it)
            self._set(it, go=True, auto_go=True, stage="approved", approved_by="silence_auto_go", approved_at=now,
                      note=self._go_note(ap, "", "主人没回复", always=True))
            self._notify(it, f"🤖 {item_code(it)} 等了 {_dur(wait)}没回复，按推荐方案开工了：{it.get('title', '')}\n"
                             f"不想做回 /别做 {ref}（正在跑的这一轮会做完，不会自动合并）", now, kind="info")
            started.append(it["id"])
        return started

    # ---- 文案 ----
    def card(self, it: dict, ap: dict) -> str:
        t = ap.get("triage") or {}
        is_gh = it.get("source") == "github"
        code = item_code(it)
        ref = item_cmd_ref(it)
        gate = ap.get("gate") or "propose"
        head = f"🤖 {code} 分诊：{DECISIONS.get(gate, gate)}"
        if ap.get("decided") == "go" and gate != "auto_fix":     # 决策 agent 已经判了做：别再写「先问你」
            head = f"🤖 {code} 分诊：已开工（决策 agent 判的）"
        elif ap.get("decided") == "skip":
            head = f"🤖 {code} 分诊：不做（决策 agent 判的）"
        elif ap.get("go") and not ap.get("rejected"):     # 分诊出来之前你已经 /做 了（12-07 FB-71、FB-72）
            head += "（你已经 /做 过）"
        wait = self.auto_go_wait()
        later = f"，{_dur(wait)}没回复就按推荐方案自动开工" if wait else ""
        if gate == "auto_fix" and self.mode() not in FIXING and not ap.get("go"):
            head += f"（当前模式只分诊，回 /做 {ref} 开工{later}）"
        bits = [KINDS.get(t.get("kind", ""), t.get("kind", "")), f"风险{LEVELS.get(t.get('risk', ''), '?')}",
                f"改动{SIZES.get(t.get('effort', ''), '?')}", f"把握 {int(round(t.get('confidence', 0) * 100))}%"]
        if t.get("product_call"):
            bits.append("涉及取舍")
        sub = f"{it.get('title', '')}（GitHub @{it.get('author') or '?'}）" if is_gh else f"{it.get('title', '')}（提到 {it.get('count', 1)} 次）"
        lines = [head, sub, "判断：" + "，".join(b for b in bits if b)]
        if is_gh and it.get("html_url"):
            lines.append(it["html_url"])
        if t.get("duplicate_of"):
            lines.append(f"重复：{t['duplicate_of']}")
        if t.get("fixed_in"):
            lines.append(f"已修：{t['fixed_in']}")
        if t.get("route") == "official-plugin":
            lines.append("🔌 产品路由：建议作为浮屿 v3 插件扩展，不塞入主窗口核心设置")
        if t.get("reason"):
            lines.append(f"理由：{_clip(t['reason'], 160)}")
        if gate != t.get("decision") and ap.get("gate_why"):
            lines.append("规则拦下：" + "；".join(ap["gate_why"]))
        plan = t.get("plan") or []
        if plan and gate in ("auto_fix", "propose"):
            more = f"\n（共 {len(plan)} 步）" if is_gh else f"\n（共 {len(plan)} 步，/fb {it['id']} 看全部）"
            lines.append("方案：\n" + "\n".join(f"{i}. {_clip(p, 70)}" for i, p in enumerate(plan[:3], 1))
                         + (more if len(plan) > 3 else ""))
        if t.get("question") and gate == "needs_info":
            lines.append(("建议在 issue 里问：" if is_gh else "建议在群里问：") + str(t["question"]))
        if t.get("reply_draft") and gate in ("reply", "needs_info"):
            lines.append(("issue 回复草稿：" if is_gh else "群回复草稿：") + str(t["reply_draft"]))
        d = ap.get("decided")
        if d:
            lines.append(f"🧠 决策 agent：{VERDICTS.get(d, d)}。{ap.get('decided_reason') or ''}"
                         + (f"\n选的方案：{ap['decided_choice']}" if d == "go" and ap.get("decided_choice") else ""))
        if ap.get("coalesced_to"):
            lines.append(f"🔗 已自动并轨至同源任务 {ap['coalesced_to']} 统一修复与发版回帖，无需重复开工")
        elif d == "go":
            lines.append(f"已排队开工，出了 PR 告诉你；不想做回 /别做 {ref}")
        elif ap.get("go") and not ap.get("rejected"):
            lines.append(f"已按你的 /做 排队开工，出了 PR 告诉你；不想做回 /别做 {ref}")
        elif d == "skip":
            lines.append(f"不做了；要做回 /做 {ref}")
        elif d == "hold":
            lines.append(f"这条要你定：回 /做 {ref} 开工（可带补充说明），/别做 {ref} 跳过")
        elif gate == "propose":
            lines.append(f"回 /做 {ref} 开工（可带补充说明），/别做 {ref} 跳过" + later)
        elif gate == "auto_fix" and self.mode() in FIXING:
            tail = "，CI 过了自动合并" if self.mode() in ("merge", "beta") else ""
            lines.append(f"已排队自动修，出了 PR 告诉你{tail}；不想修回 /别做 {ref}")
        return "\n".join(lines)

    def _pr_text(self, it: dict, ap: dict) -> str:
        code = item_code(it)
        ref = item_cmd_ref(it)
        lines = [f"🤖 {code} 出了 draft PR #{ap.get('pr')}：{it.get('title', '')}"]
        if ap.get("tests"):
            lines.append(f"自测：{ap['tests']}")
        if ap.get("review"):
            lines.append(f"交叉审查：{ap['review']}")
        if ap.get("visual_url"):
            lines.append(f"视觉对比（左 main / 右 PR）：{ap['visual_url']}")
        if ap.get("pr_url"):
            lines.append(ap["pr_url"])
        if ap.get("decided_merge"):
            lines.append(f"🧠 决策 agent：{VERDICTS.get(ap['decided_merge'], ap['decided_merge'])}。{ap.get('decided_reason') or ''}")
        if ap.get("auto_merge"):
            lines.append("已开自动合并：CI 全过就合，合上了告诉你；不想合就在 GitHub 上关掉自动合并或关 PR。")
        else:
            lines.append("看过没问题回「合并」。" + (f"（没开自动合并：{ap['why_manual']}）" if ap.get("why_manual") else ""))
            if ap.get("silence_merge"):
                lines.append(f"{_dur(self.merge_wait())}没回复就开自动合并（CI 全过才合）；不想合回 /别合 {ref}")
        return "\n".join(lines)

    # ---- 主人指令 ----
    def command(self, arg: str) -> str:
        a = arg.strip()
        low = a.lower()
        if low in ("", "状态", "status"):
            return self.status()
        if low in ("暂停", "pause", "off", "关", "关闭"):
            if self.mode() != "off":
                self.meta["prev_mode"] = self.mode()
                self._save_meta()
            self.b.cfg.set("autopilot_mode", "off")
            return "自动驾驶已暂停（正在跑的那条做完当前一步就停）。/autopilot 恢复"
        if low in ("恢复", "resume", "on", "开"):
            prev = self.meta.get("prev_mode") or "triage"
            self.b.cfg.set("autopilot_mode", prev)
            return f"自动驾驶已恢复：{MODES[prev]}"
        if low in ("拍板", "卡片", "batch", "decide"):
            n = self.flush_batch(force=True)
            return f"攒着的 {n} 件现在合成一张发给你。" if n else "没有攒着要你拍板的。"
        parts = a.split(maxsplit=1)
        if parts[0] in ("模式", "mode") and len(parts) == 2:
            want = parts[1].strip()
            for k, zh in MODES.items():
                if want in (k, zh):
                    self.b.cfg.set("autopilot_mode", k)
                    return f"自动驾驶模式：{zh}"
            return "模式只能是：" + " / ".join(f"{k}（{v}）" for k, v in MODES.items())
        return ("用法：/autopilot [状态|暂停|恢复|拍板|模式 off/triage/pr/merge/beta]；/做 N 或 #issue 批准开工；/别做 N 跳过；"
                "拍板 = 把攒着要你定的现在合成一张卡发来")

    def status(self, now: float | None = None) -> str:
        now = now or time.time()
        items = self._all_items()
        recent = [it for it in items if (self.ap(it).get("triaged_at") or 0) > now - 7 * 86400]
        by_gate: dict[str, int] = {}
        for it in recent:
            g = self.ap(it).get("gate") or "?"
            by_gate[g] = by_gate.get(g, 0) + 1
        running = [item_code(it) for it in items if self.ap(it).get("stage") == "running"]
        waiting = [item_code(it) for it in items
                   if self.ap(it).get("gate") == "propose" and not self.ap(it).get("go")
                   and not self.ap(it).get("rejected") and self.ap(it).get("stage") == "triaged"
                   and it.get("status") != "ignored"]
        prs = [f"{item_code(it)}→#{self.ap(it)['pr']}" + ("（自动合并中）" if self.ap(it).get("auto_merge") else "")
               for it in items
               if self.ap(it).get("stage") == "pr" and (self.ap(it).get("finished_at") or 0) > now - 7 * 86400]
        merged = [f"{item_code(it)}→#{self.ap(it)['pr']}" for it in items if self.ap(it).get("stage") == "merged"]
        cap = self.daily_cap(now)
        health = self.health_metrics(now)
        lines = [f"自动驾驶：{MODES[self.mode()]}；今天开工 {self.started_today(now)}/{cap}（24h 出 PR {health['prs_24h']}，合并 {health['merged_24h']}）",
                 "近 7 天分诊：" + ("，".join(f"{DECISIONS.get(k, k)} {v}" for k, v in by_gate.items()) or "无"),
                 f"健康度（Slop Meter）：首轮 CI 绿灯 {int(round(health['ci_first_pass_rate_7d'] * 100))}%"
                 f"，重开/回退率 {int(round(health['slop_rate_7d'] * 100))}%"
                 + (f"，均耗时 {health['avg_cycle_min_7d']}m（均 {health['avg_rounds_7d']} 轮）" if health.get("avg_cycle_min_7d") else ""),
                 f"CI 没首轮过的 PR：只是重跑抖动 {health['ci_rerun_only_7d']}，改代码修 {health['ci_code_fix_7d']}；"
                 f"你推翻的决定 {health['owner_override_7d']}/{health['triaged_7d']}"
                 + (f"；反馈人确认好了 {int(round(health['confirm_rate_30d'] * 100))}%（30 天回访 {health['confirm_asked_30d']} 条）"
                    if health.get("confirm_rate_30d") is not None else
                    (f"；30 天回访 {health['confirm_asked_30d']} 条，还没人回" if health.get("confirm_asked_30d") else ""))]
        qb = self.quota_brief(now)
        if qb:
            lines.append(qb)
        pend = sum(1 for x in self.meta.get("decide_q") or [] if self._still_open(x))
        lines.append(f"私聊：{DM_MODES[self.dm_mode()]}（近 24 小时 {self.dm_24h(now)} 条"
                     + ("，现在攒成一张发" if self.batching(now) else "") + (f"，攒着 {pend} 件待发" if pend else "") + "）")
        if health["cooled_modules"]:
            lines.append("❄️ 冷却冻结自动合并模块：" + "、".join(health["cooled_modules"]))
        if running:
            lines.append("在修：" + "、".join(running))
        if waiting:
            lines.append("等你拍板：" + "、".join(waiting))
        if prs:
            lines.append("出了 PR：" + "、".join(prs))
        if merged:
            lines.append("已合并、等发版：" + "、".join(merged))
        if self.mode() == "beta":
            last = self.meta.get("beta_last") or {}
            when = time.strftime("%m-%d %H:%M", time.localtime(last["at"])) if last.get("at") else ""
            zh = {"started": "发车中", "skipped": "没发", "released": "已发布", "failed": "失败"}.get(last.get("event"), "")
            lines.append(f"自动 beta：每天 {self.b.cfg.get('autopilot_beta_time') or '（没设时间）'}"
                         + (f"；上一班 {when} {zh} {last.get('tag') or ''}".rstrip() if last else ""))
        return "\n".join(lines)

    def _split_refs(self, arg: str) -> tuple[list[str], str]:
        """「/做 72 和 71」「/做 71 72」「/做 71、72」「/别做 71,72」：开头连着的编号都算，剩下的才是补充说明。
        12-07 15:00 主人回「/做 72 和 71」，「和 71」被当成 FB-72 的补充说明，FB-71 没批上，又回了一遍。"""
        s = (arg or "").strip()
        m = REF_HEAD_RE.match(s)
        if not m:
            return [], s
        refs, pos = [m.group(0)], m.end()
        while True:
            m = REF_STRONG_RE.match(s, pos)
            if not m:
                m = REF_WEAK_RE.match(s, pos)
                if m and not self._weak_ref_ok(m.group(1), s[m.end():]):
                    m = None
            if not m:
                break
            refs.append(m.group(1))
            pos = m.end()
        return refs, s[pos:].strip().lstrip(",，、;；:：。").strip()

    def _weak_ref_ok(self, tok: str, tail: str) -> bool:
        """只用空格、逗号隔开的纯数字算不算编号：后面只剩编号（或没了），或者是自动驾驶里有的条目，才算——
        免得「/做 51 3 个按钮都改」把 3 当成 FB-3 批了。带前缀的（FB-3、GH-3、#3）都算。"""
        if not tok.isdigit() or REF_TAIL_RE.fullmatch(tail):
            return True
        it = self._resolve_target(tok)[0]
        return it is not None and bool(self.ap(it).get("triaged_at") or self.ap(it).get("stage"))

    def _go_note(self, ap: dict, raw: str, who: str, always: bool = False) -> str:
        """批准开工时交给写代码 agent 的说明。主人写了就用主人的；没写（或只写了「开工」「按推荐来」），
        而分诊是「先问你」、涉及取舍或路线是官方插件时，跟静默自动开工一样写明按推荐方案、取最稳妥改动最小的，
        路线是官方插件的写明做成官方插件、不改主程序。always：静默自动开工、决策 agent 没给方案时都要写。
        12-07 FB-60：分诊建议做成浮屿 v3 官方插件、方案第一步是「与维护者确认产品落点」，主人回的「/做 60」没带说明，
        实现却改了主程序，审查又拿这点退回。"""
        if raw and not FILLER_NOTE_RE.match(raw):
            return _clip(raw, 300)
        old = str(ap.get("note") or "")
        if old and not FILLER_NOTE_RE.match(old) and GO_NOTE not in old:
            return old   # 之前 /做 带过的说明（stuck 后再 /做 不用重写）
        t = ap.get("triage") or {}
        plugin = t.get("route") == "official-plugin"
        if not (always or plugin or t.get("product_call") or ap.get("decided") == "hold"
                or "propose" in (ap.get("gate"), t.get("decision"))):
            return ""
        return f"{who}：{GO_NOTE}" + (f"；{PLUGIN_NOTE}" if plugin else "")

    def approve(self, arg: str, go: bool = True, note: str | None = None, route: str = "") -> str:
        """/做 /别做，可以一次带几条（/做 72 和 71）；note 不为 None 时 arg 只有编号（电脑上代主人执行时用）。
        route="orca"：主人说「交给 orca」，改由本机 Orca 里的 agent 写代码（见 docs/feedback-autopilot.md）。"""
        if route == "orca" and go and not self.orca_on():
            return "「交给 Orca」关着（设置「交给Orca」）。要自动驾驶自己修就回「做 编号」。"
        refs, rest = self._split_refs(arg)
        cmd = "/做" if go else "/别做"
        if not refs:
            return (f"用法：{cmd} 51（或 FB-51、#1234、GH-1234；几条一起：{cmd} 71 72）"
                    + ("，后面可以带补充说明" if go else ""))
        raw_note = (rest if note is None else note).strip()
        out = [self._approve_one(r, go, raw_note, route) for r in dict.fromkeys(refs)]
        if len(out) == 1:
            return out[0]
        return f"{cmd} {len(out)} 条：\n" + "\n".join(f"{i}. {x}" for i, x in enumerate(out, 1))

    def _approve_one(self, token: str, go: bool, raw_note: str, route: str = "") -> str:
        it, label = self._resolve_target(token)
        if not it:
            return f"没有 {label}"
        code = item_code(it)
        ap = self.ap(it)
        now = time.time()
        if not go:
            self._set(it, go=False, rejected=True, merge_hold=True, merge_go=False,
                      owner_override=now, owner_override_kind="no")
            return f"{code} 不自动处理了。" + ("（正在跑的这一轮会做完）" if ap.get("stage") == "running" else "")
        if it.get("status") == "ignored":
            return f"{code} 已忽略，先 fuxi-fb unignore {it['id']}。"
        ext = self._external_claimer(it)
        if ext:
            return f"{code} 正由 {ext} 认领处理中，自动驾驶不重复开工；要改由自动驾驶修先执行 fuxi-fb release {it['id']}。"
        if ap.get("stage") == "running":
            return f"{code} 已经在修了" + ("（在 Orca 里）。" if self.is_orca(ap) else "。")
        if ap.get("stage") == "pr":
            if ap.get("hands_off"):
                return f"{code} 的 PR #{ap.get('pr')} 现在由 {ap.get('hands_off_by') or '别的会话'} 在改，浮汐不碰这个分支。"
            if ap.get("rebase_error") and not ap.get("rebasing") and not ap.get("rebase_due") and self.mode() != "off":
                return self._retry_rebase(it, raw_note, now)
            return f"{code} 已经出了 draft PR #{ap.get('pr')}，要重做先在 GitHub 上关掉它。"
        if ap.get("stage") in ("merged", "released"):
            return f"{code} 的 PR #{ap.get('pr')} 已经合并了。"
        if it.get("status") == "fixed" or ap.get("stage") == "external_done":
            pr = it.get("agent_pr") or ap.get("external_pr") or ap.get("pr")
            return f"{code} 已经处理完成" + (f"（PR #{pr}）。" if pr else "。")
        if self.mode() == "off":
            return "自动驾驶关着，先 /autopilot 恢复。"
        if ap.get("decided") in ("skip", "hold") or (ap.get("gate") and ap.get("gate") != "auto_fix"):
            self._set(it, owner_override=now, owner_override_kind="go")
        redo = ap.get("stage") == "closed"   # PR 被关了再做：从 main 重写，旧说明和旧提交都不接着用
        self._set(
            it, go=True, rejected=False, author_capped=False, decided_go=False,
            started_at=None, stuck=None, auto_retries=0, retry_after=None,
            note=self._go_note({**ap, "note": ""} if redo else ap, raw_note, "主人回了 /做，没带说明"), stage="approved",
            approved_by="owner_command", approved_at=now, **({"fresh_start": True} if redo else {}),
            # 「交给 orca」走 Orca；普通的 /做 回到自动驾驶自己的 agy（Orca 那边卡住后主人改口「做 N」）
            impl_route="orca" if route == "orca" else None, orca=None, orca_fallback=None,
        )
        if route == "orca":
            return (f"好，{code} 交给 Orca：Mac 几分钟内开 issue、在 Orca 里起 agent 修，"
                    f"出了 PR 照常审查、合并、发 beta 回群 @ 反馈人。")
        return f"好，{code} 排上了，Mac 几分钟内开工，出了 draft PR 告诉你。"

    def _retry_rebase(self, it: dict, raw_note: str, now: float) -> str:
        """PR 自动解冲突没成、等人处理时，/做 N 再给一轮（主人带的说明记成获批范围）。
        12-07 FB-60 #1578：解完冲突的复审拿到 go=false 判成越权退回，修好批准来源后靠这条重试。"""
        ap = self.ap(it)
        code, ref, pr = item_code(it), item_cmd_ref(it), ap.get("pr")
        own = raw_note and not FILLER_NOTE_RE.match(raw_note)
        self._set(it, rebase_due=True, rebase_error=None, rejected=False, approved_by="owner_command", approved_at=now,
                  owner_override=now, owner_override_kind="go", **({"note": _clip(raw_note, 300)} if own else {}))
        msg = f"好，{code} 的 PR #{pr} 再自动解一次冲突，Mac 几分钟内开始；解完 CI 重跑，结果告诉你。"
        if not own and (ap.get("triage") or {}).get("route") == "official-plugin":
            msg += (f"\n分诊建议做成官方插件，这个 PR 改的是主程序，复审可能还会拦：要按 PR 现在的做法，"
                    f"回「/做 {ref} 就按这个 PR 改主程序」；想改成插件，先在 GitHub 关掉 PR #{pr}，再 /做 {ref}。")
        return msg
