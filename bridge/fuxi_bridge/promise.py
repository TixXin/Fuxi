"""空头承诺拦截：主人私聊 / 主人 @ 的回复里答应「跑完私发你」，但这一轮其实什么都没开跑时，改掉再发。

2026-12-05 真实对话：主人「你全网调研 … 整理个分析报告和方案出来 私发给我」→
浮汐「行，那就开跑…跑完私发给你」。没有调研工具，也没有任何任务被派出去，之后什么都没发。

做法：删掉含承诺的句子，换成「要我派给 Mac 去调研/处理吗？回「好」就开始」，并真的存一个待确认的派单
（owner_agent.offer_dispatch），主人回「好」就派给电脑上的 Claude。

job_created_this_turn() 是留给后台任务（jobs.py / research 工具）的钩子：
这一轮真的建了任务或派了远程会话，就不拦。
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .app import Bridge

PROMISE_RE = re.compile(
    r"开跑|这就去(?:查|办|弄|跑|做|调研|整理)|我(?:先|这就|马上)?去(?:查|跑|弄|调研|整理|研究)(?:一下|一圈|下)?(?:[，,。…~～]|$)|"
    r"(?:跑|查|弄|搞|整理|写|做|调研|研究|看|理)(?:完了?|好(?!了)).{0,6}?(?:私发|发|告诉|同步|汇报|通知|丢)(?:给)?你|"
    r"(?:稍后|晚点|晚些|回头|一会儿?|待会儿?|等会儿?|过会儿?|明天|今晚|之后).{0,8}(?:私发|发|告诉|给|同步|汇报|通知)(?:给)?你|"
    r"有(?:结果|进展|消息)了?.{0,4}(?:再|就)?.{0,4}(?:告诉|发|通知|同步)(?:给)?你"
)
OFFER = "要我派给 Mac 去调研/处理吗？回「好」就开始"
# 回复里已经在问要不要派给电脑：也存一个待确认派单，主人回「好」才接得住
OFFER_RE = re.compile(r"(?:要不要|要我|需要我|我可以|可以|我来).{0,6}(?:派给|交给|让|丢给)\s*(?:mac|win|电脑)", re.I)
_SENT_RE = re.compile(r"[^。！？!?\n～~…]*(?:[。！？!?\n～~…]+|$)")


def has_promise(text: str) -> bool:
    return bool(PROMISE_RE.search(text or ""))


def strip_promise(text: str) -> str:
    """删掉含承诺的句子，剩下的原样拼回。"""
    keep = [s for s in _SENT_RE.findall(text or "") if s.strip() and not PROMISE_RE.search(s)]
    return "".join(keep).strip()


def rewrite(bubbles: list[str]) -> list[str]:
    """逐个气泡删掉承诺句，末尾补一句派单提议。"""
    out = [t for t in (strip_promise(b) for b in bubbles) if t.strip(" ，,。…~～")]
    return out + [OFFER]


def job_created_this_turn(b: "Bridge", chat: str, since: float, payload: dict | None = None) -> bool:
    """这一轮（since 之后）是否真的建了后台任务或派了远程会话。

    认三处：payload 上的 fuxi_job / _job_id 标记（谁建了任务谁打标）、b.jobs.created_since(chat, since)
    、b.tasks.created_this_turn(chat)（调研等后台任务）、远程 agent 在 since 之后开的活跃会话。"""
    if payload and (payload.get("fuxi_job") or payload.get("_job_id")):
        return True
    jobs = getattr(b, "jobs", None)
    fn = getattr(jobs, "created_since", None) if jobs is not None else None
    if callable(fn):
        try:
            if fn(chat, since):
                return True
        except Exception:
            pass
    tasks = getattr(b, "tasks", None)
    made = getattr(tasks, "created_this_turn", None) if tasks is not None else None
    if callable(made):
        try:
            if any(float(t.get("created_at") or 0) >= since for t in made(chat)):
                return True
        except Exception:
            pass
    remote = getattr(b, "remote", None)
    act = getattr(remote, "active", None) if remote is not None else None
    if isinstance(act, dict) and act.get("status") == "active" and float(act.get("created_at") or 0) >= since:
        return True
    return False
