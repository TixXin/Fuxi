"""Mac 端 Orca 群反馈自动整理建单驱动：

由 com.fuxi.autopilot 周期调用（每轮 tick 检查一次 GET /feedback/intake）：
1. 服务端确认群反馈静默满 5 分钟（且无未完批次、未超每日上限）后返回 ready=true；
2. 本模块先检查本机 Orca 在线且专属 antigravity（agy）Chat 会话未处于 working；
3. 向服务端 POST /feedback/intake/claim 拿锁并获取完整增量聊天记录与候选 FB-N 条目；
4. 复用（或满 12 轮 / 跨天 / 已关时新开）一个固定命名「浮汐 · 群反馈建单」的 Orca antigravity Chat Tab，
   将安全护栏 + 增量批次 Prompt 发给它并等待回合结束；
5. 从最终回复解析结构化 JSON，回调 POST /feedback/intake/finish 推进游标并统一触发按人合并的回群 @ 通知；
   若中途出错或超时则回调 POST /feedback/intake/fail 释放锁并退避。

d 是守护进程模块本身（fuxi-autopilot.py），测试时打桩它的 run / api / log。
"""

from __future__ import annotations

import datetime
import json
import os
import re
import time

import claude_intake
import orca_route

ORCA_AGENT = os.environ.get("FUXI_INTAKE_AGENT", "antigravity")
ORCA_MODEL = os.environ.get("FUXI_INTAKE_MODEL", "gemini-4-neon")
ORCA_EFFORT = os.environ.get("FUXI_INTAKE_EFFORT", "high")
FUXI_WORKSPACE = os.environ.get("FUXI_INTAKE_WORKSPACE", os.path.expanduser("~/Desktop/projects/Fuxi"))
CHAT_TITLE = os.environ.get("FUXI_INTAKE_TITLE", "浮汐 · 群反馈建单")
MAX_TURNS = max(1, int(os.environ.get("FUXI_INTAKE_MAX_TURNS", "12")))
ORCA_APP = os.environ.get("FUXI_INTAKE_ORCA_APP", "/Applications/Orca.app")
ORCA_START_WAIT = 90
ORCA_START_POLL = 5
ORCA_START_RETRY = 600
AGY_CACHE_SEC = 600
AGY_WEEKLY_MIN_PCT = max(0, int(os.environ.get("FUXI_INTAKE_AGY_WEEKLY_MIN_PCT", "10")))
SKIP_LOG_EVERY = 1800
FALLBACK_AFTER = max(0, int(os.environ.get("FUXI_INTAKE_FALLBACK_AFTER_SEC", "1800")))
CLAUDE_DAILY = max(0, int(os.environ.get("FUXI_INTAKE_CLAUDE_DAILY", "6")))
_ORCA_START = {"at": 0.0}
_AGY = {"at": 0.0, "ok": True, "why": ""}
_SKIP = {"reason": "", "at": 0.0}
WAIT_SEC = max(60, min(600, int(os.environ.get("FUXI_INTAKE_WAIT_SEC", "540"))))
POLL_LAUNCH_SEC = 5
STATE_PATH = os.environ.get("FUXI_INTAKE_STATE", os.path.expanduser("~/.fuxi-agent/feedback-intake.json"))

_JSON_BLOCK_RE = re.compile(r"```json\s*(\{[\s\S]*?\})\s*```", re.I)


class IntakeBusy(RuntimeError):
    """专属 Orca agy 会话仍在忙，等待下一轮 tick。"""


def _today(now: float | None = None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(now or time.time()))


def load_local_state(path: str = STATE_PATH) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {}


def save_local_state(state: dict, path: str = STATE_PATH) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(path + ".tmp", path)


def orca_check(d) -> tuple[bool, bool, str]:
    """返回 (runtime 可用, app 在跑, 不可用的原因)。兼容旧版顶层 runtimeReachable 和新版 runtime.reachable。"""
    try:
        st = orca_route.orca_json(d, ["status"], timeout=15)
    except orca_route.OrcaUnavailable as e:
        return False, False, str(e)
    rt = st.get("runtime") if isinstance(st.get("runtime"), dict) else {}
    app = st.get("app") if isinstance(st.get("app"), dict) else {}
    reachable = bool(st.get("runtimeReachable") or rt.get("reachable"))
    running = bool(app.get("running")) if "running" in app else reachable
    if reachable:
        return True, True, ""
    return False, running, f"Orca {'在跑但 runtime ' + str(rt.get('state') or '未连上') if running else '没开'}"


