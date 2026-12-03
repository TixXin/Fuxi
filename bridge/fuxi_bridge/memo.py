"""桥接层自己说的话补记进内核记忆；记住最近发到私聊的通知里提到了哪些 PR。

浮汐说出去的话有两条出口：内核 webhook 生成的回复（内核自己记得），和桥接层直接发的消息 ——
给主人的通知（代理出 PR、发版预览、反馈摘要）、/指令和主人自然语言指令的回复、定时消息、管理台代发。
后一类以前不进内核记忆：主人隔几个小时回一句「合并」「刚才那个」，内核不知道前文，只能瞎猜。

- bot_sent：发送线程每发成一条（source 属于 NOTE_SOURCES）就排队补记成内核里的一条 assistant 发言；
- user_said：被桥接层接走、没交给内核的发言（/指令、主人自然语言操控）补记成 user 发言；
- 发到私聊的文字里带 GitHub PR 链接的记成「通知」：主人之后回一句「合并」，靠它对上是哪个 PR。

补记走后台队列，内核不在就重试两次后丢弃（只记日志），不拖慢发送。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import re
import threading
import time

log = logging.getLogger("fuxi.memo")

# 内核 webhook 的回复（bot）内核自己记了；主动搭话（care）走 /api/care/sent；提醒（reminder）是内核自己生成的；
# gui 是界面动作，不发消息。其余都是桥接层自己说的话。
NOTE_SOURCES = frozenset({"control", "schedule", "api", "admin", "owner-agent"})
PR_URL_RE = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
NOTICE_TTL = 48 * 3600
MAX_NOTICES = 20


def _nid(*parts) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:16]


class Memo:
    def __init__(self, kernel, path: str, background: bool = True):
        self.kernel = kernel
        self.path = path
        self.background = background
        self._q: queue.Queue = queue.Queue(maxsize=300)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.notices: dict[str, list[dict]] = self._load()

    # ---------- 补记 ----------
    def bot_sent(self, chat: str, *, text: str | None = None, image: bool = False, source: str = "control",
                 now: float | None = None) -> None:
        if not chat or source not in NOTE_SOURCES:
            return
        now = now or time.time()
        body = (text or "").strip() or ("[图片]" if image else "")
        if not body:
            return
        group = chat.endswith("@chatroom")
        self._enqueue({"chat": chat, "text": body, "group": group, "role": "assistant",
                       "nid": _nid(chat, "a", round(now, 3), body), "ts": now})
        if text and not group and source == "control":   # 只认通知；指令回复里的链接是在说已有的事
            self._remember(chat, text, now)

    def user_said(self, chat: str, text: str, *, uid: str = "", name: str = "", now: float | None = None) -> None:
        body = (text or "").strip()
        if not chat or not body:
            return
        now = now or time.time()
        self._enqueue({"chat": chat, "text": body, "group": chat.endswith("@chatroom"), "role": "user",
                       "uid": uid, "name": name, "nid": _nid(chat, "u", round(now, 3), body), "ts": now})

    def _enqueue(self, item: dict) -> None:
        if not self.background:
            self._post(item, quiet=True)
            return
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="memo", daemon=True)
            self._thread.start()
        try:
            self._q.put_nowait(item)
        except queue.Full:
            log.warning("补记队列满了，丢掉一条（%s）", item["chat"])

    def _run(self) -> None:
        while True:
            item = self._q.get()
            for attempt in range(3):
                if self._post(item, quiet=attempt < 2) or attempt == 2:
                    break
                time.sleep(2 * (attempt + 1))

    def _post(self, item: dict, quiet: bool = False) -> bool:
        try:
            self.kernel.note(item["chat"], item["text"], group=item["group"], role=item["role"],
                             uid=item.get("uid", ""), name=item.get("name", ""), nid=item["nid"], ts=item["ts"])
            return True
        except Exception as e:
            (log.debug if quiet else log.info)("补记到内核失败（%s）：%s", item["chat"], e)
            return False

    # ---------- 通知里的 PR ----------
    def _remember(self, chat: str, text: str, now: float) -> None:
        prs: list[list] = []
        for m in PR_URL_RE.finditer(text):
            ref = [m.group(1), int(m.group(2))]
            if ref not in prs:
                prs.append(ref)
        if not prs:
            return
        head = text.strip().splitlines()[0][:80]
        with self._lock:
            kept = [n for n in self.notices.get(chat, []) if now - n["ts"] <= NOTICE_TTL]
            kept.append({"ts": now, "prs": prs, "head": head})
            self.notices[chat] = kept[-MAX_NOTICES:]
            self._save()

    def recent_notices(self, chat: str, now: float | None = None) -> list[dict]:
        """48 小时内发到这个私聊、带 PR 链接的通知，最新在前。"""
        now = now or time.time()
        with self._lock:
            items = [n for n in self.notices.get(chat, []) if now - n["ts"] <= NOTICE_TTL]
        return sorted(items, key=lambda n: -n["ts"])

    def latest_prs(self, chat: str, now: float | None = None) -> list[tuple[str, int]]:
        """最近一条带 PR 链接的通知里的 PR（主人回「合并」默认指它们）。"""
        recent = self.recent_notices(chat, now)
        return [(r, int(n)) for r, n in recent[0]["prs"]] if recent else []

    def forget_pr(self, repo: str, number: int) -> None:
        """PR 合并或关闭了：从通知里拿掉，免得下次「合并」又指到它。"""
        key = [repo.lower(), int(number)]
        with self._lock:
            changed = False
            for chat, items in list(self.notices.items()):
                for n in items:
                    left = [p for p in n["prs"] if [p[0].lower(), int(p[1])] != key]
                    if len(left) != len(n["prs"]):
                        n["prs"] = left
                        changed = True
                self.notices[chat] = [n for n in items if n["prs"]]
            if changed:
                self._save()

    # ---------- 持久化 ----------
    def _load(self) -> dict[str, list[dict]]:
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.notices, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("保存通知记录失败：%s", e)
