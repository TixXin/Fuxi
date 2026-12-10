"""群反馈建单的 Claude 兜底路线：Orca 拉不起来或 agy 额度不够、批次又等了一阵时，用无界面 claude -p 跑同一份提示词。

只放行只读工具和 fuxi-fb / gh issue / ffmpeg，禁止改文件和联网抓页。
"""

from __future__ import annotations

import json
import os

CLAUDE = os.environ.get("FUXI_INTAKE_CLAUDE_BIN", os.path.expanduser("~/.local/bin/claude"))
MODEL = os.environ.get("FUXI_INTAKE_CLAUDE_MODEL", "sonnet")
TIMEOUT = max(300, int(os.environ.get("FUXI_INTAKE_CLAUDE_TIMEOUT", "1500")))
MAX_BUDGET = os.environ.get("FUXI_INTAKE_CLAUDE_BUDGET_USD", "3")
FUYU_REPO = os.path.expanduser("~/Desktop/projects/Fuyu")
MEDIA_DIRS = ["/tmp/fuxi-fb", "/private/tmp/fuxi-fb"]

ALLOWED = [
    "Read", "Grep", "Glob",
    "Bash(fuxi-fb:*)",
    "Bash(gh issue:*)", "Bash(gh pr list:*)", "Bash(gh pr view:*)",
    "Bash(ffmpeg:*)", "Bash(mkdir -p /tmp/fuxi-fb:*)", "Bash(ls:*)",
]
DENIED = ["Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch", "Bash(git push:*)", "Bash(git commit:*)"]

ORCA_LINE = "运行在 Mac 本地 Orca 专属 Antigravity Chat 会话中"
CLAUDE_LINE = "运行在 Mac 本地无界面 Claude Code（claude -p）中，只放行了只读工具和 fuxi-fb / gh issue / ffmpeg，改文件会被拒"


def available() -> bool:
    return os.access(CLAUDE, os.X_OK)


def adapt_prompt(prompt: str) -> str:
    return prompt.replace(ORCA_LINE, CLAUDE_LINE)


def notify(d, msg: str) -> None:
    safe = msg.replace("\\", "\\\\").replace('"', '\\"')[:200]
    try:
        d.run(["osascript", "-e", f'display notification "{safe}" with title "浮汐群反馈"'], timeout=15)
    except Exception:
        pass


def build_argv(workspace: str) -> list[str]:
    argv = [CLAUDE, "-p", "--model", MODEL, "--output-format", "json", "--max-budget-usd", MAX_BUDGET]
    for p in [FUYU_REPO, *MEDIA_DIRS]:
        argv += ["--add-dir", p]
    argv += ["--allowedTools", *ALLOWED, "--disallowedTools", *DENIED]
    return argv


def run(d, prompt: str, workspace: str) -> tuple[str, str]:
    """跑一轮，返回 (最终回复文本, Claude 会话 id)；失败抛 RuntimeError。"""
    os.makedirs("/tmp/fuxi-fb", exist_ok=True)
    rc, out = d.run(build_argv(workspace), cwd=workspace, timeout=TIMEOUT, stdin=adapt_prompt(prompt))
    text = out or ""
    start = text.find("{")
    try:
        res = json.loads(text[start:]) if start >= 0 else {}
    except ValueError:
        res = {}
    if not isinstance(res, dict) or not res:
        raise RuntimeError(f"claude -p 没有返回 JSON（rc={rc}）：{text.strip()[-200:]}")
    if rc != 0 or res.get("is_error"):
        raise RuntimeError(f"claude -p 失败（rc={rc}，{res.get('subtype') or ''}）：{str(res.get('result') or '')[:200]}")
    return str(res.get("result") or ""), str(res.get("session_id") or "")