def orca_ready(d) -> bool:
    return orca_check(d)[0]


def ensure_orca(d) -> tuple[bool, str]:
    """Orca 没开就在后台拉起来并等它就绪；拉起失败 10 分钟内不再重试。"""
    ok, running, why = orca_check(d)
    if ok:
        return True, ""
    now = time.time()
    if running or not os.path.isdir(ORCA_APP) or now - _ORCA_START["at"] < ORCA_START_RETRY:
        return False, why
    _ORCA_START["at"] = now
    d.log("本机 Orca 没开，自动在后台启动它")
    try:
        d.run(["open", "-g", "-a", ORCA_APP], timeout=30)
    except OSError as e:
        return False, f"启动 Orca 失败：{e}"
    deadline = time.time() + ORCA_START_WAIT
    while time.time() < deadline:
        time.sleep(ORCA_START_POLL)
        ok, _, why = orca_check(d)
        if ok:
            d.log("Orca 已启动就绪")
            return True, ""
    return False, f"启动 Orca 后 {ORCA_START_WAIT}s 仍未就绪（{why}）"


def gemini_weekly_pct(out: str) -> int | None:
    """从 agy usage 输出里取 Gemini 周额度剩余百分比；没有这一行返回 None。"""
    for line in (out or "").splitlines():
        low = line.lower()
        m = re.search(r"(\d+)%", line)
        if m and "gemini" in low and "weekly" in low:
            return int(m.group(1))
    return None


def agy_ok(d) -> tuple[bool, str]:
    """Gemini 周额度低于 AGY_WEEKLY_MIN_PCT 就不用 agy；读不到额度按够处理，结果缓存 10 分钟。"""
    now = time.time()
    if now - _AGY["at"] < AGY_CACHE_SEC:
        return _AGY["ok"], _AGY["why"]
    ok, why = True, ""
    if hasattr(d, "as_auto"):
        try:
            if hasattr(d, "ensure_keychain"):
                d.ensure_keychain()
            rc, out = d.as_auto(["agy", "usage"], timeout=60)
            pct = gemini_weekly_pct(out) if rc == 0 else None
        except Exception:
            pct = None
        if pct is not None and pct < AGY_WEEKLY_MIN_PCT:
            ok, why = False, f"agy Gemini 周额度只剩 {pct}%"
    _AGY.update(at=now, ok=ok, why=why)
    return ok, why


def log_skip(d, reason: str, key: str = "") -> None:
    """同一类跳过 30 分钟只记一次，换了一类马上记。"""
    now = time.time()
    key = key or reason
    if key != _SKIP["reason"] or now - _SKIP["at"] >= SKIP_LOG_EVERY:
        d.log(reason)
        _SKIP.update(reason=key, at=now)


def _session_state(d, session_id: str) -> tuple[bool, str]:
    """检查已有 Orca session 是否存活；返回 (alive, state)。"""
    if not session_id:
        return False, ""
    try:
        info = orca_route.orca_json(d, ["agent", "show", session_id], timeout=20)
    except orca_route.OrcaUnavailable:
        return False, ""
    if not info:
        return False, ""
    # show 可能返回 locations/agents 列表或单对象
    if isinstance(info.get("locations"), list) and not info["locations"]:
        return False, ""
    state = str(info.get("state") or info.get("status") or "").lower()
    if not state and isinstance(info.get("agent"), dict):
        state = str(info["agent"].get("state") or "").lower()
    if state in ("closed", "gone", "archived", "deleted"):
        return False, state
    return True, state


def _extract_session_id(obj) -> str:
    sid = orca_route._find_key(obj, ("orcaSessionId", "orca_session_id"))
    if sid:
        return sid if sid.startswith("orca_session_id:") else f"orca_session_id:{sid}"
    raw = orca_route._find_key(obj, ("sessionId",))
    if raw:
        return raw if raw.startswith("orca_session_id:") else f"orca_session_id:{raw}"
    return ""


