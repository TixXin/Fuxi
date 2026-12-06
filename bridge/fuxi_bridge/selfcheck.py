"""浮汐每周自检：每周一 10:00 私聊主人一份上周的自评，遥控 /自检 随时看。

全按聊天记录算，不调模型：
- 每个用户群：群友和浮汐各说了多少句（目标：浮汐不超过群友的一半）；
- @ 浮汐的有几条、30 分钟内有没有回（浮汐之后发的话里 @ 了他、引用了他，或者紧跟着回了）；出错没回上的单独记了原因；
- 被主人纠正几次：主人引用浮汐的话、或浮汐刚说完 3 分钟内，主人说「不对 / 错了 / 你傻了 / 牛头不对马嘴 …」；
- 私聊：浮汐主动发给主人多少条，主人回了多少条；
- 这周从主人的解答里记了几条问答。
设置「每周自检」关掉就不发。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from typing import TYPE_CHECKING

from .messages import at_users

if TYPE_CHECKING:
    from .app import Bridge
    from .messages import Message

log = logging.getLogger("fuxi.selfcheck")

WEEKDAY, AT = 0, (10, 0)          # 周一 10:00
CATCH_UP = 20 * 3600
WEEK = 7 * 86400
ANSWER_SEC = 30 * 60
CORRECT_AFTER = 180
CORRECT_RE = re.compile(r"不对|错了|说错|你傻|傻了|牛头不对马嘴|der了|瞎说|乱说|胡说|瞎编|没有的事|别瞎|不是这样|答非所问|你在说啥")


def slot_before(now: float) -> float:
    t = time.localtime(now)
    back = (t.tm_wday - WEEKDAY) % 7
    day = time.mktime((t.tm_year, t.tm_mon, t.tm_mday - back, AT[0], AT[1], 0, 0, 0, -1))
    return day if day <= now else day - WEEK


class SelfCheck:
    def __init__(self, bridge: "Bridge", path: str):
        self.b = bridge
        self.path = path
        self._busy = threading.Lock()
        try:
            with open(path, encoding="utf-8") as f:
                self.state = json.load(f)
        except (OSError, ValueError):
            self.state = {}

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False)
        os.replace(self.path + ".tmp", self.path)

    def due(self, now: float) -> bool:
        slot = slot_before(now)
        return bool(self.b.cfg.get("selfcheck_weekly")) and now - slot <= CATCH_UP and self.state.get("slot") != slot

    def tick(self, now: float | None = None) -> None:
        now = now or time.time()
        if getattr(self.b, "halted", "") or not self.due(now) or not self._busy.acquire(blocking=False):
            return
        try:
            self.state["slot"] = slot_before(now)
            self._save()
            self.b.notify_owner(self.report(now))
        except Exception:
            log.exception("每周自检出错")
        finally:
            self._busy.release()

    # ---- 统计 ----
    def _groups(self) -> list[str]:
        out = []
        for chat in self.b.cfg.get("feedback_groups") or []:
            cid = chat if chat.endswith("@chatroom") else ""
            if not cid:
                try:
                    hits = [c for c in self.b.reader.find_chats(chat) if c.get("username", "").endswith("@chatroom")]
                    cid = hits[0]["username"] if len(hits) == 1 else ""
                except Exception:
                    cid = ""
            if cid and cid not in out:
                out.append(cid)
        return out

    def group_stats(self, chat: str, since: float, now: float) -> dict:
        hist = [m for m in self.b.reader.history(chat, int(since)) if m.type not in ("system", "revoke")]
        masters = set(getattr(self.b, "masters", None) or [])
        names = [n for n in self.b.self_names(chat) if n] if hasattr(self.b, "self_names") else []
        me = self.b.self_wxid
        users = [m for m in hist if not m.is_self and m.sender not in masters]
        bot = [m for m in hist if m.is_self]
        asks, answered, slow = 0, 0, []
        corrections: list[str] = []
        for i, m in enumerate(hist):
            if m.is_self:
                continue
            at_me = (me in at_users(m.source) or any(f"@{n}" in (m.text or "") for n in names)
                     or (m.quote or {}).get("sender") == me)
            if at_me and m.sender not in masters:
                asks += 1
                if self._answered(hist[i + 1:], m, now):
                    answered += 1
                else:
                    slow.append(time.strftime("%m-%d %H:%M", time.localtime(m.create_time)))
            if m.sender in masters and CORRECT_RE.search(m.text or ""):
                prev = next((x for x in reversed(hist[:i]) if x.is_self), None)
                quoted_bot = (m.quote or {}).get("sender") == me
                if quoted_bot or (prev is not None and m.create_time - prev.create_time <= CORRECT_AFTER):
                    corrections.append(time.strftime("%m-%d %H:%M", time.localtime(m.create_time)))
        return {"users": len(users), "bot": len(bot), "speakers": len({m.sender for m in users}),
                "asks": asks, "answered": answered, "slow": slow, "corrections": corrections}

    @staticmethod
    def _answered(after: list["Message"], m: "Message", now: float) -> bool:
        for x in after:
            if x.create_time - m.create_time > ANSWER_SEC:
                return False
            if not x.is_self:
                continue
            if m.sender in at_users(x.source) or (x.quote or {}).get("sender") == m.sender:
                return True
            # 紧跟着的那句（中间没别人插话）也算回了
            between = [y for y in after if y.create_time < x.create_time and not y.is_self and y.sender != m.sender]
            if not between:
                return True
        return now - m.create_time < ANSWER_SEC   # 还在 30 分钟内的不算漏

    def dm_stats(self, since: float) -> dict:
        owner = self.b.owner_chat() if hasattr(self.b, "owner_chat") else ""
        if not owner or owner == "filehelper":
            return {}
        hist = self.b.reader.history(owner, int(since))
        return {"bot": sum(1 for m in hist if m.is_self), "owner": sum(1 for m in hist if not m.is_self)}

    def report(self, now: float | None = None) -> str:
        now = now or time.time()
        since = now - WEEK
        lines = [f"【浮汐每周自检】{time.strftime('%m-%d', time.localtime(since))} ～ {time.strftime('%m-%d', time.localtime(now))}"]
        for chat in self._groups():
            try:
                s = self.group_stats(chat, since, now)
            except Exception as e:
                lines.append(f"「{self.b.name_of(chat)}」读不到记录：{e}")
                continue
            ratio = f"{s['bot'] / s['users']:.1f} 倍" if s["users"] else "—"
            flag = "（超了，目标 0.5 倍以内）" if s["users"] and s["bot"] > s["users"] / 2 else ""
            lines.append(f"「{self.b.name_of(chat)}」群友 {s['users']} 句（{s['speakers']} 人），浮汐 {s['bot']} 句，是群友的 {ratio}{flag}")
            if s["asks"]:
                miss = f"，没回上：{'、'.join(s['slow'][:5])}" if s["slow"] else ""
                lines.append(f"  @ 浮汐 {s['asks']} 次，30 分钟内回了 {s['answered']} 次{miss}")
            if s["corrections"]:
                lines.append(f"  被你纠正 {len(s['corrections'])} 次：{'、'.join(s['corrections'][:5])}")
        missed = [x for x in list(getattr(self.b, "missed", None) or []) if x.get("ts", 0) >= since]
        if missed:
            why: dict[str, int] = {}
            for x in missed:
                k = str(x.get("reason") or "")[:12]
                why[k] = why.get(k, 0) + 1
            lines.append("出错没回上的 @：" + "、".join(f"{k} {v} 次" for k, v in why.items()) + "（都自动补过一次）")
        dm = self.dm_stats(since)
        if dm:
            lines.append(f"私聊：浮汐发给你 {dm['bot']} 条（每天 {dm['bot'] / 7:.0f} 条），你发了 {dm['owner']} 条")
        oa = getattr(self.b, "owner_answers", None)
        n = oa.saved_since(since) if oa is not None else 0
        if n:
            lines.append(f"从你在群里的解答记了 {n} 条问答（/资料 问答 看）")
        return "\n".join(lines)
