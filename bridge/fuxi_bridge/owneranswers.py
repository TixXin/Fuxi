"""主人在用户群里答了群友的提问：当天就记进本地问答（/资料 问答 看），浮汐下次被问到同样的问题就照着答。

复盘时「通知看不到内容」被问了 3 次：主人 11-26 在群里答过，11-30 浮汐还说「没把握」。

认法：主人的话引用了群友的提问，或 @ 了 30 分钟内在群里提过问的那位群友。先让模型判断这是不是一条能复用的答案
（「在修了」「好的」「我看看」不算），是就整理成一问一答存起来；和已有问答重复的不存。只在反馈群里看，
设置「记下主人的解答」关掉就不记。每周自检里报这周记了几条。
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import TYPE_CHECKING

from . import knowledge
from .messages import at_users

if TYPE_CHECKING:
    from .app import Bridge
    from .messages import Message

log = logging.getLogger("fuxi.owneranswers")

ASK_WINDOW = 30 * 60
MIN_ANSWER = 6
SYSTEM = ("你在帮一个软件（浮屿，桌面悬浮岛）的开发者整理群里的问答。下面是群友的提问和开发者的回答。"
          "判断开发者这句是不是一条以后别人再问也能直接照着答的答案：「在修了」「好的」「我看看」「下个版本」、"
          "只针对这一个人的处理、闲聊、没说清楚的都不算。是的话，把问题改写成通用的一句问法（不带人名），"
          "答案照开发者的意思写清楚，不添开发者没说的内容。"
          '只输出 JSON：{"keep": true 或 false, "q": "问题", "a": "答案"}')


class OwnerAnswers:
    def __init__(self, bridge: "Bridge"):
        self.b = bridge
        self._lock = threading.Lock()
        self.asked: dict[tuple[str, str], tuple[float, str]] = {}   # (群, 群友) → (时间, 最近一句提问)
        self.saved: list[float] = []                                 # 这次运行记下的时间（每周自检用）

    def observe(self, m: "Message", text: str, role: str) -> None:
        if not self.b.cfg.get("learn_owner_answers") or m.is_self or m.type not in ("text", "quote"):
            return
        now = float(m.create_time)
        if role != "owner":
            if knowledge.is_question(text):
                with self._lock:
                    self.asked[(m.chat, m.sender)] = (now, text[:300])
            return
        q = self._question_for(m, now)
        answer = re.sub(r"@\S+[\s ]*", "", m.text or "").strip()
        if not q or len(answer) < MIN_ANSWER:
            return
        pool = getattr(self.b, "pool", None)
        (pool.submit if pool is not None else (lambda f, *a: f(*a)))(self._learn, q, answer)

    def _question_for(self, m: "Message", now: float) -> str:
        quote = m.quote or {}
        masters = set(getattr(self.b, "masters", None) or [])
        if quote and quote.get("sender") not in masters and quote.get("sender") != getattr(self.b, "self_wxid", ""):
            qt = str(quote.get("text") or "")
            return qt[:300] if knowledge.is_question(qt) else ""
        with self._lock:
            for wxid in at_users(m.source):
                got = self.asked.get((m.chat, wxid))
                if got and now - got[0] <= ASK_WINDOW:
                    return got[1]
        return ""

    def _learn(self, q: str, a: str) -> None:
        kn = getattr(self.b, "knowledge", None)
        complete = getattr(getattr(self.b, "feedback", None), "complete", None)
        if kn is None or not complete:
            return
        try:
            raw = complete(SYSTEM, f"群友问：{q}\n开发者答：{a[:800]}")
            m = re.search(r"\{[\s\S]*\}", raw or "")
            data = json.loads(m.group(0)) if m else {}
        except Exception as e:
            log.warning("整理主人的解答失败：%s", e)
            return
        if not data.get("keep"):
            return
        nq, na = str(data.get("q") or "").strip()[:120], str(data.get("a") or "").strip()[:1000]
        if not nq or not na:
            return
        have = {re.sub(r"\W", "", f.get("q") or "") for f in kn.faq_list()}
        if re.sub(r"\W", "", nq) in have:
            return
        try:
            kn.faq_save(nq, na)
        except ValueError as e:
            log.info("主人的解答没记：%s", e)
            return
        with self._lock:
            self.saved = [t for t in self.saved if t > time.time() - 30 * 86400] + [time.time()]
        log.info("记下主人的解答：%s", nq)

    def saved_since(self, since: float) -> int:
        with self._lock:
            return sum(1 for t in self.saved if t >= since)
