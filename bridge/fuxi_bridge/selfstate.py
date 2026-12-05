"""浮汐实时自身状态：每轮主人私聊 / 主人 @ 时注入 fuxi_context 的一段简短真实状态（≤600 字）。

以前只有问句命中 SELF_WORK_Q 才附工作记录，其余时候她不知道自己能做什么、在做什么：
主人问「能查 mac 上 agent 的进度吗」「能读 fuxi 后台吗」，她答「查不到 / 没接口」；
那天自动驾驶合了 3 个 PR、发了 beta，她说「今天没干啥正经事」。

每个来源单独 try：任何一个挂了只少一行，不影响整段。
群里非主人只给公开子集：不带远程会话、暂停、设置和 / 指令，也不带任何路径和令牌。
"""

from __future__ import annotations

import logging
import re
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .app import Bridge

log = logging.getLogger("fuxi")

LIMIT = 600
OWNER_HEAD = ("【浮汐实时自身状态（系统刚读出来的真实数据，不是猜的）】问你能做什么、在做什么、今天干了啥、"
              "能不能查某样东西时，以这段为准；这里列出来的你都看得到、做得到，不许说「查不到 / 没接口 / 读不了」：")
PUBLIC_HEAD = "【浮汐实时自身状态（系统刚读出来的真实数据）】问你在做什么、今天干了啥时以这段为准："

# 主人工具前缀 → 能力类别（顺序即展示顺序）
_TOOL_CATS = (
    ("查/整理群反馈、补截图", ("feedback_",)),
    ("开 issue、派修", ("issue_",)),
    ("合并 PR", ("pr_merge",)),
    ("查/补发发版公告", ("announce_",)),
    ("看自动驾驶进度、立即发 beta", ("autopilot_",)),
    ("派任务给 Mac/Win 上的 Claude（查源码、改代码、调研、看 agent 进度）", ("remote_",)),
    ("看运行状态、改设置、暂停回复", ("system_status", "setting_", "pause_bot")),
    ("定时消息", ("schedule_",)),
    ("改人设准则", ("persona_",)),
    ("知识库问答、同步浮屿仓库", ("kb_", "fuyu_", "community_")),
)
PUBLIC_CAPS = ("在群里答疑、自动收集整理反馈；后台自动驾驶会分诊群反馈和 GitHub Issue、自动建 Issue、"
               "写代码出 PR、随测试版发布后回群通知")


def _safe(fn, *a) -> str:
    try:
        return str(fn(*a) or "").strip()
    except Exception as e:
        log.debug("自身状态 %s 读取失败：%s", getattr(fn, "__name__", fn), e)
        return ""


def _day(ts, now: float) -> bool:
    try:
        ts = float(ts or 0)
    except (TypeError, ValueError):
        return False
    return ts > 0 and time.strftime("%Y-%m-%d", time.localtime(ts)) == time.strftime("%Y-%m-%d", time.localtime(now))


def capabilities() -> str:
    from . import control, owner_agent
    tools = owner_agent.TOOLS
    cats = [label for label, prefixes in _TOOL_CATS if any(t.startswith(p) for t in tools for p in prefixes)]
    n_cmd = len(re.findall(r"^/\S+", control.HELP, re.M))
    return "能直接做：" + "、".join(cats) + (f"；另有 {n_cmd} 条 / 遥控指令（/帮助 看全部）" if n_cmd else "")


def autopilot_line(b: "Bridge", now: float) -> str:
    from .autopilot import MODES, item_code
    ap = getattr(b, "autopilot", None)
    if ap is None:
        return ""
    mode = ap.mode()
    head = f"自动驾驶：{MODES.get(mode, mode)}" + ("（已暂停）" if mode == "off" else "")
    try:
        items = ap._all_items()
    except Exception:
        items = list(getattr(getattr(b, "feedback", None), "items", None) or [])
    merged_prs, released, running = set(), set(), []
    for it in items:
        a = ap.ap(it)
        if _day(a.get("merged_at"), now) and a.get("pr"):
            merged_prs.add(a["pr"])
        if _day(a.get("released_at"), now):
            released.add(a.get("pr") or item_code(it))
        if a.get("stage") == "running":
            running.append(item_code(it))
    started = _safe(ap.started_today, now) or "0"
    line = f"{head}；今天开工 {started}、合并 PR {len(merged_prs)} 个、随版发布 {len(released)} 条"
    last = (getattr(ap, "meta", None) or {}).get("beta_last") or {}
    if isinstance(last, dict) and last.get("event") == "released" and _day(last.get("at"), now) and last.get("tag"):
        line += f"，今天发了 {last['tag']}"
    if running:
        line += "；在修 " + "、".join(running[:3])
    return line


def remote_line(b: "Bridge") -> str:
    remote = getattr(b, "remote", None)
    return f"远程电脑：{remote.brief()}" if remote is not None else ""


def fuyu_line(b: "Bridge") -> str:
    fuyu = getattr(b, "fuyu", None)
    if fuyu is None:
        return ""
    stable, beta = fuyu.latest(), fuyu.latest(prerelease=True)
    parts = []
    if stable:
        parts.append(f"正式版 {stable['tag_name']}")
    if beta and beta is not stable and beta.get("tag_name") != (stable or {}).get("tag_name"):
        parts.append(f"测试版 {beta['tag_name']}")
    return ("浮屿最新：" + "、".join(parts)) if parts else ""


def bot_line(b: "Bridge", now: float) -> str:
    bits = []
    if getattr(b, "halted", ""):
        bits.append("已熔断")
    elif getattr(b, "paused", False):
        bits.append("自动回复已暂停")
    fb = getattr(b, "feedback", None)
    items = [i for i in (getattr(fb, "items", None) or []) if isinstance(i, dict) and i.get("status") != "ignored"]
    if items:
        bits.append(f"今天跟进群反馈 {sum(1 for i in items if _day(i.get('last_seen'), now))} 条")
    return "浮汐：" + "，".join(bits) if bits else ""


def build(b: "Bridge", owner: bool = True, now: float | None = None, limit: int = LIMIT) -> str:
    """拼一段 ≤limit 字的真实状态；owner=False 只给公开子集。"""
    now = now or time.time()
    lines = [_safe(capabilities) if owner else PUBLIC_CAPS,
             _safe(autopilot_line, b, now),
             _safe(remote_line, b) if owner else "",
             _safe(fuyu_line, b),
             _safe(bot_line, b, now) if owner else ""]
    body = "\n".join(f"- {x}" for x in lines if x)
    text = (OWNER_HEAD if owner else PUBLIC_HEAD) + "\n" + body
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def is_owner(b: "Bridge", payload: dict) -> bool:
    masters = set(getattr(b, "masters", None) or [])
    sender = payload.get("sender_id") or payload.get("user_id") or ""
    if not masters:
        return False
    if payload.get("chat_type") == "group":
        return sender in masters
    return sender in masters or (payload.get("chat_id") or "") in masters


def owner_turn(b: "Bridge", payload: dict) -> bool:
    """主人私聊，或主人在群里 @ / 引用浮汐。"""
    if not is_owner(b, payload):
        return False
    if payload.get("chat_type") == "group":
        return bool(payload.get("at_me") or payload.get("reply_to_bot"))
    return True
