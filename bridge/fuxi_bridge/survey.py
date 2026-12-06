"""群里的小调查：主人以前手动在群里问「歌词不显示的举个手」「M4 用着卡不卡」，现在交给浮汐发和汇总。

遥控：
  /问卷 问题 | 选项1 | 选项2   先预览（选项可不写，不写就是开放回答）
  /问卷 发                     发到反馈群（第一个），开始收回答
  /问卷                        看进行中的调查和收到几条
  /问卷 结果                   现在就汇总一次（不结束）
  /问卷 结束                   汇总并结束
发出 24 小时后自动汇总私聊主人并结束。回答怎么认：调查发出后群友（不含主人和浮汐）的发言全交给模型，
它挑出回答了这个调查的（引用了调查、回了编号、说了自己的情况），按选项数人数、归纳理由，点名谁说了什么方便主人追问。
同一时间只进行一个调查。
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

log = logging.getLogger("fuxi.survey")

RUN_SEC = 24 * 3600
MAX_CHARS = 15000
HEAD = "【小调查】"
SYSTEM = """你在帮软件「浮屿」的开发者汇总群里的一个小调查。下面是调查内容，以及调查发出后群友的发言（「昵称：话」）。
挑出回答了这个调查的发言（引用了调查、回了选项编号、说了自己的情况都算；闲聊和别的话题不算），写一份纯文本汇总，不用 markdown 符号，不超过 600 字：
第一行：有效回答 N 人。
有选项时：每个选项几人、是谁（昵称）；没选项时：把回答归成几类，每类几人、是谁。
最后一两句：值得注意的情况（比如某个配置的人都说有问题），没有就不写。
只根据发言写，不编人数，不猜没说的。"""


class Survey:
    def __init__(self, bridge: "Bridge", path: str):
        self.b = bridge
        self.path = path
        self._lock = threading.Lock()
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

    def _owner_name(self) -> str:
        masters = getattr(self.b, "masters", None) or []
        try:
            n = self.b.name_of(masters[0]).split(" - ")[0].strip() if masters else ""
        except Exception:
            n = ""
        return n if n and not n.startswith("wxid_") else "开发者"

    def text_of(self, q: str, options: list[str]) -> str:
        lines = [HEAD + q]
        if options:
            lines.append("  ".join(f"{i}. {o}" for i, o in enumerate(options, 1)))
            lines.append(f"直接在群里回编号就行，愿意的话说说你的情况（系统、浮屿版本），浮汐整理给{self._owner_name()}。")
        else:
            lines.append(f"直接在群里回就行，浮汐整理给{self._owner_name()}。")
        return "\n".join(lines)

    # ---- 遥控 ----
    def command(self, arg: str, now: float | None = None) -> str:
        now = now or time.time()
        arg = (arg or "").strip()
        active = self.state.get("active")
        if not arg:
            if not active:
                return "现在没有进行中的调查。用法：/问卷 问题 | 选项1 | 选项2（选项可不写），预览后 /问卷 发。"
            n = len(self._replies(active, now))
            left = max(0, int((active["at"] + RUN_SEC - now) // 3600))
            return f"进行中：{active['q']}（{self.b.name_of(active['chat'])}，群友发言 {n} 条，约 {left} 小时后自动汇总）"
        if arg in ("发", "y", "发吧", "确认"):
            return self.post(now)
        if arg in ("结果", "汇总"):
            return self.summary(active or self.state.get("last") or {}, now) if (active or self.state.get("last")) else "还没有调查。"
        if arg in ("结束", "停", "停止"):
            if not active:
                return "现在没有进行中的调查。"
            return self.finish(now)
        if active:
            return f"还有一个调查在进行（{active['q']}），先 /问卷 结束。"
        parts = [p.strip() for p in re.split(r"[|｜]", arg) if p.strip()]
        q, options = parts[0][:120], [p[:30] for p in parts[1:6]]
        if len(q) < 4:
            return "问题太短了。"
        with self._lock:
            self.state["draft"] = {"q": q, "options": options, "at": now}
            self._save()
        return f"【预览】要发到「{self._target_name()}」：\n{self.text_of(q, options)}\n\n回 /问卷 发 就发出去，24 小时后汇总给你。"

    def _target(self) -> str:
        groups = weekly.user_groups(self.b)
        return groups[0] if groups else ""

    def _target_name(self) -> str:
        t = self._target()
        return self.b.name_of(t) if t else "（没设反馈群）"

    def post(self, now: float) -> str:
        draft = self.state.get("draft")
        if not draft or now - float(draft.get("at") or 0) > 3600:
            return "没有待发的调查（预览一小时内有效），先 /问卷 问题 | 选项。"
        if self.state.get("active"):
            return "还有一个调查在进行，先 /问卷 结束。"
        chat = self._target()
        if not chat:
            return "没设反馈群，发不了。"
        from .sending import SendJob
        text = self.text_of(draft["q"], draft["options"])
        job = self.b.send(SendJob(chat=chat, text=text, source="api"))
        if not job.ok:
            return f"没发出去：{job.error}"
        with self._lock:
            self.state["active"] = {**draft, "chat": chat, "at": now, "text": text}
            self.state.pop("draft", None)
            self._save()
        return f"发到「{self.b.name_of(chat)}」了，24 小时后汇总给你（/问卷 看进度）。"

    # ---- 收和汇总 ----
    def _replies(self, sv: dict, now: float) -> list[str]:
        masters = set(getattr(self.b, "masters", None) or [])
        end = float(sv["at"]) + RUN_SEC
        out = []
        for m in self.b.reader.history(sv["chat"], int(sv["at"])):
            if m.is_self or m.sender in masters or m.type not in ("text", "quote", "image") or m.create_time > end:
                continue
            text = " ".join((m.text or "").split())
            if (m.quote or {}).get("text", "").startswith(HEAD):
                text += "（引用了这个调查）"
            out.append(f"{self.b.name_of(m.sender) if m.sender else '群友'}：{text[:200]}")
        return out

    def summary(self, sv: dict, now: float) -> str:
        complete = getattr(getattr(self.b, "feedback", None), "complete", None)
        replies = self._replies(sv, now)
        head = f"【调查汇总】{sv['q']}"
        if not replies:
            return head + "\n还没有群友说话。"
        if not complete:
            return head + f"\n群友发言 {len(replies)} 条（模型不可用，没法整理）。"
        body = "\n".join(replies)
        if len(body) > MAX_CHARS:
            body = body[:MAX_CHARS]
        opts = "；".join(f"{i}. {o}" for i, o in enumerate(sv.get("options") or [], 1)) or "（开放回答）"
        res = complete(SYSTEM, f"调查：{sv['q']}\n选项：{opts}\n\n发言：\n{body}")
        return head + "\n" + re.sub(r"\*\*|^#+\s*", "", res or "", flags=re.M).strip()

    def finish(self, now: float) -> str:
        with self._lock:
            sv = self.state.pop("active", None)
            if sv:
                self.state["last"] = sv
            self._save()
        return self.summary(sv, now) if sv else "现在没有进行中的调查。"

    def tick(self, now: float | None = None) -> None:
        now = now or time.time()
        sv = self.state.get("active")
        if sv and now - float(sv["at"]) >= RUN_SEC:
            try:
                self.b.notify_owner(self.finish(now))
            except Exception:
                log.exception("调查汇总出错")