def _extract_reply_text(read_res: dict) -> str:
    """从 `orca agent read <id> --json` 结果里提取最后一条助手回复文本。"""
    if not isinstance(read_res, dict):
        return ""
    for key in ("lastReply", "lastAssistantMessage", "reply", "text"):
        val = read_res.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    msgs = read_res.get("messages") or read_res.get("turns") or read_res.get("entries") or []
    if isinstance(msgs, list):
        for m in reversed(msgs):
            if not isinstance(m, dict):
                continue
            role = str(m.get("role") or m.get("author") or m.get("kind") or "").lower()
            if role in ("assistant", "model", "agent", "reply", ""):
                txt = m.get("text") or m.get("content") or m.get("body") or ""
                if isinstance(txt, list):
                    txt = "\n".join(str(p.get("text") or "") for p in txt if isinstance(p, dict))
                if isinstance(txt, str) and txt.strip():
                    return txt.strip()
    return ""


def parse_intake_result(reply: str) -> dict:
    """从 agy 回复末尾提取结构化 JSON 结果块；提取不到时降级为纯文本摘要。"""
    text = (reply or "").strip()
    matches = _JSON_BLOCK_RE.findall(text)
    if matches:
        for raw in reversed(matches):
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    return _clean_result(obj)
            except ValueError:
                continue
    # 兜底：找最后一个带 summary 或 notifications 的 JSON 对象
    i = text.rfind("{")
    while i >= 0:
        try:
            obj = json.loads(text[i:])
            if isinstance(obj, dict) and any(k in obj for k in ("summary", "created", "notifications", "processed_fb_ids")):
                return _clean_result(obj)
        except ValueError:
            pass
        i = text.rfind("{", 0, i)
    tail = "\n".join(line.strip() for line in text.splitlines() if line.strip())[-400:]
    return _clean_result({"summary": tail or "已完成本轮群反馈检查"})


def _clean_result(obj: dict) -> dict:
    notifs = []
    for x in obj.get("notifications") or []:
        if not isinstance(x, dict):
            continue
        try:
            fb_id = int(x.get("fb_id") or x.get("id") or 0)
            issue = int(x.get("issue") or 0)
        except (TypeError, ValueError):
            continue
        if fb_id > 0 and issue > 0:
            notifs.append({
                "fb_id": fb_id,
                "issue": issue,
                "title": str(x.get("title") or "").strip()[:100],
                "url": str(x.get("url") or "").strip()[:240],
            })
    return {
        "summary": str(obj.get("summary") or "").strip()[:600],
        "created": [str(x)[:120] for x in (obj.get("created") or [])[:20]],
        "updated": [str(x)[:120] for x in (obj.get("updated") or [])[:20]],
        "done": [str(x)[:120] for x in (obj.get("done") or [])[:20]],
        "processed_fb_ids": [int(x) for x in (obj.get("processed_fb_ids") or []) if str(x).isdigit()][:50],
        "notifications": notifs[:20],
    }


def format_batch_prompt(d, batch: dict) -> str:
    items = batch.get("items") or []
    messages = batch.get("messages") or []
    item_lines = []
    for it in items:
        code = it.get("code") or f"FB-{it.get('id')}"
        cat = it.get("category_zh") or it.get("category") or ""
        issue_s = f" | issue#{it['issue']}" if it.get("issue") else " | 未建单"
        med = f" | 附件: {it.get('media_summary')}" if it.get("media_summary") else ""
        item_lines.append(
            f"- {code} [{cat}] [{it.get('status')}] {it.get('title')}{issue_s} | 平台:{it.get('platform') or '未知'}{med}\n"
            f"  说明: {it.get('detail') or '无'}"
        )
        for q in (it.get("quotes") or [])[-5:]:
            item_lines.append(f"  原话: {q}")
    items_block = "\n".join(item_lines) or "（本轮无新归类 FB 条目，请重点检查下方新增群聊记录）"

    msg_lines = []
    for m in messages:
        prefix = "[前文]" if m.get("kind") == "context" else "[新增]"
        role = f"({m['role']})" if m.get("role") else ""
        med = f" <附件:{m['media']}>" if m.get("media") else ""
        txt = str(m.get("text") or "").replace("\n", " / ")
        msg_lines.append(f"{prefix} {m.get('time') or ''} {m.get('name') or ''}{role}: {txt}{med}")
    messages_block = "\n".join(msg_lines) or "（无新增群聊消息）"

    tz = datetime.timezone(datetime.timedelta(hours=8))
    t0 = datetime.datetime.fromtimestamp(float(batch.get("cursor_ts") or 0), tz).strftime("%m-%d %H:%M") if batch.get("cursor_ts") else "?"
    t1 = datetime.datetime.fromtimestamp(float(batch.get("until_ts") or 0), tz).strftime("%m-%d %H:%M") if batch.get("until_ts") else "?"
    return d.render(
        "intake.md",
        repo=batch.get("repo") or d.REPO,
        batch_id=batch.get("batch_id") or "",
        window=f"{t0} ~ {t1}",
        item_count=len(items),
        msg_count=len(messages),
        items_block=items_block,
        messages_block=messages_block,
    )


