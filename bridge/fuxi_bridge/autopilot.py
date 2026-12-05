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

import json
import logging
import os
import re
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
VERDICTS = {"go": "开工", "skip": "跳过", "hold": "要你定", "merge": "合并", "rerun": "重跑", "fix": "修",
            "give_up": "放弃"}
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
CROSS_DUP_DAYS = 14        # 跨渠道 FB-N ↔ GH-N 同故障自动绑定回看天数
CROSS_DUP_SCORE = 0.62     # 跨渠道标题 / 描述分词 Dice 重合度阈值
STALE_RUN_SEC = 3 * 3600   # 开工 3 小时没回写，当作 Mac 那边断了，可以重新领
TEXT_LIMIT = 600


def _dice_sim(a: str, b: str) -> float:
    ta, tb = fuyu_tokens(a), fuyu_tokens(b)
    if len(ta) < 3 or len(tb) < 3:
        return 0.0
    ca, cb = Counter(ta), Counter(tb)
    return (2.0 * sum((ca & cb).values())) / (len(ta) + len(tb))


def gh_code(number: int) -> str:
    return f"GH-{number}"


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
    for k in ("kind", "decision", "risk", "effort", "verifiable", "severity"):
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
        self._lock = threading.Lock()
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
            if it.get("issue") or it.get("category") == "question" or it.get("status") not in ("new", "known"):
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
            if raw.get("state") != "open":
                # 已跟踪且在 watch/merged 中的仍保留视图给 queue 的 watch/merged 用；不新领活
                continue
            user = str(raw.get("user") or "")
            if user.endswith("[bot]") or (owner and user.lower() == owner):
                continue
            labels = {str(lb).lower() for lb in raw.get("labels") or []}
            allow_beta_followup = (
                bool(ap) and ap.get("stage") == "released" and "fixed-in-beta" in labels
                and not ((labels - {"fixed-in-beta"}) & GH_SKIP_LABELS)
            )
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

    def _needs_triage(self, it: dict, now: float) -> bool:
        if it.get("source") == "github":
            ap = self.ap(it)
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
        if it.get("last_seen", 0) < now - TRIAGE_DAYS * 86400:
            return False
        ap = self.ap(it)
        if ap.get("stage") == "running":
            return False
        if self._media_upgrading(it, now):
            return False
        done_at = ap.get("triaged_at") or 0
        return not done_at or (it.get("status") == "reopened" and (it.get("reopened_at") or 0) > done_at)

    def _needs_gh_followup(self, it: dict) -> bool:
        """已发 beta（带 fixed-in-beta）且保持开启的 GitHub Issue 收到新评论时，排入跟进核验。"""
        if it.get("source") != "github" or it.get("status") != "new":
            return False
        ap = self.ap(it)
        if ap.get("stage") != "released" or int(ap.get("wakeup_count") or 0) >= MAX_GH_WAKEUPS:
            return False
        baseline = ap.get("beta_checked_comments")
        if baseline is None:
            baseline = ap.get("released_comments", 0)
        return int(it.get("comments") or 0) > int(baseline or 0)

    def _wants_work(self, it: dict, now: float) -> bool:
        ap = self.ap(it)
        if it.get("status") == "ignored" or ap.get("rejected"):
            return False
        if ap.get("stage") == "running":
            return now - (ap.get("started_at") or 0) > STALE_RUN_SEC
        if ap.get("stage") == "pr":
            fixing = ap.get("ci_fixing")
            return bool(ap.get("ci_fix_due") or (fixing and now - fixing > STALE_RUN_SEC))
        if ap.get("stage") in ("stuck", "merged", "closed", "released"):
            return False
        if ap.get("go"):
            return True
        return self.mode() in FIXING and ap.get("gate") == "auto_fix" and it.get("status") in ("new", "known", "reopened")

    def queue(self, now: float | None = None) -> dict:
        from .handlers import _feedback_row
        now = now or time.time()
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
            if ap.get("stage") == "pr" and ap.get("pr") and (ap.get("finished_at") or 0) > now - WATCH_DAYS * 86400:
                row = {"id": it["id"], "pr": ap["pr"], "auto_merge": bool(ap.get("auto_merge")),
                       "ci_failed": bool(ap.get("ci_failed_at")), "merge_go": bool(ap.get("merge_go"))}
                if ap.get("reviewed_sha"):
                    row["reviewed_sha"] = ap["reviewed_sha"]
                if ap.get("disable_auto_merge"):
                    row["disable_auto_merge"] = True
                watch.append(row)
        for it in self._all_gh_views():
            ap = self.ap(it)
            if ap.get("stage") == "pr" and ap.get("pr") and (ap.get("finished_at") or 0) > now - WATCH_DAYS * 86400:
                row = {"source": "github", "id": it["id"], "pr": ap["pr"], "auto_merge": bool(ap.get("auto_merge")),
                       "ci_failed": bool(ap.get("ci_failed_at")), "merge_go": bool(ap.get("merge_go"))}
                if ap.get("reviewed_sha"):
                    row["reviewed_sha"] = ap["reviewed_sha"]
                if ap.get("disable_auto_merge"):
                    row["disable_auto_merge"] = True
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
        return {"mode": mode, "daily_cap": cap, "started_today": self.started_today(now),
                "deny_paths": list(self.b.cfg.get("autopilot_deny_paths") or []),
                "repo": self.repo(),
                "triage": triage[:5], "work": work[:3], "gh_followup": gh_followup[:5],
                "beta_due": self.beta_due(now),
                "watch": watch, "merged": merged}

    # ---- beta 车次 ----
    def beta_due(self, now: float | None = None) -> bool:
        """beta 模式下，每天到了「自动 beta 时间」（桥接所在时区）且今天还没发车 / 没决定不发。"""
        now = now or time.time()
        if self.mode() != "beta":
            return False
        at = (self.b.cfg.get("autopilot_beta_time") or "").strip()
        if not at:
            return False
        lt = time.localtime(now)
        h, m = (int(x) for x in at.split(":"))
        return (lt.tm_hour, lt.tm_min) >= (h, m) and self.meta.get("beta_day") != time.strftime("%Y-%m-%d", lt)

    def beta(self, body: dict, now: float | None = None) -> dict:
        """Mac 回写 beta 车次：started（今天发车）/ skipped（今天不发，原因私聊）/ released / failed。"""
        now = now or time.time()
        ev = str(body.get("event") or "")
        tag = _clip(body.get("tag"), 40)
        text = _clip(body.get("text"), 900)
        if ev in ("started", "skipped"):
            with self._lock:
                self.meta["beta_day"] = time.strftime("%Y-%m-%d", time.localtime(now))
                self.meta["beta_last"] = {"event": ev, "tag": tag, "at": now, "text": text}
                self._save_meta()
            if ev == "skipped" and body.get("tell"):
                self.notice(f"🤖 今天的自动 beta 不发：{text}", now)
        elif ev == "released":
            ids = [int(x) for x in body.get("items") or [] if str(x).isdigit()]
            gh_ids = [int(x) for x in body.get("gh_items") or [] if str(x).isdigit()]
            for iid in ids:
                if self.b.feedback.get(iid):
                    self.record(iid, {"event": "released", "tag": tag}, now)
            for num in gh_ids:
                self.record_gh(num, {"event": "released", "tag": tag}, now)
            with self._lock:
                self.meta["beta_last"] = {"event": ev, "tag": tag, "at": now, "text": text}
                self._save_meta()
            codes = "、".join([fb.fb_code(i) for i in ids] + [gh_code(i) for i in gh_ids])
            self.notice(f"🤖 自动 beta {tag} 已发布" + (f"，带上了 {codes}" if codes else "") + (f"\n{text}" if text else ""), now)
            if ids:
                self._notify_beta_groups(tag, ids, now)
        elif ev == "failed":
            with self._lock:
                self.meta["beta_last"] = {"event": ev, "tag": tag, "at": now, "text": text}
                self._save_meta()
            self.notice(f"🤖 自动 beta {tag} 没发成：{text}", now)
        else:
            raise ValueError("event 只能是 started / skipped / released / failed")
        return {"beta_last": self.meta.get("beta_last")}

    def _notify_beta_groups(self, tag: str, fb_ids: list[int], now: float) -> None:
        """自动 beta 发布并核对资产齐备后，按群 @ 原反馈人通知可切测试版体验。"""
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
            text = (f"{others + ' ' if others else ''}浮屿测试版 {tag} 已发布，修好了之前反馈的：\n"
                    + "\n".join(lines)
                    + "\n在 设置 → 关于 → 版本 里切到「测试版」通道即可更新体验，还有问题随时在群里说～")
            job = self.b.send(SendJob(chat=chat, text=text, at=at, source="api"))
            if job.ok:
                for it in its:
                    self._set(it, beta_notified_tag=tag)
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
                if is_gh and t.get("duplicate_of"):
                    m_dup_fb = re.search(r"\bFB-(\d+)\b", str(t.get("duplicate_of")), re.I)
                    if m_dup_fb:
                        fb_hit = self.b.feedback.get(int(m_dup_fb.group(1)))
                        if fb_hit and not fb_hit.get("issue"):
                            self.b.feedback.set_fields(fb_hit, issue=iid)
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
                ap = self._set(it, **base_extra, **gh_triage_extra, triage=t, gate=gate, gate_why=why,
                               triaged_at=now, stage="triaged", model=_clip(body.get("model"), 60))
                d = body.get("decided") or {}
                verdict = d.get("verdict") if d.get("verdict") in ("go", "skip", "hold") else ""
                if verdict and not ap.get("rejected") and not ap.get("go"):
                    if author_capped and verdict == "go":
                        extra = {"decided": "hold",
                                 "decided_reason": f"同一账号 @{base_extra.get('author')} 今日已达自动修复上限，需你手动回 /做 {ref} 确认"}
                    else:
                        extra = {"decided": verdict, "decided_reason": _clip(d.get("reason"), 300),
                                 "decided_choice": _clip(d.get("choice"), 300)}
                        if verdict == "go":
                            extra.update(go=True, stage="approved", decided_go=True,
                                         note=ap.get("note") or extra["decided_choice"] or "按分诊推荐方案做")
                        elif verdict == "skip":
                            extra.update(rejected=True)
                    ap = self._set(it, **extra)
                self._notify(it, self.card(it, ap), now)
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
                self._notify(it, f"🤖 {code} 提单人已确认测试版修复有效，已自动关闭 Issue。", now)
            elif ev == "reopened":
                cmts = int(body.get("comments") or it.get("comments") or 0)
                ap = self._set(it, **base_extra, stage="reopened", reopened_at=now, go=False, rejected=False,
                               wakeup_count=int(self.ap(it).get("wakeup_count") or 0) + 1,
                               beta_checked_comments=cmts, reopen_reason=_clip(body.get("reason"), 300))
                self._notify(it, f"🤖 {code} 提单人反馈测试版仍未解决，已重新排入调查：{ap.get('reopen_reason') or it.get('title', '')}", now)
            elif ev == "start":
                ap = self._set(it, **base_extra, stage="running", started_at=now,
                               branch=_clip(body.get("branch"), 120), go=False)
                if not is_gh:
                    self.b.feedback.claim(iid, by="autopilot", branch=ap["branch"], note="自动驾驶在修")
            elif ev == "issue":
                ap = self._set(it, **base_extra, issue=int(body.get("issue") or 0) or None)
            elif ev == "pr":
                pr = int(body.get("pr") or 0)
                ap = self._set(it, **base_extra, stage="pr", pr=pr, pr_url=_clip(body.get("url"), 200), finished_at=now,
                               reviewed_sha=_clip(body.get("reviewed_sha"), 64),
                               review=_clip(body.get("review"), 300), tests=_clip(body.get("tests"), 300),
                               auto_merge=bool(body.get("auto_merge")), why_manual=_clip(body.get("why_manual"), 200),
                               silence_merge=not body.get("auto_merge") and self.merge_wait() > 0
                               and body.get("decided_merge") != "hold",
                               merge_go=False, merge_hold=body.get("decided_merge") == "hold",
                               decided_merge=_clip(body.get("decided_merge"), 20),
                               decided_reason=_clip(body.get("decided_reason"), 300) or self.ap(it).get("decided_reason", ""))
                if not is_gh:
                    self.b.feedback.set_fields(it, agent_pr=pr, claimed_note=f"自动驾驶出了 draft PR #{pr}")
                self._notify(it, self._pr_text(it, ap), now)
            elif ev == "auto_merge_on":
                ap = self._set(it, auto_merge=True, merge_go=False, disable_auto_merge=False, auto_merge_at=now)
                self._notify(it, f"🤖 {code} 的 PR #{ap.get('pr')} 等了 {_dur(self.merge_wait())}没回复，"
                                 f"开了自动合并：CI 全过就合，合上了告诉你。", now)
            elif ev == "auto_merge_off":
                ap = self._set(it, auto_merge=False, merge_go=False, disable_auto_merge=False, merge_hold=True)
                self._notify(it, f"🤖 {code} 的 PR #{ap.get('pr')} 已按你的 /别合 指令关掉 GitHub 自动合并，等你回「合并」。", now)
            elif ev == "sha_refreshed":
                ap = self._set(it, reviewed_sha=_clip(body.get("reviewed_sha"), 64))
            elif ev == "auto_merge_failed":
                ap = self._set(it, merge_go=False, merge_hold=True, auto_merge_error=_clip(body.get("error"), 300))
                self._notify(it, f"🤖 {code} 的 PR #{ap.get('pr')} 没开成自动合并：{ap['auto_merge_error']}\n"
                                 f"{ap.get('pr_url', '')}\n要合就回「合并」。", now)
            elif ev == "stuck":
                ap = self._set(it, **base_extra, stage="stuck", finished_at=now, stuck=_clip(body.get("reason"), 400))
                if not is_gh:
                    self.b.feedback.set_fields(it, status="known" if it.get("issue") else "new")
                hint = (f"要人接手就看 {it.get('html_url') or f'issue #{iid}'}，或补充说明后 /做 {ref} 再试一次。"
                        if is_gh else f"要人接手就 fuxi-fb claim {iid}，或补充说明后 /做 {iid} 再试一次。")
                self._notify(it, f"🤖 {code} 没修成：{ap['stuck']}\n{hint}", now)
            elif ev == "merged":
                ap = self._set(it, **base_extra, stage="merged", merged_at=now, merge_sha=_clip(body.get("sha"), 64))
                if not is_gh:
                    self.b.feedback.done(iid, pr=ap.get("pr"), note=f"自动驾驶 PR #{ap.get('pr')} 已合并")
                nxt = "，会随下一班 beta 发出" if self.mode() == "beta" else "，等你发版"
                self._notify(it, f"🤖 {code} 的 PR #{ap.get('pr')} 已合并{nxt}：{it.get('title', '')}", now)
            elif ev == "closed":
                ap = self._set(it, **base_extra, stage="closed", closed_at=now)
                if not is_gh:
                    self.b.feedback.set_fields(it, status="known" if it.get("issue") else "new")
                self._notify(it, f"🤖 {code} 的 PR #{ap.get('pr')} 被关掉了，没合并。要重做回 /做 {ref}。", now)
            elif ev == "ci_failed":
                rounds = int(self.ap(it).get("ci_rounds") or 0)
                due = rounds < CI_FIX_MAX and self.mode() != "off"
                ap = self._set(it, ci_failed_at=now, ci_failed=_clip(body.get("checks"), 300), ci_fix_due=due)
                tail = (f"Mac 自动处理第 {rounds + 1} 轮（决策 agent 判断是重跑还是改代码）。" if due
                        else f"已经自动处理 {rounds} 轮还没过，要人看一下。")
                self._notify(it, f"🤖 {code} 的 PR #{ap.get('pr')} CI 没过：{ap['ci_failed']}\n"
                                 f"{ap.get('pr_url', '')}\n{tail}", now)
            elif ev == "ci_fix_start":
                ap = self._set(it, ci_fix_due=False, ci_fixing=now, ci_rounds=int(self.ap(it).get("ci_rounds") or 0) + 1)
            elif ev in ("ci_rerun", "ci_fix_pushed"):
                extra_sha = {"reviewed_sha": _clip(body.get("reviewed_sha"), 64)} if body.get("reviewed_sha") else {}
                ap = self._set(it, ci_fixing=None, ci_failed_at=None, ci_failed=None,
                               ci_last=_clip(body.get("reason"), 300), **extra_sha)
                what = "重跑了失败的任务" if ev == "ci_rerun" else "改了代码推到同一个 PR"
                self._notify(it, f"🤖 {code} 的 PR #{ap.get('pr')} CI 第 {ap.get('ci_rounds')} 轮：{what}。"
                                 f"\n{ap['ci_last']}", now)
            elif ev == "ci_gave_up":
                ap = self._set(it, ci_fixing=None, ci_fix_due=False, ci_last=_clip(body.get("reason"), 300))
                self._notify(it, f"🤖 {code} 的 PR #{ap.get('pr')} CI 不自动修了：{ap['ci_last']}\n"
                                 f"{ap.get('pr_url', '')}\n要人看一下。", now)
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

    # ---- 私聊主人（持久发件箱）----
    # 先记进条目的 autopilot.outbox 再发，微信确认发出才删；桥接重启、发送失败都不会丢，
    # Mac 每 2 分钟来领活时（queue）顺手补发。2026-12-04 FB-51 的卡片就是刚交给发送线程桥接就被重新部署，丢了。
    def _notify(self, it: dict, text: str, now: float | None = None) -> None:
        now = now or time.time()
        box = list(self.ap(it).get("outbox") or [])
        if text not in [m["text"] for m in box]:
            box.append({"text": text, "at": now})
        self._set(it, outbox=box[-5:])
        self._deliver(it, now)

    def _deliver(self, it: dict, now: float | None = None) -> None:
        def put(box: list, sent: float | None, queued: bool = False) -> None:
            if queued:   # 时段外只是进了主人提醒暂存，人还没看到：到点发出后才开始算「自动开工等待」
                self._set(it, outbox=box, card_queued_at=sent)
            else:
                self._set(it, outbox=box, **({"notified_at": sent} if sent else {}))
        self._send_box(item_code(it), lambda: self.ap(it).get("outbox") or [], put, now)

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

    def _send_box(self, key: str, get, put, now: float | None = None) -> None:
        from . import outreach
        from .sending import SendJob

        now = now or time.time()
        if key in self._sending or not get():
            return
        window = (self.b.cfg.get("owner_notify_hours") or "").strip()
        if window and not outreach.in_window(window, now):
            for m in get():
                self.b.notify_owner(m["text"], now)   # 时段外交给主人提醒的持久暂存，到点汇总发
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

    def resend_pending(self, now: float | None = None) -> int:
        now = now or time.time()
        n = 0
        for it in self._all_items():
            ap = self.ap(it)
            if (ap.get("stage") == "triaged" and not ap.get("notified_at") and not ap.get("outbox")
                    and not ap.get("card_queued_at") and (ap.get("triaged_at") or 0) > now - 86400):
                self._set(it, outbox=[{"text": self.card(it, ap), "at": now}])   # 发件箱上线前分诊、没送达的
            box = self.ap(it).get("outbox") or []
            if box and now - min(m.get("at", 0) for m in box) > 60:
                self._deliver(it, now)
                n += 1
        box = self.meta.get("outbox") or []
        if box and now - min(m.get("at", 0) for m in box) > 60:
            self._deliver_meta(now)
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
                    or ap.get("merge_hold") or ap.get("rejected") or ap.get("outbox")):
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
        self._set(it, merge_hold=True, merge_go=False, **({"disable_auto_merge": True} if ap.get("auto_merge") else {}))
        if ap.get("auto_merge"):
            return f"好，已拦下 {code} 的 PR #{ap.get('pr')}，Mac 守护进程下一轮自动关掉 GitHub 自动合并。"
        return f"好，{code} 的 PR #{ap.get('pr')} 不自动合并，等你回「合并」。"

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
                    or ap.get("author_capped")
                    or ap.get("gate") not in ("auto_fix", "propose")
                    or it.get("status") not in ("new", "known", "reopened")):
                continue
            if ap.get("gate") == "auto_fix" and self.mode() in FIXING:
                continue   # 本来就会自动修
            seen = self.seen_at(it, now)
            if not seen or now - seen < wait:
                continue
            ref = item_cmd_ref(it)
            self._set(it, go=True, auto_go=True, stage="approved",
                      note=ap.get("note") or "主人没回复，按分诊推荐的方案做；要取舍的地方选最稳妥、改动最小的，并在提交说明里写清选了什么")
            self._notify(it, f"🤖 {item_code(it)} 等了 {_dur(wait)}没回复，按推荐方案开工了：{it.get('title', '')}\n"
                             f"不想做回 /别做 {ref}（正在跑的这一轮会做完，不会自动合并）", now)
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
        wait = self.auto_go_wait()
        later = f"，{_dur(wait)}没回复就按推荐方案自动开工" if wait else ""
        if gate == "auto_fix" and self.mode() not in FIXING:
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
        if d == "go":
            lines.append(f"已排队开工，出了 PR 告诉你；不想做回 /别做 {ref}")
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
        parts = a.split(maxsplit=1)
        if parts[0] in ("模式", "mode") and len(parts) == 2:
            want = parts[1].strip()
            for k, zh in MODES.items():
                if want in (k, zh):
                    self.b.cfg.set("autopilot_mode", k)
                    return f"自动驾驶模式：{zh}"
            return "模式只能是：" + " / ".join(f"{k}（{v}）" for k, v in MODES.items())
        return "用法：/autopilot [状态|暂停|恢复|模式 off/triage/pr/merge/beta]；/做 N 或 #issue 批准开工；/别做 N 跳过"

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
        cap = int(self.b.cfg.get("autopilot_daily_cap") or 0)
        lines = [f"自动驾驶：{MODES[self.mode()]}；今天开工 {self.started_today(now)}/{cap}",
                 "近 7 天分诊：" + ("，".join(f"{DECISIONS.get(k, k)} {v}" for k, v in by_gate.items()) or "无")]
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

    def approve(self, arg: str, go: bool = True) -> str:
        parts = arg.strip().split(maxsplit=1)
        it, label = self._resolve_target(parts[0]) if parts else (None, "")
        cmd = "/做" if go else "/别做"
        if not label:
            return f"用法：{cmd} 51（或 FB-51、#1234、GH-1234）" + ("，后面可以带补充说明" if go else "")
        if not it:
            return f"没有 {label}"
        code = item_code(it)
        ap = self.ap(it)
        if not go:
            self._set(it, go=False, rejected=True, merge_hold=True, merge_go=False)
            return f"{code} 不自动处理了。" + ("（正在跑的这一轮会做完）" if ap.get("stage") == "running" else "")
        if it.get("status") == "ignored":
            return f"{code} 已忽略，先 fuxi-fb unignore {it['id']}。"
        if ap.get("stage") == "running":
            return f"{code} 已经在修了。"
        if ap.get("stage") == "pr":
            return f"{code} 已经出了 draft PR #{ap.get('pr')}，要重做先在 GitHub 上关掉它。"
        if ap.get("stage") in ("merged", "released"):
            return f"{code} 的 PR #{ap.get('pr')} 已经合并了。"
        if self.mode() == "off":
            return "自动驾驶关着，先 /autopilot 恢复。"
        note = parts[1].strip() if len(parts) > 1 else ""
        self._set(it, go=True, rejected=False, author_capped=False, note=_clip(note, 300), stage="approved")
        return f"好，{code} 排上了，Mac 几分钟内开工，出了 draft PR 告诉你。"
