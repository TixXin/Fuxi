"""后台任务登记：调研等要在电脑上跑很久的活，建了任务才算真答应主人。

  - 存 /state/jobs/jobs.json（最近 200 条），结果全文存 /state/jobs/files/<编号>.md；
  - 状态：queued 排队 → running 电脑领走在跑 → done / failed / cancelled；
  - 电脑端守护进程长轮询领任务（POST /tasks/claim），跑的时候每分钟心跳（带当前阶段），
    完成回传摘要和全文（POST /tasks/<编号>/finish）；主人 /任务 停 N 取消后，下一次心跳告诉电脑停手；
  - 跑着的任务超过 STALE_SEC 没心跳算失败（电脑休眠或守护进程重启），不自动重跑，免得重复花钱；
  - 通用：kind 区分种类（research 调研；以后远程会话、自动驾驶条目也可以登记），
    on_finish[kind] 是收尾回调（发结果给主人等）。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Callable

log = logging.getLogger("fuxi.jobs")

STATUSES = ("queued", "running", "done", "failed", "cancelled")
STATUS_ZH = {"queued": "排队", "running": "在跑", "done": "完成", "failed": "失败", "cancelled": "已取消"}
ACTIVE = ("queued", "running")
KEEP = 200            # jobs.json 最多留多少条
STALE_SEC = 15 * 60   # 跑着的任务这么久没心跳算失败
WORKER_ONLINE_SEC = 90  # 领任务的守护进程这么久内来过算在线
TURN_SEC = 120        # created_this_turn：这么久内为该会话建的任务算「这一轮」建的


class JobError(Exception):
    def __init__(self, msg: str, code: int = 400):
        super().__init__(msg)
        self.code = code


class JobStore:
    def __init__(self, root: str):
        self.root = root
        self.files = os.path.join(root, "files")
        os.makedirs(self.files, mode=0o700, exist_ok=True)
        self.path = os.path.join(root, "jobs.json")
        self._cond = threading.Condition(threading.RLock())
        self.items: list[dict] = []
        self.next_id = 1
        self.workers: dict[str, dict] = {}     # kind -> {host, last_seen}
        self.on_finish: dict[str, Callable[[dict], None]] = {}
        self._load()

    # ---- 存取 ----
    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            self.items = [i for i in data.get("items") or [] if isinstance(i, dict)]
            self.next_id = max(int(data.get("next_id") or 1), max((int(i["id"]) for i in self.items), default=0) + 1)
        except (OSError, ValueError, TypeError, KeyError):
            self.items, self.next_id = [], 1

    def _save(self) -> None:
        self.items = self.items[-KEEP:]
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"next_id": self.next_id, "items": self.items}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    def get(self, jid) -> dict | None:
        try:
            jid = int(str(jid).lstrip("#"))
        except ValueError:
            return None
        with self._cond:
            for it in self.items:
                if it["id"] == jid:
                    return it
        return None

    def _must(self, jid) -> dict:
        it = self.get(jid)
        if not it:
            raise JobError(f"没有任务 #{jid}", 404)
        return it

    def list(self, limit: int = 10, kind: str = "") -> list[dict]:
        with self._cond:
            rows = [i for i in self.items if not kind or i["kind"] == kind]
        return list(reversed(rows))[:limit]

    def set_fields(self, jid, **kw) -> dict:
        with self._cond:
            it = self._must(jid)
            it.update(kw)
            self._save()
            return it

    def report_text(self, it: dict) -> str:
        fp = it.get("result_file") or ""
        if not fp or not os.path.exists(fp):
            return ""
        with open(fp, encoding="utf-8") as f:
            return f.read()

    # ---- 主人侧 ----
    def create(self, kind: str, title: str, payload: dict | None = None, chat: str = "",
               now: float | None = None) -> dict:
        now = now or time.time()
        with self._cond:
            it = {
                "id": self.next_id, "kind": kind, "title": (title or "").strip()[:80] or kind,
                "status": "queued", "stage": "排队等电脑领取", "chat": chat, "payload": dict(payload or {}),
                "created_at": now, "started_at": 0.0, "heartbeat_at": 0.0, "finished_at": 0.0,
                "host": "", "summary": "", "result_file": "", "error": "", "budget_error": False,
                "meta": {}, "delivered": False,
            }
            self.next_id += 1
            self.items.append(it)
            self._save()
            self._cond.notify_all()
        log.warning("新任务 #%d（%s）：%s", it["id"], kind, it["title"])
        return it

    def cancel(self, jid) -> dict:
        with self._cond:
            it = self._must(jid)
            if it["status"] not in ACTIVE:
                raise JobError(f"任务 #{it['id']} 现在是「{STATUS_ZH[it['status']]}」，不用停")
            it["status"] = "cancelled"
            it["stage"] = "主人取消" + ("（等电脑下次心跳时停手）" if it["started_at"] else "")
            it["finished_at"] = time.time()
            self._save()
        log.warning("任务 #%d 已取消", it["id"])
        return it

    def count_today(self, kind: str, now: float | None = None) -> int:
        """今天建了几个（排队时就被取消的不算，开跑过的都算，因为钱已经花了）。"""
        lt = time.localtime(now or time.time())
        start = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        with self._cond:
            return sum(1 for i in self.items if i["kind"] == kind and i["created_at"] >= start
                       and not (i["status"] == "cancelled" and not i["started_at"]))

    def created_this_turn(self, chat: str = "", now: float | None = None, window: float = TURN_SEC) -> list[dict]:
        """这一轮（window 秒内）给该会话建的任务：回复里答应「跑完发你」之前，先确认真有任务在。"""
        now = now or time.time()
        with self._cond:
            return [dict(i) for i in self.items
                    if now - i["created_at"] <= window and (not chat or i.get("chat") == chat)]

    def worker_online(self, kind: str, now: float | None = None) -> tuple[bool, float]:
        """(在线, 上次来领的时间)；从没来过时间为 0。"""
        w = self.workers.get(kind) or {}
        seen = float(w.get("last_seen") or 0)
        return (seen > 0 and (now or time.time()) - seen <= WORKER_ONLINE_SEC), seen

    # ---- 电脑侧 ----
    def claim(self, kinds: list[str], host: str = "", wait: float = 0.0) -> dict | None:
        """领最早排队的一个（kinds 里的种类），没有就最多等 wait 秒。"""
        kinds = [k for k in kinds if k] or ["research"]
        deadline = time.monotonic() + max(0.0, min(float(wait), 30.0))
        with self._cond:
            while True:
                now = time.time()
                for k in kinds:
                    self.workers[k] = {"host": host, "last_seen": now}
                for it in self.items:
                    if it["status"] == "queued" and it["kind"] in kinds:
                        it.update(status="running", started_at=now, heartbeat_at=now, host=host,
                                  stage="电脑已领取，开始跑")
                        self._save()
                        log.warning("任务 #%d 被 %s 领走", it["id"], host or "电脑")
                        return dict(it)
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self._cond.wait(timeout=min(left, 5.0))

    def heartbeat(self, jid, stage: str = "") -> dict:
        """返回任务当前状态；status=cancelled 时电脑应停手。"""
        with self._cond:
            it = self._must(jid)
            if it["status"] == "running":
                it["heartbeat_at"] = time.time()
                if stage:
                    it["stage"] = stage[:120]
                self._save()
            return dict(it)

    def finish(self, jid, ok: bool, summary: str = "", report: str = "", error: str = "",
               budget_error: bool = False, meta: dict | None = None) -> dict:
        """电脑回传结果。已取消/已完成的不覆盖；心跳超时判了失败、后来又跑完的，照收。"""
        with self._cond:
            it = self._must(jid)
            if it["status"] == "cancelled" or it["status"] == "done":
                return dict(it, ignored=True)
            if report:
                fp = os.path.join(self.files, f"{it['id']}.md")
                with open(fp, "w", encoding="utf-8") as f:
                    f.write(report)
                it["result_file"] = fp
            it.update(status="done" if ok else "failed", finished_at=time.time(),
                      summary=(summary or "").strip()[:600], error=("" if ok else (error or "未知错误").strip()[:500]),
                      budget_error=bool(budget_error and not ok), meta=dict(meta or {}), delivered=False,
                      stage="完成" if ok else "失败")
            self._save()
            out = dict(it)
        log.warning("任务 #%d %s%s", out["id"], "完成" if ok else "失败：", "" if ok else out["error"][:80])
        self._fire(out)
        return out

    def reap_stale(self, now: float | None = None, stale: float = STALE_SEC) -> list[dict]:
        """跑着却太久没心跳的判失败（不重跑）。"""
        now = now or time.time()
        dead: list[dict] = []
        with self._cond:
            for it in self.items:
                if it["status"] == "running" and now - float(it["heartbeat_at"] or it["started_at"]) > stale:
                    mins = int((now - float(it["heartbeat_at"] or it["started_at"])) // 60)
                    it.update(status="failed", finished_at=now, delivered=False, stage="失败",
                              error=f"电脑 {mins} 分钟没心跳（可能休眠或守护进程重启了），没自动重跑，要的话重新发起")
                    dead.append(dict(it))
            if dead:
                self._save()
        for it in dead:
            log.warning("任务 #%d 心跳超时判失败", it["id"])
            self._fire(it)
        return dead

    def _fire(self, it: dict) -> None:
        fn = self.on_finish.get(it["kind"])
        if fn is None:
            return
        try:
            fn(it)
        except Exception:
            log.exception("任务 #%d 收尾回调出错", it["id"])

    # ---- 展示 ----
    def public(self, it: dict) -> dict:
        return {k: v for k, v in it.items() if k != "chat"}

    def line(self, it: dict, now: float | None = None) -> str:
        now = now or time.time()
        when = time.strftime("%m-%d %H:%M", time.localtime(it["created_at"]))
        bits = [f"#{it['id']} [{STATUS_ZH.get(it['status'], it['status'])}] {it['title']}（{when}）"]
        if it["status"] == "running":
            mins = int((now - float(it["started_at"] or now)) // 60)
            bits.append(f"  {it.get('stage') or '在跑'} · 已跑 {mins} 分钟")
        elif it["status"] == "failed" and it.get("error"):
            bits.append(f"  原因：{it['error'][:80]}")
        return "\n".join(bits)

    def listing(self, limit: int = 10) -> str:
        rows = self.list(limit)
        if not rows:
            return "还没有后台任务。"
        return "最近的后台任务：\n" + "\n".join(self.line(i) for i in rows) + "\n\n/任务 编号 看详情，/任务 停 编号 取消"

    def detail(self, jid) -> str:
        it = self.get(jid)
        if not it:
            return f"没有任务 #{jid}。"
        lines = [self.line(it)]
        scope = (it.get("payload") or {}).get("scope")
        if scope:
            lines.append(f"范围：{scope}")
        if it.get("summary"):
            lines.append(f"摘要：{it['summary']}")
        meta = it.get("meta") or {}
        if meta:
            lines.append("；".join(f"{k}={v}" for k, v in meta.items()))
        if it.get("result_file"):
            lines.append(f"全文：{it['result_file']}")
        return "\n".join(lines)
