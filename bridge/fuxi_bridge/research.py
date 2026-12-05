"""联网调研：主人说「全网调研 XX 出个报告私发我」时建一个 research 任务，Mac 上跑完把报告私发主人。

  - 主人工具 research / 遥控 /调研 主题：检查开关和每日上限，建任务（jobs.py），回任务编号——任务真的在，才答应「跑完发你」；
  - Mac 端 scripts/research/fuxi-research.py 领任务：默认 `claude -p` 只开 WebSearch/WebFetch，
    或按设置「调研引擎」走 gemini-api deep-research；每分钟心跳，跑完回传 ≤300 字摘要和 Markdown 全文；
  - 收尾：私聊主人摘要，全文按段发（桥接还不会发文件消息）；失败私发原因，额度/预算类错误特别提示且不重跑；
  - 跟其他被动提醒一样守「主人通知时段」：时段外跑完的先存着，到点再发。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import TYPE_CHECKING

from . import outreach
from .sending import SendJob, _h

if TYPE_CHECKING:
    from .app import Bridge
    from .jobs import JobStore

log = logging.getLogger("fuxi.research")

KIND = "research"
CHUNK = 1500         # 报告分段：每段字数上限
MAX_CHUNKS = 12      # 最多发几段，超出截断并说明全文位置
DELIVER_DAYS = 3     # 超过这么多天还没送达的不再补发
MAX_TRIES = 3        # 发送失败最多补发几次
ENGINE_ZH = {"claude": "Claude（WebSearch）", "gemini": "Gemini Deep Research"}


def split_report(text: str, limit: int = CHUNK, max_chunks: int = MAX_CHUNKS) -> tuple[list[str], int]:
    """按空行/换行切段，返回 (段落列表, 截掉的字数)。"""
    s = (text or "").strip()
    chunks: list[str] = []
    cur = ""
    for para in s.split("\n\n"):
        cand = f"{cur}\n\n{para}" if cur else para
        if len(cand) <= limit:
            cur = cand
            continue
        if cur:
            chunks.append(cur)
            cur = ""
        while len(para) > limit:
            cut = para.rfind("\n", 0, limit)
            if cut < limit // 2:
                cut = limit
            chunks.append(para[:cut].rstrip())
            para = para[cut:].lstrip()
        cur = para
    if cur:
        chunks.append(cur)
    dropped = sum(len(c) for c in chunks[max_chunks:])
    return chunks[:max_chunks], dropped


class Research:
    def __init__(self, bridge: "Bridge", store: "JobStore"):
        self.b = bridge
        self.tasks = store
        store.on_finish[KIND] = self.on_finish
        self._lock = threading.Lock()
        # 发送放后台线程；测试里换成直接调用
        self._spawn = lambda fn: threading.Thread(target=fn, name="research-send", daemon=True).start()

    # ---- 发起 ----
    def start(self, topic: str, scope: str = "", chat: str = "", now: float | None = None) -> str:
        cfg = self.b.cfg
        topic = " ".join((topic or "").split())[:300]
        scope = " ".join((scope or "").split())[:500]
        if not topic:
            return "要调研什么？说一下主题（比如「全网调研 AI 助手能做的事，出个方案」）。"
        if not cfg.get("research_on"):
            return "联网调研现在是关着的（/设置 联网调研 开）。没建任务。"
        cap = int(cfg.get("research_daily_cap") or 0)
        used = self.tasks.count_today(KIND, now)
        if used >= cap:
            return f"今天的调研名额用完了（{used}/{cap}），没建任务。要加名额：/设置 每日调研上限 数字。"
        engine = cfg.get("research_engine")
        it = self.tasks.create(KIND, topic, {
            "topic": topic, "scope": scope, "engine": engine,
            "timeout_min": int(cfg.get("research_timeout_min") or 45),
        }, chat=chat, now=now)
        online, seen = self.tasks.worker_online(KIND, now)
        if online:
            where = "Mac 调研守护进程在线，马上开跑"
        elif seen:
            where = f"⚠️ Mac 调研守护进程 {max(1, int(((now or time.time()) - seen) // 60))} 分钟没连上，任务先排着，连上自动开跑"
        else:
            where = "⚠️ Mac 调研守护进程还没连过（要先在 Mac 上重装 scripts/fuxi-agent.sh install），任务先排着"
        return (f"已建调研任务 #{it['id']}「{topic[:40]}」（今天第 {used + 1}/{cap} 个）。\n"
                f"{ENGINE_ZH.get(engine, engine)} 会联网搜资料，整理成带来源的中文 Markdown 报告，一般 10～40 分钟；"
                f"跑完把摘要和全文私发给你，失败也会告诉你原因。\n{where}。\n/任务 看进度，/任务 停 {it['id']} 取消。")

    # ---- 收尾 ----
    def on_finish(self, job: dict) -> None:
        self.deliver(job["id"])

    def _in_window(self, now: float) -> bool:
        window = (self.b.cfg.get("owner_notify_hours") or "").strip()
        return not window or outreach.in_window(window, now)

    def messages(self, it: dict) -> list[str]:
        jid, title = it["id"], it["title"]
        if it["status"] == "failed":
            msg = f"【调研失败 #{jid}】{title}\n原因：{it.get('error') or '未知'}"
            if it.get("budget_error"):
                msg += ("\n这是额度/预算类错误，已停下没重试。用 gemini 引擎的话可能到了每月 $100 额度上限"
                        "（AI Studio → Dashboard → 支出/结算 查看）；用 claude 的话等额度恢复再发起。")
            return [msg]
        meta = it.get("meta") or {}
        mins = int(float(meta.get("duration_s") or 0) // 60)
        bits = [ENGINE_ZH.get(str(meta.get("engine") or ""), str(meta.get("engine") or "")) or "", f"{mins} 分钟" if mins else ""]
        report = self.tasks.report_text(it)
        chunks, dropped = split_report(report)
        head = (f"【调研完成 #{jid}】{title}\n{it.get('summary') or '（没给摘要）'}\n\n"
                + (f"完整报告分 {len(chunks)} 段发在下面" if chunks else "这次没拿到报告全文")
                + (f"（{' · '.join(b for b in bits if b)}）" if any(bits) else "") + "。")
        out = [head]
        n = len(chunks)
        for i, c in enumerate(chunks, 1):
            out.append(f"【报告 #{jid} · {i}/{n}】\n{c}")
        if dropped:
            out[-1] += f"\n\n…（报告太长，后面约 {dropped} 字没发；全文在桥接 {it.get('result_file')}，Mac 上也存了一份）"
        return out

    def deliver(self, jid, now: float | None = None) -> bool:
        """把结果私发主人；时段外先不发（tick 到点补发）。返回是否这次发出去了。"""
        now = now or time.time()
        with self._lock:
            it = self.tasks.get(jid)
            if not it or it["kind"] != KIND or it["status"] not in ("done", "failed") or it.get("delivered"):
                return False
            if not self._in_window(now):
                log.info("调研 #%s 结果等主人通知时段再发", it["id"])
                return False
            it = self.tasks.set_fields(it["id"], delivered=True, delivery_tries=int(it.get("delivery_tries") or 0) + 1)
            texts = self.messages(it)
        self._spawn(lambda: self._send(it["id"], texts))
        return True

    def _send(self, jid: int, texts: list[str]) -> None:
        to = self.b.owner_chat() if hasattr(self.b, "owner_chat") else "filehelper"
        ch = getattr(self.b, "_control_hashes", None)
        for t in texts:
            if ch is not None:
                ch.append(_h(t))
            job = self.b.send(SendJob(chat=to, text=t, source="control"))
            if not job.ok:
                log.warning("调研 #%s 结果没发出去：%s", jid, job.error)
                it = self.tasks.get(jid)
                if it and int(it.get("delivery_tries") or 0) < MAX_TRIES:
                    self.tasks.set_fields(jid, delivered=False)   # tick 下次整份重发
                return
        log.info("调研 #%s 结果已私发主人（%d 条）", jid, len(texts))

    def tick(self, now: float | None = None) -> None:
        """每分钟：心跳超时的判失败；时段外攒下的、发送失败的补发。"""
        now = now or time.time()
        self.tasks.reap_stale(now)
        for it in self.tasks.list(50, kind=KIND):
            if (it["status"] in ("done", "failed") and not it.get("delivered")
                    and now - float(it.get("finished_at") or 0) <= DELIVER_DAYS * 86400
                    and int(it.get("delivery_tries") or 0) < MAX_TRIES):
                self.deliver(it["id"], now)