def _wait_launch_turn(d, session_id: str, timeout: float = WAIT_SEC) -> dict:
    """launch 带 --prompt 启动首轮后，轮询 `orca agent read` 等待本轮完成。"""
    deadline = time.time() + timeout
    saw_reply = False
    while time.time() < deadline:
        time.sleep(POLL_LAUNCH_SEC)
        try:
            res = orca_route.orca_json(d, ["agent", "read", session_id], timeout=30)
        except orca_route.OrcaUnavailable:
            continue
        state = str(res.get("state") or "").lower()
        reply = _extract_reply_text(res)
        if reply:
            saw_reply = True
        if state and state != "working" and (saw_reply or state in ("idle", "done", "completed", "ready")):
            return res
    raise TimeoutError(f"等待 Orca 会话 {session_id} 首轮完成超时（{int(timeout)}s）")


def _try_rename_chat(d, session_id: str, title: str) -> None:
    try:
        orca_route.orca_json(d, ["chat", "rename", session_id, title], timeout=15)
    except Exception:
        pass


def _should_rotate(st: dict, today: str) -> bool:
    if not st.get("session_id"):
        return True
    if st.get("day") != today:
        return True
    if int(st.get("turns") or 0) >= MAX_TURNS:
        return True
    return False


def pick_route(d, lst: dict, now: float, force: bool, state_path: str) -> tuple[str, str]:
    """选这一批走哪条路：("orca"|"claude", 换路原因)；该等就返回 ("", "")。"""
    a_ok, a_why = agy_ok(d)
    o_ok, o_why = ensure_orca(d) if a_ok else (False, "")
    if a_ok and o_ok:
        return "orca", ""
    why = a_why or o_why
    if not lst.get("pending_since"):
        lst["pending_since"] = now
        save_local_state(lst, state_path)
    waited = now - float(lst["pending_since"])
    if not claude_intake.available():
        log_skip(d, f"群反馈待处理，但{why}，本机也没有 claude 命令，继续等", "no-claude")
        return "", ""
    if waited < FALLBACK_AFTER and not force:
        log_skip(d, f"群反馈待处理，但{why}；等满 {FALLBACK_AFTER // 60} 分钟（已等 {int(waited // 60)} 分钟）改用 Claude", "wait-claude")
        return "", ""
    used = int((lst.get("claude_runs") or {}).get(_today(now)) or 0)
    if used >= CLAUDE_DAILY:
        log_skip(d, f"群反馈待处理，但{why}；今天 Claude 兜底已用 {used}/{CLAUDE_DAILY} 次，继续等", "claude-cap")
        return "", ""
    return "claude", why


