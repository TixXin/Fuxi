"""每周定时任务的公用小件：「周四 12:30」这种设置的解析、到点判断、发到哪些用户群。"""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .app import Bridge

WEEKDAYS = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}


def parse_weekly(s: str) -> tuple[int, int, int] | None:
    """「周四 12:30」「星期日 21:00」→ (星期几 0=周一, 时, 分)；空或写错返回 None。"""
    m = re.fullmatch(r"\s*(?:周|星期|礼拜)([一二三四五六日天])\s*([01]?\d|2[0-3])[:：]([0-5]\d)\s*", s or "")
    if not m:
        return None
    return WEEKDAYS[m.group(1)], int(m.group(2)), int(m.group(3))


def slot_before(now: float, when: tuple[int, int, int]) -> float:
    """now 之前（含）最近一次 when 的时间戳。"""
    wd, h, mi = when
    t = time.localtime(now)
    back = (t.tm_wday - wd) % 7
    day = time.mktime((t.tm_year, t.tm_mon, t.tm_mday - back, h, mi, 0, 0, 0, -1))
    return day if day <= now else day - 7 * 86400


def due(now: float, setting: str, last_slot: float | None, catch_up: float) -> float | None:
    """到点了且这一班没跑过：返回这一班的时间戳；否则 None。"""
    when = parse_weekly(setting)
    if not when:
        return None
    slot = slot_before(now, when)
    return slot if now - slot <= catch_up and last_slot != slot else None


def user_groups(b: "Bridge") -> list[str]:
    """反馈群的 chat_id（设置里可能写的是群名）。"""
    out: list[str] = []
    for g in b.cfg.get("feedback_groups") or []:
        try:
            c = g if str(g).endswith("@chatroom") else b.resolve_chat(g)
        except Exception:
            continue
        if c not in out:
            out.append(c)
    return out


def can_post(b: "Bridge", now: float) -> bool:
    """往群里发东西前：没暂停、没熔断、不在夜间下线、不在静默时段。"""
    from .outreach import in_window
    if getattr(b, "paused", False) or getattr(b, "halted", ""):
        return False
    night = getattr(b, "night", None)
    if night is not None and night.active(b, now):
        return False
    quiet = (b.cfg.get("quiet") or "").strip()
    return not (quiet and in_window(quiet, now))
