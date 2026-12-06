"""每周一条「你可能不知道」：从浮屿的功能文档里挑一段，照着写成两三句话发到反馈群。

同类软件的群里「以防你们不知道」这种小贴士回应最好（「我去，不早说」），说明很多功能用户根本没发现；
浮屿群里也有同一个问题被问三遍的。所以：
- 只从 docs/features/ 的段落里挑，没发过的；优先挑跟最近两周群里提问对得上的，对不上就按文档顺序挑下一段；
- 模型只照段落改写，不加段落里没有的东西；写不出来、太长太短就这周不发；
- 设置「每周小贴士」写时间（默认「周四 12:30」，空 = 不发）；暂停、夜间下线、静默时段不发，错过了 6 小时内补；
- 遥控 /小贴士 预演下一条，/小贴士 发 立刻发。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from typing import TYPE_CHECKING

from . import weekly

if TYPE_CHECKING:
    from .app import Bridge
    from .knowledge import Chunk

log = logging.getLogger("fuxi.tips")

CATCH_UP = 6 * 3600
RECENT = 14 * 86400
HEAD = "【你可能不知道】"
SYSTEM = ("你在给桌面软件「浮屿」的用户群写一条功能小贴士。下面是浮屿文档里的一段。用两三句口语写出一个用户可能还不知道的用法："
          "在哪儿打开、怎么用、有什么用。只用段落里写了的信息，不加段落里没有的设置名、快捷键、版本号；不要客套，不要 emoji 堆砌。"
          '只输出 JSON：{"tip": "小贴士正文（40～150 字）"}；这段不适合写成小贴士（纯说明隐私、开发者文档、更新日志）就输出 {"tip": ""}。')


class WeeklyTip:
    def __init__(self, bridge: "Bridge", path: str):
        self.b = bridge
        self.path = path
        self._busy = threading.Lock()
        try:
            with open(path, encoding="utf-8") as f:
                self.state = json.load(f)
        except (OSError, ValueError):
            self.state = {}
        self.state.setdefault("used", [])

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False)
        os.replace(self.path + ".tmp", self.path)

    # ---- 挑段落 ----
    def _features(self, skip: set[str] | None = None) -> list["Chunk"]:
        kn = getattr(self.b, "knowledge", None)
        chunks = list(getattr(getattr(kn, "index", None), "chunks", None) or [])
        used = set(self.state["used"]) | (skip or set())
        return [c for c in chunks if c.source.startswith("docs/features/") and c.title not in used and len(c.text) >= 60]

    def _recent_questions(self, now: float) -> str:
        fb = getattr(self.b, "feedback", None)
        qs = [it.get("title") or "" for it in getattr(fb, "items", None) or []
              if it.get("category") == "question" and float(it.get("last_seen") or 0) >= now - RECENT]
        return " ".join(qs)

    def pick(self, now: float, skip: set[str] | None = None) -> "Chunk | None":
        cands = self._features(skip)
        if not cands:
            return None
        query = self._recent_questions(now)
        kn = self.b.knowledge
        if query:
            names = {c.title for c in cands}
            for _, c in kn.index.search(query, 40):
                if c.title in names:
                    return c
        return cands[0]

    def write(self, c: "Chunk") -> str:
        complete = getattr(getattr(self.b, "feedback", None), "complete", None)
        if not complete:
            return ""
        raw = complete(SYSTEM, f"【{c.title}】\n{c.text[:1500]}")
        m = re.search(r"\{[\s\S]*\}", raw or "")
        try:
            tip = str((json.loads(m.group(0)) if m else {}).get("tip") or "").strip()
        except ValueError:
            return ""
        return tip if 20 <= len(tip) <= 200 else ""

    # ---- 发 ----
    def run(self, now: float | None = None, dry: bool = False) -> str:
        now = now or time.time()
        if not self._busy.acquire(blocking=False):
            return "上一条还在写。"
        try:
            skip: set[str] = set()
            for _ in range(3):        # 挑到不适合写的段落就跳过，最多换三段
                c = self.pick(now, skip)
                if c is None:
                    return ("挑的几段都不适合写成小贴士，这周不发。" if skip
                            else "功能文档里的段落都发过了（或资料还没同步），这周不发。")
                tip = self.write(c)
                if tip:
                    break
                skip.add(c.title)
                if not dry:
                    self.state["used"].append(c.title)
                    self._save()
            else:
                return "挑的几段都不适合写成小贴士，这周不发。"
            text = HEAD + tip
            if dry:
                return f"【预演】下一条小贴士（来自「{c.title}」）：\n{text}"
            groups = weekly.user_groups(self.b)
            if not groups:
                return "没设反馈群，小贴士发不了。"
            from .sending import PRIO_CHATTER, SendJob
            sent = 0
            for chat in groups:
                job = self.b.send(SendJob(chat=chat, text=text, source="api", priority=PRIO_CHATTER))
                sent += bool(job.ok)
                if not job.ok:
                    log.warning("小贴士没发出去（%s）：%s", self.b.name_of(chat), job.error)
            if sent:
                self.state["used"].append(c.title)
                self.state["last"] = {"at": now, "title": c.title, "text": text}
                self._save()
                log.info("小贴士已发到 %d 个群：%s", sent, c.title)
                return f"发了（来自「{c.title}」）：\n{text}"
            return "没发出去，看日志。"
        except Exception as e:
            log.exception("小贴士出错")
            return f"小贴士出错：{e}"
        finally:
            self._busy.release()

    def tick(self, now: float | None = None) -> None:
        now = now or time.time()
        slot = weekly.due(now, self.b.cfg.get("group_tip_at") or "", self.state.get("slot"), CATCH_UP)
        if slot is None or not weekly.can_post(self.b, now):
            return
        self.state["slot"] = slot
        self._save()
        log.info("每周小贴士：%s", self.run(now).splitlines()[0])

    def command(self, arg: str) -> str:
        arg = (arg or "").strip()
        if arg in ("发", "发送", "现在发"):
            return self.run()
        last = self.state.get("last") or {}
        head = (f"上一条 {time.strftime('%m-%d', time.localtime(last['at']))}「{last.get('title')}」；"
                if last.get("at") else "")
        when = self.b.cfg.get("group_tip_at") or "（没设时间，不自动发）"
        return f"每周小贴士：{when}；{head}已发 {len(self.state['used'])} 段。\n" + self.run(dry=True)
