#!/usr/bin/env python3
"""浮汐 MCP server：让本机的 Claude Code / 其他 MCP 客户端直接查浮汐收集的群反馈、自动驾驶队列、后台任务和桥接健康。

只用标准库，stdio 上按行收发 JSON-RPC 2.0（MCP 的 stdio 传输）。复用 fuxi-fb 的连接方式：读 ~/.fuxi-agent/.env
里的 FUXI_API_TOKEN，走 com.fuxi.agent 维护的 127.0.0.1:18790 SSH 隧道（FUXI_REMOTE_URL / FUXI_LOCAL_PORT 可改）。

工具（只读为主；认领 / 结单和 fuxi-fb claim / done 一样，只改反馈库里的状态）：
  feedback_list、feedback_show、feedback_claim、feedback_done、autopilot_queue、tasks_list、bridge_health
不提供发微信消息、改设置、合并 PR 这类对外或不可逆的操作：那些只在微信里由主人确认后做。

注册（Claude Code）：claude mcp add fuxi -- python3 <仓库>/scripts/mcp/fuxi_mcp.py
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PROTOCOL = "2025-06-18"
VERSION = "1.0.0"


def load_env() -> dict[str, str]:
    env = dict(os.environ)
    path = os.path.expanduser(env.get("FUXI_AGENT_ENV") or "~/.fuxi-agent/.env")
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return env


class Api:
    def __init__(self, env: dict[str, str] | None = None, http=None):
        env = env if env is not None else load_env()
        port = env.get("FUXI_LOCAL_PORT", "18790")
        self.url = (env.get("FUXI_REMOTE_URL") or f"http://127.0.0.1:{port}").rstrip("/")
        self.token = env.get("FUXI_API_TOKEN", "")
        self.http = http or self._http

    def _http(self, method: str, path: str, body: dict | None) -> dict:
        data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
        headers = {"Authorization": f"Bearer {self.token}"}
        if data is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(self.url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=45) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"浮汐 API 返回 HTTP {e.code}：{e.read().decode('utf-8', 'replace')[:300]}") from None
        except OSError as e:
            raise RuntimeError(f"连不上浮汐桥接（{self.url}）：{e}；看下 scripts/fuxi-agent.sh status 隧道在不在") from None

    def call(self, method: str, path: str, body: dict | None = None) -> dict:
        if not self.token:
            raise RuntimeError("没找到 FUXI_API_TOKEN（~/.fuxi-agent/.env）")
        return self.http(method, path, body)


def _id(raw) -> int:
    s = str(raw or "").strip().upper().removeprefix("FB-").removeprefix("FB")
    if not s.isdigit():
        raise ValueError(f"反馈编号不对：{raw!r}（如 51 或 FB-51）")
    return int(s)


def _day(ts) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(float(ts))) if ts else ""


TOOLS = [
    {"name": "feedback_list", "description": "列出浮汐整理的浮屿微信群反馈（编号、类别、状态、修复进度、提到次数、标题）。",
     "inputSchema": {"type": "object", "properties": {
         "days": {"type": "integer", "description": "最近几天，默认 7", "minimum": 1, "maximum": 90},
         "status": {"type": "string", "description": "按状态筛，逗号分隔：new,known,in_progress,fixed,answered,reopened"}}}},
    {"name": "feedback_show", "description": "看一条群反馈的详情：原话、反馈人环境、附件名、关联 issue / PR、自动驾驶分诊结论。",
     "inputSchema": {"type": "object", "properties": {"id": {"type": ["integer", "string"], "description": "如 51 或 FB-51"}},
                     "required": ["id"]}},
    {"name": "feedback_claim", "description": "认领一条群反馈开始修（状态改成处理中，浮汐不会再派自动驾驶去修它；若自动驾驶或其他代理正在修会报 409 冲突，确认接管需传 force=true）。",
     "inputSchema": {"type": "object", "properties": {
         "id": {"type": ["integer", "string"]}, "by": {"type": "string", "description": "谁在修，默认 claude-code"},
         "branch": {"type": "string"}, "note": {"type": "string"},
         "force": {"type": "boolean", "description": "强制接管已被自动驾驶或其他代理认领的条目"}}, "required": ["id"]}},
    {"name": "feedback_release", "description": "释放一条群反馈的认领（不修了时交回队列，解除自动驾驶让路）。",
     "inputSchema": {"type": "object", "properties": {
         "id": {"type": ["integer", "string"]}, "by": {"type": "string", "description": "当前认领者，默认 claude-code"},
         "force": {"type": "boolean", "description": "强制释放他人认领"}}, "required": ["id"]}},
    {"name": "feedback_done", "description": "修完结单：记下 PR / issue，发版时浮汐会回群 @ 反馈人。",
     "inputSchema": {"type": "object", "properties": {
         "id": {"type": ["integer", "string"]}, "pr": {"type": "integer"}, "issue": {"type": "integer"},
         "note": {"type": "string"}}, "required": ["id"]}},
    {"name": "autopilot_queue", "description": "自动驾驶现在的模式、今天开工数和上限、待分诊 / 待修条目、健康度。",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "tasks_list", "description": "浮汐的后台任务（派给 Mac 的会话、调研等）最近的状态。",
     "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 50}}}},
    {"name": "bridge_health", "description": "浮汐桥接健康：微信是否在线、是否熔断 / 暂停、版本、回复耗时。",
     "inputSchema": {"type": "object", "properties": {}}},
]


def run_tool(api: Api, name: str, args: dict) -> str:
    if name == "feedback_list":
        qs = {"days": int(args.get("days") or 7)}
        if args.get("status"):
            qs["status"] = str(args["status"])
        d = api.call("GET", "/feedback?" + urllib.parse.urlencode(qs))
        rows = d.get("items") or []
        lines = [d.get("brief") or ""] + [
            f"FB-{r['id']} [{r.get('category_zh') or r.get('category')}] {r.get('status')}"
            f"{'/' + r['stage_zh'] if r.get('stage_zh') else ''} ×{r.get('count', 1)} {r.get('title', '')}"
            for r in rows]
        return "\n".join(x for x in lines if x) or "没有反馈"
    if name == "feedback_show":
        it = api.call("GET", f"/feedback/{_id(args.get('id'))}").get("item") or {}
        keep = ("id", "category", "title", "detail", "platform", "env", "status", "stage_zh", "count", "issue", "agent_pr",
                "fixed_in", "released_in", "claimed_by", "claimed_branch", "quotes", "images", "videos", "confirm")
        out = {k: it[k] for k in keep if it.get(k) not in (None, "", [], {})}
        ap = it.get("autopilot") or {}
        if ap:
            out["autopilot"] = {k: ap.get(k) for k in ("stage", "gate", "gate_why", "pr", "pr_url", "stuck", "model")
                                if ap.get(k) not in (None, "", [])}
        out["first_seen"], out["last_seen"] = _day(it.get("first_seen")), _day(it.get("last_seen"))
        return json.dumps(out, ensure_ascii=False, indent=1)
    if name == "feedback_claim":
        iid = _id(args.get("id"))
        body = {"by": args.get("by") or "claude-code",
                "branch": args.get("branch") or "", "note": args.get("note") or ""}
        if args.get("force"):
            body["force"] = True
        d = api.call("POST", f"/feedback/{iid}/claim", body)
        return f"已认领 FB-{iid}：{(d.get('item') or {}).get('title', '')}"
    if name == "feedback_release":
        iid = _id(args.get("id"))
        body = {"by": args.get("by") or "claude-code"}
        if args.get("force"):
            body["force"] = True
        d = api.call("POST", f"/feedback/{iid}/release", body)
        return f"已释放 FB-{iid}：{(d.get('item') or {}).get('status', '')}"
    if name == "feedback_done":
        iid = _id(args.get("id"))
        body = {k: args[k] for k in ("pr", "issue", "note") if args.get(k)}
        d = api.call("POST", f"/feedback/{iid}/done", body)
        return f"已结单 FB-{iid}：{(d.get('item') or {}).get('title', '')}"
    if name == "autopilot_queue":
        q = api.call("GET", "/autopilot")
        h = q.get("health") or {}
        lines = [f"模式 {q.get('mode')}，今天开工 {q.get('started_today')}/{q.get('daily_cap')}"
                 f"（额度充足时上限 {q.get('daily_cap_ample', q.get('daily_cap'))}）",
                 "待分诊：" + ("、".join(f"{r.get('source', 'feedback')}#{r.get('id')} {r.get('title', '')[:30]}"
                                     for r in q.get("triage") or []) or "无"),
                 "待修：" + ("、".join(f"{r.get('source', 'feedback')}#{r.get('id')} {r.get('title', '')[:30]}"
                                   for r in q.get("work") or []) or "无")]
        if h:
            lines.append(f"健康度：首轮 CI 绿灯 {round(100 * float(h.get('ci_first_pass_rate_7d') or 0))}%，"
                         f"24h 出 PR {h.get('prs_24h', 0)}、合并 {h.get('merged_24h', 0)}")
        return "\n".join(lines)
    if name == "tasks_list":
        d = api.call("GET", f"/tasks?limit={int(args.get('limit') or 10)}")
        return "\n".join(f"#{t.get('id')} [{t.get('status')}] {t.get('title') or t.get('kind') or ''}"
                         for t in d.get("items") or []) or "没有后台任务"
    if name == "bridge_health":
        d = api.call("GET", "/healthz")
        keep = ("healthy", "problems", "wechat", "halted", "paused", "version", "latency")
        return json.dumps({k: d.get(k) for k in keep if k in d}, ensure_ascii=False)
    raise ValueError(f"没有工具 {name}")


def handle(api: Api, msg: dict) -> dict | None:
    """处理一条 JSON-RPC 消息；通知（没有 id）返回 None。"""
    mid, method = msg.get("id"), msg.get("method")
    if mid is None:
        return None
    try:
        if method == "initialize":
            ver = (msg.get("params") or {}).get("protocolVersion") or PROTOCOL
            res = {"protocolVersion": ver, "capabilities": {"tools": {}},
                   "serverInfo": {"name": "fuxi", "version": VERSION},
                   "instructions": "浮汐（Fuxi）微信群反馈与自动驾驶：查反馈、认领 / 结单、看自动驾驶队列和桥接健康。"}
        elif method == "ping":
            res = {}
        elif method == "tools/list":
            res = {"tools": TOOLS}
        elif method == "tools/call":
            p = msg.get("params") or {}
            try:
                text, err = run_tool(api, str(p.get("name") or ""), p.get("arguments") or {}), False
            except (RuntimeError, ValueError) as e:
                text, err = str(e), True
            res = {"content": [{"type": "text", "text": text}], "isError": err}
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"不支持 {method}"}}
    except Exception as e:   # 兜底：别让一条坏消息弄死整个 server
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)[:300]}}
    return {"jsonrpc": "2.0", "id": mid, "result": res}


def main() -> None:
    api = Api()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            out = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "不是 JSON"}}
        else:
            out = handle(api, msg) if isinstance(msg, dict) else None
        if out is not None:
            sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
