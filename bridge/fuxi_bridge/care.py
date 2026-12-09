"""主动搭话：没人说话一阵子后，bot 自己找主人说一句「在干啥呢」。

该不该发、发给谁全由内核决定（时间窗 / 间隔 / 每日上限 / 只找主人，见内核 services/care.js），
桥接只负责：定时问一次 → 生成 → 发 → 记账。

  GET  /api/care/due?last=<ms>&sentToday=<n>&active=<wxid,...>   该发吗、发给谁
  GET  /api/care?chat=<wxid>                                       生成那句话（带最近聊天上下文）
  POST /api/care/sent {chat, text, group, id}                      记进会话历史，下次不重复

桥接这边再加几道闸：暂停 / 熔断 / 静默时段不发；目标必须在桥接白名单里；最近
quietAfterMinutes 分钟内有过聊天的会话算「正在聊」，不打扰；生成期间对方来了消息也放弃。

发不出去时不空耗模型：微信主窗口不正常（掉线待扫码、藏到托盘、没窗口）直接跳过本轮，
不问内核也不生成；窗口正常却发送失败则退避（10 → 20 → 40 … 分钟，最长 2 小时），
当天失败 FAIL_DAILY_CAP 次后今天不再试。微信从异常恢复正常时清掉退避。手动 /care 不受退避限制。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from typing import TYPE_CHECKING

from .kernel import KernelError

if TYPE_CHECKING:
    from .app import Bridge

log = logging.getLogger("fuxi.care")


REASONS = {
    "disabled": "内核关闭了主动搭话",
    "out_of_window": "不在允许的时间段",
    "daily_cap": "今天已达上限",
    "too_soon": "离上次太近",
    "whitelist_filtered": "没有可找的人（主人没设置？/设置 主人 名字）",
    "whitelist_empty": "没有可找的人（白名单为空）",
    "all_busy": "对方正在聊天，不打扰",
}


class Care:
    BACKOFF_FIRST = 600      # 发送失败后首次退避（秒），之后每次翻倍
    BACKOFF_MAX = 7200
    FAIL_DAILY_CAP = 3       # 当天失败这么多次就不再试，明天重新开始
    MAX_UNANSWERED = 2       # 对方连续这么多条自己发出的消息都没回复，暂停主动搭话直到对方开口
    IGNORED_CAP = 3          # 连续这么多条搭话对方都没接（只算对搭话本身的回应），降到每天最多一条
    REPLY_WINDOW = 1800      # 搭话后这么久内对方说了句不是 / 命令的话，算接了
    FAIL_COOL_SEC = 2700     # 刚发过 CI 失败 / 先不合并 / 没修成等异常通知的 45 分钟内不发主动关怀（12-06 合并失败后问「合并完有没有轻松点」）
    FAIL_NOTICE_RE = re.compile(r"CI\s*(?:没过|有失败项)|先不合并|没修成|未成功|没发成|出错|已熔断|卡住|被拒绝|失败")
    KEEP_SENT = 20

    def __init__(self, bridge: "Bridge", state_path: str, interval: float = 60):
        self.b = bridge
        self.path = state_path
        self.interval = interval
        self.last_ms = 0       # 上次主动搭话（毫秒）
        self.day = ""
        self.sent_today = 0
        self.last_reason = ""  # 最近一次「不发」的原因，/状态 里看
        self.fails = 0         # 连续发送失败次数（成功或微信恢复登录后清零）
        self.fail_day = ""     # fails_today 属于哪天
        self.fails_today = 0
        self.retry_at = 0.0    # 退避到这个时间（time.time()）之前不再尝试
        self._wx_bad = False   # 上一轮看到微信窗口不正常
        self.sent_at: list[float] = []   # 最近几次搭话的时间（秒），判断主人接没接
        self._lock = threading.Lock()
        self._load()

    # ---- 状态 ----
    def _load(self) -> None:
        try:
            with open(self.path) as f:
                d = json.load(f)
            self.last_ms, self.day, self.sent_today = int(d.get("last", 0)), d.get("day", ""), int(d.get("sent", 0))
            self.sent_at = [float(x) for x in d.get("sent_at") or []][-self.KEEP_SENT:]
        except (OSError, ValueError):
            pass

    def _save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"last": self.last_ms, "day": self.day, "sent": self.sent_today, "sent_at": self.sent_at}, f)
        os.replace(tmp, self.path)

    def _today(self) -> int:
        today = time.strftime("%Y-%m-%d")
        if self.day != today:
            self.day, self.sent_today = today, 0
        return self.sent_today

    def brief(self) -> str:
        last = time.strftime("%H:%M", time.localtime(self.last_ms / 1000)) if self.last_ms else "从未"
        why = f"；当前不发：{self.last_reason}" if self.last_reason else ""
        return f"今天 {self._today()} 次，上次 {last}{why}"

    # ---- 主循环 ----
    def loop(self) -> None:
        while True:
            time.sleep(self.interval)
            try:
                self.tick()
            except Exception:
                log.exception("主动搭话出错")

    def active_chats(self, quiet_min: float) -> list[str]:
        """最近 quiet_min 分钟内有动静（任一方发言）或正在处理的会话。"""
        since = time.time() - quiet_min * 60
        out = {s["username"] for s in self.b.reader.sessions(50) if (s.get("last_timestamp") or 0) >= since}
        out |= set(self.b.pending)
        return sorted(out)

    def quiet_minutes(self) -> float:
        try:
            v = self.b.kernel.config().get("care", {}).get("quietAfterMinutes")
            return float(v) if v is not None else 20
        except KernelError:
            return 20

    def tick(self, manual: bool = False) -> str:
        """检查一次；返回结果说明（测试和 /状态 用）。manual = 手动 /care，不受失败退避限制。"""
        with self._lock:
            r = self._tick(manual)
            self.last_reason = "" if r == "sent" else r
            return r

    def _window_problem(self) -> str:
        """微信主窗口不正常时返回原因（本轮不发、不生成）；正常返回空串。从异常恢复时清掉退避。"""
        try:
            state = self.b.sender.window_state()
        except Exception as e:
            state = f"查询失败：{e}"
        if state != "ok":
            self._wx_bad = True
            return {"login": "微信待登录", "tray": "微信主窗口被隐藏到托盘",
                    "missing": "找不到微信窗口"}.get(state, f"微信窗口异常（{state}）")
        if self._wx_bad:
            self._wx_bad = False
            if self.fails or self.retry_at:
                log.info("微信窗口恢复正常，清除主动搭话的失败退避")
            self.fails, self.retry_at = 0, 0.0
            self.fails_today, self.fail_day = 0, ""
        return ""

    def _backoff(self) -> str:
        """发送失败后的退避/当日上限；不用等返回空串。"""
        today = time.strftime("%Y-%m-%d")
        if self.fail_day != today:
            self.fail_day, self.fails_today = today, 0
        if self.fails_today >= self.FAIL_DAILY_CAP:
            return f"今天已发送失败 {self.fails_today} 次，明天再试"
        wait = self.retry_at - time.time()
        if wait > 0:
            return f"上次发送失败，退避中（还要 {int(wait // 60) + 1} 分钟）"
        return ""

    def _note_failure(self, error: str) -> None:
        self._backoff()  # 跨天时先把当日计数归零
        self.fails += 1
        self.fails_today += 1
        delay = min(self.BACKOFF_FIRST * 2 ** (self.fails - 1), self.BACKOFF_MAX)
        self.retry_at = time.time() + delay
        log.warning("主动搭话发送失败（今天第 %d 次），%d 分钟后再试：%s", self.fails_today, delay // 60, error)

    def _unanswered_streak(self, chat: str) -> int:
        """最近 7 天内，对方最后一次发言之后自己连续发出的消息条数（防无人理睬还一直刷问候）。"""
        reader = getattr(self.b, "reader", None)
        if reader is None or not hasattr(reader, "history"):
            return 0
        try:
            hist = reader.history(chat, int(time.time() - 7 * 86400))
        except Exception:
            return 0
        if not isinstance(hist, (list, tuple)):
            return 0
        streak = 0
        for m in reversed(hist):
            if not getattr(m, "text", "").strip():
                continue
            if getattr(m, "is_self", False):
                streak += 1
            else:
                break
        return streak

    def _ignored_streak(self, chat: str) -> int:
        """最近连续几条搭话对方没接。主人天天发遥控命令、回自动驾驶卡片，那些不算接话：
        只看每条搭话之后 REPLY_WINDOW 内（到下一条搭话为止）有没有一句不是 / 开头的话。"""
        if not self.sent_at:
            return 0
        reader = getattr(self.b, "reader", None)
        try:
            hist = reader.history(chat, int(self.sent_at[0]) - 1) if reader is not None else []
        except Exception:
            return 0
        if not isinstance(hist, (list, tuple)):
            return 0
        theirs = [float(m.create_time) for m in hist
                  if not getattr(m, "is_self", False) and str(getattr(m, "text", "") or "").strip()
                  and not str(m.text).strip().startswith("/") and getattr(m, "type", "text") == "text"]
        streak = 0
        stamps = list(self.sent_at)
        for i in range(len(stamps) - 1, -1, -1):
            start = stamps[i]
            end = min(start + self.REPLY_WINDOW, stamps[i + 1] if i + 1 < len(stamps) else float("inf"))
            if any(start < t <= end for t in theirs):
                break
            streak += 1
        return streak

    def _recent_failure_notice(self, chat: str) -> bool:
        """最近 FAIL_COOL_SEC 内给对方发出的最后一条 bot 消息是否是失败/拒绝类通知。"""
        reader = getattr(self.b, "reader", None)
        if reader is None or not hasattr(reader, "history"):
            return False
        now = time.time()
        try:
            hist = reader.history(chat, int(now - self.FAIL_COOL_SEC))
        except Exception:
            return False
        if not isinstance(hist, (list, tuple)):
            return False
        for m in reversed(hist):
            if not getattr(m, "is_self", False):
                continue
            txt = str(getattr(m, "text", "") or "").strip()
            if not txt:
                continue
            return bool(self.FAIL_NOTICE_RE.search(txt))
        return False

    def _tick(self, manual: bool = False) -> str:
        b = self.b
        if not b.care_on:
            return "已关闭（/设置 主动搭话 开）"
        if b.paused:
            return "已暂停"
        if b.halted:
            return "已熔断"
        if b.in_quiet_hours():
            return "静默时段"
        # 发不出去就别问内核、别调模型（掉线那天曾每分钟生成一句、发失败再来）
        problem = self._window_problem()
        if problem:
            return problem
        if not manual:
            wait = self._backoff()
            if wait:
                return wait
        quiet = self.quiet_minutes()
        active = self.active_chats(quiet)
        due = b.kernel.care_due(self.last_ms, self._today(), active)
        if not due.get("due"):
            why = REASONS.get(due.get("reason") or "", due.get("reason") or "不到时候")
            if due.get("reason") == "too_soon" and due.get("waitMinutes"):
                why += f"（还要 {due['waitMinutes']} 分钟）"
            return why
        target = due.get("target") or {}
        chat = target.get("wxid") or ""
        if not chat:
            return "内核没给目标"
        if not manual and self._recent_failure_notice(chat):
            return "刚发过失败或拒绝通知，暂缓主动搭话"
        if not manual and self._unanswered_streak(chat) >= self.MAX_UNANSWERED:
            return f"对方已连续 {self.MAX_UNANSWERED} 条未回复，等对方开口后再搭话"
        if not manual and self.sent_at and time.time() - self.sent_at[-1] < 86400:
            ignored = self._ignored_streak(chat)
            if ignored >= self.IGNORED_CAP:
                return f"最近 {ignored} 条搭话都没接，降到每天最多一条"
        if not b.allowlist.allows(chat):
            return f"{b.name_of(chat)} 不在白名单"
        allowed, reason = b.kernel.send_permission(chat, b.name_of(chat))
        if not allowed:
            return f"内核不允许：{reason}"
        text = (b.kernel.care_text(chat).get("text") or "").strip()
        if not text:
            return "没生成出内容"
        if chat in self.active_chats(quiet):
            return "生成期间对方来了消息"
        if b.paused or b.halted:
            return "已暂停"
        log.info("主动搭话 → %s：%s", b.name_of(chat), text)
        from .app import SendJob
        job = b.send(SendJob(chat=chat, text=text, source="care"))
        if not job.ok:
            self._note_failure(job.error)
            return f"发送失败：{job.error}"
        self.fails, self.retry_at = 0, 0.0
        self.last_ms = int(time.time() * 1000)
        self._today()
        self.sent_today += 1
        self.sent_at = (self.sent_at + [time.time()])[-self.KEEP_SENT:]
        self._save()
        try:
            b.kernel.care_sent(chat, text, chat.endswith("@chatroom"), uuid.uuid4().hex[:16])
        except KernelError as e:
            log.warning("搭话已发出，但内核记录失败：%s", e)
        return "sent"
