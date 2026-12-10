"""群反馈自动整理建单调度（服务端状态机）：

当反馈群收到新反馈或原反馈有新补充/截图/视频，且相关讨论连续静默满 `intake_settle_min` 分钟
（默认 5 分钟，最长兜底 `max(settle * 3, 15 分钟)`）后，向 Mac 端暴露一个就绪批次；
Mac 端通过 Orca 唤起专门的 `antigravity`（agy）Chat 会话查群记录、看截图/视频、读浮屿源码并建/更新 issue，
完成后回调 `/feedback/intake/finish` 推进游标，并统一把主单与拆单交由 `Outreach` 按人合并 `@` 回群通知。

状态存 `/state/feedback/intake.json`：
  cursor_ts        上次已审阅的群聊消息时间戳
  running          当前正在跑的批次 {batch_id, started_at, session_id, until_ts, item_ids} 或 None
  item_snapshots   {str(fb_id): {last_seen, count, media, issue}}
  daily            {YYYY-MM-DD: 轮次}
  fail_streak      连续失败次数
  next_retry_at    退避截止时间戳
  last_run         最近一轮结果摘要
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from typing import TYPE_CHECKING

from . import assist
from . import feedback as fb

if TYPE_CHECKING:
    from .app import Bridge

log = logging.getLogger("fuxi.intake")

RUN_TIMEOUT_SEC = 15 * 60          # Mac 会话超过 15 分钟未回写视为超时释放锁
MEDIA_GRACE_SEC = 6 * 60           # 刚收到的截图/视频若仍在换原图，最多多等 6 分钟
CONTEXT_OVERLAP_SEC = 30 * 60      # 给 agy 附带的前文上下文窗口（30 分钟）
MAX_CONTEXT_MSGS = 12
MAX_NEW_MSGS = 120
LOOKBACK_DAYS = 7

# 纯致谢/水话/短表情回复：不视作新反馈，也不重置静默计时（防止群友回复建单通知触发回环）
_ACK_ONLY = re.compile(
    r"^(?:@\S+\s*)*(?:收到|好的|好哒|好滴|好嘞|ok|okay|666+|牛|牛逼|强|赞|厉害|感谢|谢谢|多谢|辛苦|辛苦了|"
    r"了解|明白|懂了|哈哈+|嘿嘿|👍|🙏|👌|🎉|\[[^\]]{1,8}\][\s!！~～。.，,]*)+$",
    re.I,
)

# 未归类群消息中的额外技术反馈信号（覆盖较长的优化思路/日志/仓库链接分享）
_TECH_SIGNAL = re.compile(
    r"(?:github\.com/|TypeError|Error:|ERR_|Exception|Traceback|stack=|日志|崩溃|报错|闪退|"
    r"内存|优化思路|WebView2|TrySuspend|沙箱|建议|需求|bug|issue|快捷键|弹窗|动效|小组件|插件)",
    re.I,
)


def _is_ack_only(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return True
    return len(s) <= 24 and bool(_ACK_ONLY.match(s))


def _is_feedback_signal(rec: dict, self_names: list[str] | None = None) -> bool:
    """判断一条未归类的群友消息是否像新反馈 / 技术建议 / 附截图视频线索。"""
    if rec.get("role"):
        return False
    text = (rec.get("text") or "").strip()
    if rec.get("media"):
        return True
    if not text or _is_ack_only(text):
        return False
    if assist.FEEDBACK_RE.search(text) or assist.BUG_Q.search(text):
        return True
    if _TECH_SIGNAL.search(text) and len(text) >= 12:
        return True
    for n in self_names or ():
        if n and f"@{n}" in text and len(text) >= len(n) + 6:
            return True
    return False


def _item_snap(it: dict) -> dict:
    return {
        "last_seen": float(it.get("last_seen") or 0),
        "count": int(it.get("count") or 0),
        "media": len(it.get("images") or []),
        "issue": int(it.get("issue") or 0),
    }


class FeedbackIntake:
    def __init__(self, bridge: "Bridge", root: str):
        self.b = bridge
        self.root = root
        os.makedirs(root, mode=0o700, exist_ok=True)
        self._lock = threading.RLock()
        self.state = self._load()

    def _path(self) -> str:
        return os.path.join(self.root, "intake.json")

    def _load(self) -> dict:
        try:
            with open(self._path(), encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
        return {}

    def _save(self) -> None:
        p = self._path()
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=1)
        os.replace(p + ".tmp", p)

    def _ensure_cursor(self, now: float) -> float:
        cur = float(self.state.get("cursor_ts") or 0)
        if cur <= 0:
            # 首次启用时把游标落到当前时间（或最近一次归类时间），避免重放过去 7 天旧消息
            cur = max(float(self.b.feedback.meta.get("classified_until") or 0), now - 60)
            self.state["cursor_ts"] = cur
            self._save()
        return cur

    def _enabled(self) -> bool:
        return bool(self.b.cfg.get("intake_enabled")) and bool(self.b.cfg.get("feedback_groups"))

    def _self_names(self) -> list[str]:
        raw = self.b.cfg.get("self_names")
        if isinstance(raw, list):
            return [str(x).strip() for x in raw if str(x).strip()]
        return ["浮汐", "Fuxi"]

    def _clear_stale_run(self, now: float) -> None:
        run = self.state.get("running")
        if run and now - float(run.get("started_at") or 0) >= RUN_TIMEOUT_SEC:
            log.warning("群反馈自动建单批次 %s 超过 %d 分钟未回写，自动释放锁",
                        run.get("batch_id"), RUN_TIMEOUT_SEC // 60)
            self.state["running"] = None
            self._save()

    def _candidate_items(self, now: float) -> list[dict]:
        """需要本轮 Orca 整理/建单/更新的反馈条目：
        1. 未建单且未答/未结单的新反馈（status == 'new' 且无 issue）；
        2. 已有 issue（或 reopened）但在上次 intake 快照后又有新原话/新附件的条目。"""
        cutoff = now - LOOKBACK_DAYS * 86400
        snaps = self.state.get("item_snapshots") or {}
        out: list[dict] = []
        for it in self.b.feedback.items:
            status = it.get("status")
            if status in ("ignored", "fixed", "answered"):
                continue
            if float(it.get("last_seen") or 0) < cutoff:
                continue
            sid = str(it.get("id"))
            prev = snaps.get(sid)
            cur = _item_snap(it)
            if not it.get("issue") and status in ("new", "reopened"):
                if it.get("category") == "question" and not (it.get("images") or []):
                    # 无图的纯提问若已被上次处理过且无新增就不反复触发
                    if prev and cur["last_seen"] <= prev.get("last_seen", 0) and cur["count"] <= prev.get("count", 0):
                        continue
                out.append(it)
                continue
            if prev:
                if (cur["last_seen"] > float(prev.get("last_seen") or 0)
                        or cur["count"] > int(prev.get("count") or 0)
                        or cur["media"] > int(prev.get("media") or 0)):
                    out.append(it)
            elif status == "reopened":
                out.append(it)
        out.sort(key=lambda x: float(x.get("last_seen") or 0), reverse=True)
        return out

    def _feedback_messages_since(self, since: float) -> list[dict]:
        is_fb_group = getattr(self.b, "is_feedback_group", None)
        recs = self.b.feedback._inbox(since)
        if callable(is_fb_group):
            recs = [r for r in recs if is_fb_group(r.get("chat") or "")]
        return recs

    def _media_upgrading(self, items: list[dict], now: float) -> bool:
        pending = (self.b.feedback.meta or {}).get("media_pending") or {}
        if not pending:
            return False
        wanted = {m for it in items for m in (it.get("images") or [])}
        for fname in wanted:
            info = pending.get(fname)
            if isinstance(info, dict) and now - float(info.get("added_at") or 0) < MEDIA_GRACE_SEC:
                return True
        return False

    def _evaluate(self, now: float) -> dict:
        self._clear_stale_run(now)
        if not self._enabled():
            return {"ready": False, "reason": "disabled"}
        if self.state.get("running"):
            return {"ready": False, "reason": "running", "running": dict(self.state["running"])}
        next_retry = float(self.state.get("next_retry_at") or 0)
        if next_retry > now:
            return {"ready": False, "reason": "backoff", "retry_in": int(next_retry - now)}
        cap = int(self.b.cfg.get("intake_daily_cap") or 0)
        today = fb._day(now)
        used_today = int((self.state.get("daily") or {}).get(today) or 0)
        if cap > 0 and used_today >= cap:
            return {"ready": False, "reason": "daily_cap", "used_today": used_today, "daily_cap": cap}

        cursor = self._ensure_cursor(now)
        items = self._candidate_items(now)
        new_recs = [r for r in self._feedback_messages_since(cursor) if float(r.get("ts") or 0) > cursor]
        self_names = self._self_names()
        signals = [r for r in new_recs if _is_feedback_signal(r, self_names)]

        if not items and not signals:
            return {"ready": False, "reason": "idle", "cursor_ts": cursor}

        # 计算相关反馈人集合：这些人的后续补充（即使很短，如「微信」「agent通知win系统」）都会顺延 5 分钟计时
        involved_senders: set[str] = set()
        for it in items:
            for rep in it.get("reporters") or []:
                if rep.get("wxid"):
                    involved_senders.add(str(rep["wxid"]))
        for r in signals:
            if r.get("sender"):
                involved_senders.add(str(r["sender"]))

        activity_ts: list[float] = []
        first_ts_cands: list[float] = []
        snaps = self.state.get("item_snapshots") or {}
        for it in items:
            last_s = float(it.get("last_seen") or 0)
            first_s = float(it.get("first_seen") or last_s)
            if last_s > 0:
                activity_ts.append(last_s)
                prev = snaps.get(str(it.get("id")))
                first_ts_cands.append(last_s if prev else first_s)
        for r in signals:
            ts = float(r.get("ts") or 0)
            if ts > 0:
                activity_ts.append(ts)
                first_ts_cands.append(ts)
        for r in new_recs:
            if not r.get("role") and str(r.get("sender") or "") in involved_senders:
                if not _is_ack_only(r.get("text") or "") or r.get("media"):
                    activity_ts.append(float(r.get("ts") or 0))

        last_activity = max(activity_ts) if activity_ts else now
        first_activity = min(first_ts_cands) if first_ts_cands else last_activity
        settle_sec = max(60, int(self.b.cfg.get("intake_settle_min") or 5) * 60)
        max_wait_sec = max(settle_sec * 3, 15 * 60)
        quiet_for = now - last_activity
        total_wait = now - first_activity

        if quiet_for < settle_sec and total_wait < max_wait_sec:
            return {
                "ready": False,
                "reason": "settling",
                "quiet_for": int(max(0, quiet_for)),
                "settle_sec": settle_sec,
                "wait_left": int(max(1, settle_sec - quiet_for)),
                "candidate_items": [int(it["id"]) for it in items],
                "signal_count": len(signals),
            }
        if self._media_upgrading(items, now) and total_wait < max_wait_sec:
            return {
                "ready": False,
                "reason": "media_upgrading",
                "candidate_items": [int(it["id"]) for it in items],
            }

        until_ts = max([cursor] + [float(r.get("ts") or 0) for r in new_recs] + [float(it.get("last_seen") or 0) for it in items])
        return {
            "ready": True,
            "reason": "max_wait" if quiet_for < settle_sec else "settled",
            "cursor_ts": cursor,
            "until_ts": until_ts,
            "first_activity_ts": first_activity,
            "last_activity_ts": last_activity,
            "quiet_for": int(max(0, quiet_for)),
            "items": items,
            "signal_count": len(signals),
            "used_today": used_today,
            "daily_cap": cap,
        }

    def poll(self, now: float | None = None) -> dict:
        """GET /feedback/intake：查询是否有静默满 5 分钟的待处理反馈批次。"""
        now = now or time.time()
        with self._lock:
            ev = self._evaluate(now)
            out = {k: v for k, v in ev.items() if k != "items"}
            if ev.get("ready"):
                out["item_ids"] = [int(it["id"]) for it in ev["items"]]
                out["repo"] = self.b.cfg.get("knowledge_repo") or getattr(getattr(self.b, "fuyu", None), "repo", "TixXin/Fuyu")
            out["last_run"] = self.state.get("last_run")
            return out

    def _format_messages(self, cursor_ts: float, until_ts: float) -> list[dict]:
        all_recs = [r for r in self._feedback_messages_since(max(0.0, cursor_ts - CONTEXT_OVERLAP_SEC))
                    if float(r.get("ts") or 0) <= until_ts]
        ctx = [r for r in all_recs if float(r.get("ts") or 0) <= cursor_ts][-MAX_CONTEXT_MSGS:]
        fresh = [r for r in all_recs if float(r.get("ts") or 0) > cursor_ts][-MAX_NEW_MSGS:]
        rows = []
        for tag, group in (("context", ctx), ("new", fresh)):
            for r in group:
                rows.append({
                    "kind": tag,
                    "ts": float(r.get("ts") or 0),
                    "time": time.strftime("%m-%d %H:%M", time.localtime(float(r.get("ts") or 0))),
                    "chat": r.get("chat") or "",
                    "role": r.get("role") or "",
                    "name": r.get("name") or "",
                    "text": (r.get("text") or "")[:1200],
                    "media": r.get("media") or "",
                })
        return rows

    def claim(self, session_id: str = "", force: bool = False, now: float | None = None) -> dict:
        """POST /feedback/intake/claim：先即时归类最新消息，再锁定并下发完整批次给 Mac Orca agy 会话。"""
        now = now or time.time()
        # 锁定前先跑一次归类，确保最新 5 分钟前的反馈已尽量落成 FB-N
        try:
            self.b.feedback.classify(now + 31)
        except Exception as e:
            log.warning("群反馈自动建单前即时归类失败（继续使用现有收件箱）：%s", e)

        with self._lock:
            ev = self._evaluate(now)
            if not ev.get("ready") and not force:
                return {"claimed": False, **{k: v for k, v in ev.items() if k != "items"}}
            if force and self.state.get("running"):
                self._clear_stale_run(now)
                if self.state.get("running"):
                    return {"claimed": False, "reason": "running", "running": dict(self.state["running"])}
            cursor = self._ensure_cursor(now)
            items = ev.get("items") if ev.get("ready") else self._candidate_items(now)
            new_recs = [r for r in self._feedback_messages_since(cursor) if float(r.get("ts") or 0) > cursor]
            until_ts = ev.get("until_ts") or max([cursor] + [float(r.get("ts") or 0) for r in new_recs] + [float(it.get("last_seen") or 0) for it in items])
            batch_id = f"intake-{int(now)}"
            item_ids = [int(it["id"]) for it in items]
            self.state["running"] = {
                "batch_id": batch_id,
                "started_at": now,
                "session_id": (session_id or "")[:120],
                "cursor_ts": cursor,
                "until_ts": until_ts,
                "item_ids": item_ids,
            }
            self._save()
            from . import handlers
            pub_items = [handlers._feedback_row(self.b.feedback, it, quote_limit=15) for it in items]
            return {
                "claimed": True,
                "batch_id": batch_id,
                "repo": self.b.cfg.get("knowledge_repo") or getattr(getattr(self.b, "fuyu", None), "repo", "TixXin/Fuyu"),
                "cursor_ts": cursor,
                "until_ts": until_ts,
                "items": pub_items,
                "messages": self._format_messages(cursor, until_ts),
            }

    def finish(self, batch_id: str, body: dict, now: float | None = None) -> dict:
        """POST /feedback/intake/finish：释放锁、推进游标与条目快照、触发按人合并的回群 @ 通知、私聊主人战报。"""
        now = now or time.time()
        with self._lock:
            run = self.state.get("running") or {}
            if run and batch_id and run.get("batch_id") != batch_id:
                raise ValueError(f"批次不匹配：当前在跑 {run.get('batch_id')}，收到 {batch_id}")
            until_ts = float(body.get("until_ts") or run.get("until_ts") or now)
            self.state["cursor_ts"] = max(float(self.state.get("cursor_ts") or 0), until_ts)
            snaps = self.state.setdefault("item_snapshots", {})
            touched_ids = set(run.get("item_ids") or [])
            for x in body.get("processed_fb_ids") or []:
                if str(x).isdigit():
                    touched_ids.add(int(x))
            for n in body.get("notifications") or []:
                if isinstance(n, dict) and str(n.get("fb_id") or "").isdigit():
                    touched_ids.add(int(n["fb_id"]))
            # 同时把 until_ts 之前所有非忽略条目纳入快照，避免本轮刚归类或已结单的重复触发
            for it in self.b.feedback.items:
                iid = int(it["id"])
                if iid in touched_ids or float(it.get("last_seen") or 0) <= until_ts:
                    if it.get("status") != "ignored" and (iid in touched_ids or it.get("issue") or it.get("status") == "fixed"):
                        snaps[str(iid)] = _item_snap(it)
            # 清理过旧快照（只留最近 300 条）
            if len(snaps) > 300:
                keep = sorted(snaps.items(), key=lambda kv: float(kv[1].get("last_seen") or 0))[-300:]
                self.state["item_snapshots"] = dict(keep)

            today = fb._day(now)
            daily = self.state.setdefault("daily", {})
            daily[today] = int(daily.get(today) or 0) + 1
            for d in list(daily):
                if d < fb._day(now - 14 * 86400):
                    daily.pop(d, None)

            summary = str(body.get("summary") or "").strip()[:600]
            created = body.get("created") if isinstance(body.get("created"), list) else []
            updated = body.get("updated") if isinstance(body.get("updated"), list) else []
            done_items = body.get("done") if isinstance(body.get("done"), list) else []
            notifications = body.get("notifications") if isinstance(body.get("notifications"), list) else []

            self.state["running"] = None
            self.state["fail_streak"] = 0
            self.state["next_retry_at"] = 0
            self.state["last_run"] = {
                "batch_id": batch_id or run.get("batch_id") or "",
                "at": now,
                "ok": True,
                "summary": summary,
                "created": created[:20],
                "updated": updated[:20],
                "done": done_items[:20],
            }
            self._save()

        queued_chats = 0
        outreach = getattr(self.b, "outreach", None)
        if outreach is not None and notifications and hasattr(outreach, "enqueue_issue_batch"):
            try:
                queued_chats = outreach.enqueue_issue_batch(notifications, now=now)
            except Exception:
                log.exception("群反馈自动建单回群通知入队失败")

        if summary or created or updated or done_items:
            self._notify_owner(summary, created, updated, done_items, queued_chats, now)
        return {
            "cursor_ts": self.state["cursor_ts"],
            "queued_notifications": queued_chats,
            "last_run": self.state["last_run"],
        }

    def fail(self, batch_id: str, error: str = "", now: float | None = None) -> dict:
        """POST /feedback/intake/fail：释放锁并进入指数退避，连续失败时私聊提醒主人。"""
        now = now or time.time()
        err = (error or "未知错误").strip()[:300]
        with self._lock:
            run = self.state.get("running") or {}
            if run and batch_id and run.get("batch_id") != batch_id:
                raise ValueError(f"批次不匹配：当前在跑 {run.get('batch_id')}，收到 {batch_id}")
            streak = int(self.state.get("fail_streak") or 0) + 1
            delay = min(1800, 180 * (3 ** (streak - 1)))   # 3m, 9m, 27m, 30m
            self.state["running"] = None
            self.state["fail_streak"] = streak
            self.state["next_retry_at"] = now + delay
            self.state["last_run"] = {
                "batch_id": batch_id or run.get("batch_id") or "",
                "at": now,
                "ok": False,
                "error": err,
            }
            self._save()
        if streak in (1, 3) or streak % 6 == 0:
            self._send_owner(f"⚠️ Orca 群反馈自动建单失败（第 {streak} 次，{delay // 60} 分钟后重试）：{err}", now)
        return {"fail_streak": streak, "retry_in": delay}

    def _notify_owner(self, summary: str, created: list, updated: list, done_items: list,
                      queued_chats: int, now: float) -> None:
        lines = ["🤖 Orca 群反馈自动整理建单完成"]
        if created:
            lines.append("新建：" + "、".join(str(x) for x in created[:10]))
        if updated:
            lines.append("更新：" + "、".join(str(x) for x in updated[:10]))
        if done_items:
            lines.append("结单：" + "、".join(str(x) for x in done_items[:10]))
        if summary:
            lines.append(summary)
        if queued_chats:
            lines.append(f"已排入回群 @ 原反馈人通知（{queued_chats} 条入队）")
        self._send_owner("\n".join(lines), now)

    def _send_owner(self, text: str, now: float) -> None:
        notify = getattr(self.b, "notify_owner", None)
        if callable(notify):
            try:
                notify(text, now=now)
                return
            except Exception:
                pass
        try:
            from .sending import SendJob
            to = self.b.owner_chat() if hasattr(self.b, "owner_chat") else "filehelper"
            self.b.send(SendJob(chat=to, text=text, source="control"))
        except Exception:
            log.debug("自动建单通知主人失败", exc_info=True)
