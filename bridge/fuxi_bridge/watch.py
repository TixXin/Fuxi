"""同类用户需求周报：浮汐号在别的同类软件用户群里（设置「只读的同类群」），每周读一遍，私聊主人一份需求和抱怨排行。

只读：这些群里浮汐不回话、不收反馈、不跑命令（app.poll_once 直接跳过），也不拉人、不发广告。
报告里不带群友名字：交给模型前把发言人换成「用户1」「用户2」。
每周到点（设置「同类周报时间」，默认「周六 10:00」，空 = 不发）读最近 7 天的文字消息，按「需求 / 抱怨 / 提到的同类产品 /
对照浮屿已有功能」写成一份不超过 900 字的报告，走 notify_owner（守主人通知时段）。遥控 /同类 立刻出一份。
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

log = logging.getLogger("fuxi.watch")

CATCH_UP = 20 * 3600
WEEK = 7 * 86400
MAX_CHARS = 30000
LINE_MAX = 150
TOPIC = re.compile(r"岛|插件|功能|设置|卡|内存|cpu|占用|bug|崩|闪退|希望|能不能|可不可以|建议|想要|要是|什么时候|"
                   r"音乐|歌词|通知|微信|待办|日历|截图|电量|天气|贴边|隐藏|全屏|游戏|透明|玻璃|主题|更新|版本|"
                   r"不好用|难用|臃肿|丑|好看|卸载|换成|对比|比.{0,6}好", re.I)
SYSTEM = """你在帮桌面灵动岛软件「浮屿」的开发者看一个同类软件的用户群（不是浮屿的群）。下面是这个群最近一周的聊天（发言人已匿名），以及浮屿现有功能的目录。
写一份给开发者的周报，纯文本、不用 markdown 符号，不超过 900 字，分这几段：
1. 需求排行：用户想要的功能，按提到的次数从多到少，最多 6 条，每条写「主题（约 N 次）：一句话说清想要什么」；
2. 抱怨排行：用户嫌弃、遇到的问题，同样排序，最多 5 条；
3. 提到的同类产品：哪个产品、用户怎么评价，没有就写「无」；
4. 对照浮屿：上面的需求里，浮屿功能目录里已经有的写「已有：功能名」，目录里没有的写「没有」，看不出来写「不确定」；
5. 值得浮屿做的三件事：结合次数和浮屿缺的，一句话一件。
只根据聊天内容写，不编次数、不编用户没说的；不要出现任何群友的昵称。"""


class WatchReport:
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

    def groups(self) -> list[str]:
        out = []
        for g in self.b.cfg.get("watch_groups") or []:
            try:
                c = g if str(g).endswith("@chatroom") else self.b.resolve_chat(g)
            except Exception:
                continue
            if c not in out:
                out.append(c)
        return out

    def is_watched(self, chat: str) -> bool:
        groups = self.b.cfg.get("watch_groups") or []
        return bool(groups) and chat.endswith("@chatroom") and (chat in groups or self.b.name_of(chat) in groups)

    # ---- 材料 ----
    def material(self, chat: str, since: float) -> tuple[str, int, int]:
        """（匿名后的聊天文本，消息条数，发言人数）。和软件相关的话优先，超长从闲聊里砍。"""
        hist = [m for m in self.b.reader.history(chat, int(since))
                if not m.is_self and m.type in ("text", "quote") and len((m.text or "").strip()) >= 4]
        alias: dict[str, str] = {}
        lines: list[tuple[bool, str]] = []
        for m in hist:
            who = alias.setdefault(m.sender, f"用户{len(alias) + 1}")
            text = re.sub(r"@\S+[\s ]*", "", " ".join((m.text or "").split()))[:LINE_MAX]
            when = time.strftime("%m-%d %H:%M", time.localtime(m.create_time))
            lines.append((bool(TOPIC.search(text)), f"{when} {who}：{text}"))
        total = sum(len(x) + 1 for _, x in lines)
        if total > MAX_CHARS:   # 先砍闲聊，再从最早的砍
            keep = [x for x in lines if x[0]]
            rest = [x for x in lines if not x[0]]
            budget = MAX_CHARS - sum(len(x) + 1 for _, x in keep)
            kept_rest = []
            for item in reversed(rest):
                if budget - len(item[1]) - 1 < 0:
                    break
                budget -= len(item[1]) + 1
                kept_rest.append(item)
            chosen = set(id(x) for x in keep + kept_rest)
            lines = [x for x in lines if id(x) in chosen]
            while lines and sum(len(x) + 1 for _, x in lines) > MAX_CHARS:
                lines.pop(0)
        return "\n".join(x for _, x in lines), len(hist), len(alias)

    def features(self) -> str:
        kn = getattr(self.b, "knowledge", None)
        titles: list[str] = []
        for c in getattr(getattr(kn, "index", None), "chunks", None) or []:
            if c.source.startswith("docs/features/") and c.title not in titles:
                titles.append(c.title)
        return "、".join(titles[:120]) or "（功能文档还没同步）"

    # ---- 出报告 ----
    def run(self, now: float | None = None) -> str:
        now = now or time.time()
        groups = self.groups()
        if not groups:
            return "没设「只读的同类群」，/设置 只读的同类群 群名 加上。"
        complete = getattr(getattr(self.b, "feedback", None), "complete", None)
        if not complete:
            return "模型不可用，出不了周报。"
        if not self._busy.acquire(blocking=False):
            return "上一份还在写。"
        try:
            out = []
            for chat in groups:
                text, n, people = self.material(chat, now - WEEK)
                name = self.b.name_of(chat)
                if n < 20:
                    out.append(f"「{name}」这周只有 {n} 条消息，不出周报。")
                    continue
                body = complete(SYSTEM, f"浮屿现有功能目录：{self.features()}\n\n群聊（最近 7 天，{n} 条、{people} 人）：\n{text}")
                body = re.sub(r"\*\*|^#+\s*", "", body or "", flags=re.M).strip()
                out.append(f"【同类用户周报】「{name}」{time.strftime('%m-%d', time.localtime(now - WEEK))} ～ "
                           f"{time.strftime('%m-%d', time.localtime(now))}，{n} 条、{people} 人说话\n{body}")
            return "\n\n".join(out)
        except Exception as e:
            log.exception("同类周报出错")
            return f"同类周报出错：{e}"
        finally:
            self._busy.release()

    def tick(self, now: float | None = None) -> None:
        now = now or time.time()
        if not self.groups():
            return
        slot = weekly.due(now, self.b.cfg.get("watch_report_at") or "", self.state.get("slot"), CATCH_UP)
        if slot is None or getattr(self.b, "halted", ""):
            return
        self.state["slot"] = slot
        self._save()
        self.b.notify_owner(self.run(now))
