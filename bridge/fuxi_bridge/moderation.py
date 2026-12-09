"""群治理：反馈群里有人疑似发广告或刷屏时私聊提醒主人。浮汐只提醒，不踢人、不撤回、不在群里说。

广告：规则先打分（引流词、外部群码 / 陌生链接、名片、小程序、手机号、刚进群就发），到 3 分交给模型判断是不是广告、
引流或诈骗（浮屿群里常聊「代理」「插件」「下载」，规则只挑候选，模型说是才提醒；模型不可用时照规则提醒）。
刷屏：同一个人 60 秒内发 12 条以上，或 10 分钟内同一段话（4 个字以上）发 3 次；或 3 个以上的人 10 分钟内发同一段话（群发引流）。
不管：主人、浮汐自己、系统消息。同一个人同一类问题 6 小时内只提醒一次。设置「群治理提醒」关掉就不看。
记录在 /state/moderation.json（最近 100 条），遥控 /群管 看。
"""

from __future__ import annotations

import collections
import json
import logging
import os
import re
import threading
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .app import Bridge
    from .messages import Message

log = logging.getLogger("fuxi.moderation")

AD_WORDS = re.compile(
    r"加(?:我)?(?:微信|vx|v信|薇信|威信|qq|好友领)|(?:vx|v信|薇信|威信|wx|微信号)[:：\s]*[a-z][\w-]{5,}|兼职|日[赚结入]|"
    r"刷单|返利|返现|引流|免费领|扫码(?:领|进群|加)|私聊我|带你赚|副业|网贷|贷款|博彩|彩票|裸聊|约炮|代开发票|"
    r"低价出|砍一刀|助力|躺赚|稳赚|收益|佣金|招聘.{0,6}(?:日结|宝妈)|宝妈", re.I)
LINK = re.compile(r"https?://[^\s，。]+|www\.[^\s，。]+", re.I)
SAFE_LINK = re.compile(r"github\.com|githubusercontent|tix\.xin|fuyu|gitee\.com|bilibili\.com|b23\.tv|apple\.com|microsoft\.com", re.I)
GROUP_INVITE = re.compile(r"weixin\.qq\.com/g/|群聊邀请|邀请你加入群聊", re.I)
PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
AD_SCORE = 3
NEW_MEMBER = 30 * 60
FLOOD_N, FLOOD_SEC = 12, 60
REPEAT_N, REPEAT_SEC = 3, 600
RAID_N = 3
COOLDOWN = 6 * 3600
KEEP = 100
SYSTEM = ("你在帮一个软件用户交流群（浮屿，桌面灵动岛软件）的群主看群消息。判断下面这条消息是不是广告、引流、拉人进别的群、"
          "推销、兼职刷单或诈骗。正常聊软件、分享软件相关链接、问问题、聊网络代理设置都不算。"
          '只输出 JSON：{"spam": true 或 false, "why": "一句话"}')


def ad_score(text: str, mtype: str = "text", new_member: bool = False) -> tuple[int, list[str]]:
    """广告规则分和命中的理由。"""
    score, why = 0, []
    words = sorted({m.group(0) for m in AD_WORDS.finditer(text or "")})
    if words:
        score += min(4, 2 * len(words))
        why.append("引流词「" + "、".join(words[:3]) + "」")
    if GROUP_INVITE.search(text or ""):
        score += 2
        why.append("拉人进别的群")
    links = [u for u in LINK.findall(text or "") if not SAFE_LINK.search(u)]
    if links:
        score += 1
        why.append("陌生链接")
    if mtype == "card":
        score += 2
        why.append("发名片")
    if "[小程序]" in (text or "") or mtype == "miniapp":
        score += 1
        why.append("小程序")
    if PHONE.search(text or ""):
        score += 1
        why.append("手机号")
    if new_member and score:
        score += 1
        why.append("刚进群")
    return score, why


def _norm(text: str) -> str:
    return re.sub(r"\s+|[，。！？!?~～.、]", "", text or "")