def tick(d, force: bool = False, state_path: str = STATE_PATH, route: str = "") -> bool:
    """有静默满 5 分钟的群反馈批次时处理它：优先本机 Orca 专属 agy 会话，Orca 拉不起来或 agy 没额度且等满 30 分钟时改用 claude -p。返回是否执行了本轮。"""
    if getattr(d, "DRY", False):
        return False
    lst = load_local_state(state_path)
    if not force:
        poll = d.api("GET", "/feedback/intake") or {}
        if not poll.get("ready"):
            if lst.pop("pending_since", None) is not None:
                save_local_state(lst, state_path)
            return False

    now = time.time()
    today = _today(now)
    why = ""
    if route not in ("orca", "claude"):
        route, why = pick_route(d, lst, now, force, state_path)
        if not route:
            return False

    reuse_sid = ""
    if route == "orca" and not _should_rotate(lst, today):
        alive, state = _session_state(d, str(lst.get("session_id") or ""))
        if alive and state == "working":
            log_skip(d, f"Orca 群反馈专属会话 {lst['session_id']} 仍在处理中，跳过本轮", "orca-busy")
            return False
        if alive:
            reuse_sid = str(lst["session_id"])

    claimed = d.api("POST", "/feedback/intake/claim", {"session_id": reuse_sid, "force": force}) or {}
    if not claimed.get("claimed"):
        return False

    batch_id = str(claimed.get("batch_id") or "")
    prompt = format_batch_prompt(d, claimed)
    via = "Orca" if route == "orca" else f"Claude（{claude_intake.MODEL}）"
    d.log(f"开始群反馈自动建单 {batch_id}，走 {via}（{len(claimed.get('items') or [])} 条候选，{len(claimed.get('messages') or [])} 条消息）{'；换路原因：' + why if why else ''}")
    _SKIP.update(reason="", at=0.0)

    try:
        if route == "orca":
            reply, sid, turns = _run_orca(d, lst, reuse_sid, prompt, today)
            lst.update(session_id=sid, day=today, turns=turns)
        else:
            claude_intake.notify(d, f"Orca/agy 用不了（{why or '手动指定'}），这批群反馈改用 Claude 处理")
            reply, sid = claude_intake.run(d, prompt, FUXI_WORKSPACE)
            runs = {k: v for k, v in (lst.get("claude_runs") or {}).items() if k == today}
            runs[today] = int(runs.get(today) or 0) + 1
            lst["claude_runs"] = runs
            turns = runs[today]
        parsed = parse_intake_result(reply)
        lst.update(last_batch_id=batch_id, last_route=route, updated_at=time.time())
        lst.pop("pending_since", None)
        save_local_state(lst, state_path)

        d.api("POST", "/feedback/intake/finish", {
            "batch_id": batch_id,
            "until_ts": claimed.get("until_ts"),
            **parsed,
        })
        d.log(f"群反馈自动建单 {batch_id} 完成（{via}）：{parsed.get('summary') or 'OK'}（session={sid}, turn={turns}）")
        if route == "claude":
            claude_intake.notify(d, f"Claude 处理完一批群反馈：{parsed.get('summary') or 'OK'}")
        return True
    except Exception as e:
        d.log(f"群反馈自动建单 {batch_id} 失败（{via}）：{e}")
        if reuse_sid:
            lst.pop("session_id", None)
        save_local_state(lst, state_path)
        try:
            d.api("POST", "/feedback/intake/fail", {"batch_id": batch_id, "error": str(e)[:300]})
        except Exception:
            pass
        return False


def _run_orca(d, lst: dict, reuse_sid: str, prompt: str, today: str) -> tuple[str, str, int]:
    if reuse_sid:
        send_res = orca_route.orca_json(d, ["agent", "send", reuse_sid, prompt], timeout=60)
        req_id = orca_route._find_key(send_res, ("requestId", "request_id"))
        if not req_id:
            raise RuntimeError(f"orca agent send 未返回 requestId：{send_res}")
        wait_res = orca_route.orca_json(d, ["agent", "wait", req_id, "--timeout", str(WAIT_SEC)], timeout=WAIT_SEC + 30)
        w_status = str(wait_res.get("status") or wait_res.get("outcome") or "").lower()
        if w_status in ("timed_out", "refused", "fenced", "error", "failed"):
            raise RuntimeError(f"Orca 会话等待未成功（{w_status}）")
        read_res = orca_route.orca_json(d, ["agent", "read", reuse_sid], timeout=30)
        return _extract_reply_text(read_res), reuse_sid, int(lst.get("turns") or 0) + 1
    launch_args = [
        "agent", "launch",
        "--agent", ORCA_AGENT,
        "--surface", "chat",
        "--worktree", f"path:{FUXI_WORKSPACE}",
        "--model", ORCA_MODEL,
        "--effort", ORCA_EFFORT,
        "--prompt", prompt,
    ]
    launch_res = orca_route.orca_json(d, launch_args, timeout=180)
    sid = _extract_session_id(launch_res)
    if not sid:
        raise RuntimeError(f"orca agent launch 未返回 session id：{launch_res}")
    _try_rename_chat(d, sid, f"{CHAT_TITLE} · {today[5:]}")
    read_res = _wait_launch_turn(d, sid, timeout=WAIT_SEC)
    return _extract_reply_text(read_res), sid, 1