class Moderation:
    def __init__(self, bridge: "Bridge", path: str):
        self.b = bridge
        self.path = path
        self._lock = threading.Lock()
        self.recent: dict[tuple[str, str], collections.deque] = {}    # (群, 人) → 最近消息时间
        self.texts: dict[str, collections.deque] = {}                 # 群 → (时间, 人, 规整后的话)
        self.joined: dict[tuple[str, str], float] = {}                # (群, 人) → 进群时间
        self.state = self._load()

    def _load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
        return {"flags": [], "told": {}}

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=1)
        os.replace(self.path + ".tmp", self.path)

    def note_join(self, chat: str, wxid: str, ts: float) -> None:
        self.joined[(chat, wxid)] = ts

    # ---- 看消息 ----
    def observe(self, m: "Message", name: str, text: str) -> str:
        """返回提醒的类别（ad / flood），没事返回空串。"""
        if not self.b.cfg.get("group_moderation") or m.is_self or not m.sender or m.type in ("system", "revoke"):
            return ""
        if m.sender in set(getattr(self.b, "masters", None) or []):
            return ""
        ts = float(m.create_time)
        kind, why = self._flood(m, ts, text), []
        if kind:
            why = [kind]
            kind = "flood"
        else:
            new = ts - self.joined.get((m.chat, m.sender), 0) < NEW_MEMBER
            score, why = ad_score(text, m.type, new)
            if score < AD_SCORE:
                return ""
            verdict = self._confirm(text)
            if verdict is False:
                log.info("群治理：%s 的消息规则 %d 分，模型说不是广告", name, score)
                return ""
            if isinstance(verdict, str) and verdict:
                why.append(f"模型：{verdict}")
            kind = "ad"
        self._flag(m, name, text, kind, why, ts)
        return kind

    def _flood(self, m: "Message", ts: float, text: str) -> str:
        with self._lock:
            dq = self.recent.setdefault((m.chat, m.sender), collections.deque(maxlen=FLOOD_N * 2))
            dq.append(ts)
            if sum(1 for t in dq if t > ts - FLOOD_SEC) >= FLOOD_N:
                return f"60 秒内发了 {FLOOD_N} 条以上"
            n = _norm(text)
            if len(n) < 4 or m.type in ("image", "emoji", "voice"):
                return ""
            tq = self.texts.setdefault(m.chat, collections.deque(maxlen=200))
            tq.append((ts, m.sender, n))
            same = [(t, s) for t, s, x in tq if x == n and t > ts - REPEAT_SEC]
            if sum(1 for _, s in same if s == m.sender) >= REPEAT_N:
                return f"10 分钟内同一段话发了 {REPEAT_N} 次"
            if len({s for _, s in same}) >= RAID_N:
                return f"{RAID_N} 个以上的人发同一段话"
        return ""

    def _confirm(self, text: str):
        """模型判断：True / False / 理由字符串；模型不可用返回 None（照规则提醒）。"""
        complete = getattr(getattr(self.b, "feedback", None), "complete", None)
        if not complete:
            return None
        try:
            raw = complete(SYSTEM, (text or "")[:600])
            m = re.search(r"\{[\s\S]*\}", raw or "")
            data = json.loads(m.group(0)) if m else {}
        except Exception as e:
            log.warning("群治理模型判断失败：%s", e)
            return None
        if data.get("spam") is False:
            return False
        if data.get("spam") is True:
            return str(data.get("why") or "")[:60] or True
        return None

    def _flag(self, m: "Message", name: str, text: str, kind: str, why: list[str], ts: float) -> None:
        key = f"{m.chat}|{m.sender}|{kind}"
        with self._lock:
            told = self.state.setdefault("told", {})
            tell = ts - float(told.get(key) or 0) >= COOLDOWN
            if tell:
                told[key] = ts
                cut = ts - COOLDOWN
                self.state["told"] = {k: v for k, v in told.items() if float(v) > cut}
            flags = self.state.setdefault("flags", [])
            flags.append({"ts": ts, "chat": m.chat, "sender": m.sender, "name": name, "kind": kind,
                          "why": why, "text": (text or "")[:200], "told": tell})
            self.state["flags"] = flags[-KEEP:]
            self._save()
        log.info("群治理：%s 的 %s 疑似%s（%s）%s", self.b.name_of(m.chat), name, "刷屏" if kind == "flood" else "广告",
                 "；".join(why), "，私聊主人" if tell else "，6 小时内提醒过")
        if tell:
            what = "刷屏" if kind == "flood" else "发广告"
            excerpt = re.sub(r"\s+", " ", text or "").strip()[:80]
            (getattr(self.b, "notify_owner", None) or self.b.tell_owner)(
                f"【群治理】「{self.b.name_of(m.chat)}」里 {name} 疑似{what}（{'；'.join(why)}）：「{excerpt}」\n"
                "浮汐不踢人也不在群里说；要处理就在群里移除或提醒他。/群管 看最近记录。")

    # ---- 遥控 ----
    def listing(self, n: int = 10) -> str:
        on = "开" if self.b.cfg.get("group_moderation") else "关"
        flags = self.state.get("flags") or []
        if not flags:
            return f"群治理提醒：{on}；还没有疑似广告或刷屏的记录。"
        lines = [f"群治理提醒：{on}；最近 {min(n, len(flags))} 条（共记 {len(flags)} 条）："]
        for f in flags[-n:][::-1]:
            lines.append(f"- {time.strftime('%m-%d %H:%M', time.localtime(f['ts']))} {self.b.name_of(f['chat'])} "
                         f"{f.get('name') or ''}：{'刷屏' if f['kind'] == 'flood' else '广告'}（{'；'.join(f.get('why') or [])}）"
                         f"「{f.get('text', '')[:40]}」")
        return "\n".join(lines)
