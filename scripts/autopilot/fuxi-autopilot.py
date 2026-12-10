#!/usr/bin/env python3
"""浮汐反馈自动驾驶（Mac 守护进程）。设计见 docs/feedback-autopilot.md。

  1. 轮询 bridge GET /autopilot（经 com.fuxi.agent 维持的 SSH 隧道），领要分诊 / 要修的反馈；
  2. 分诊：在隔离用户 fuxiauto 下用 `agy --sandbox` 只读分析 → 规则闸门 → 回写 bridge，bridge 私聊主人；
  3. 修复（模式 pr 且闸门放行，或主人 /做 N）：fuxiauto 的独立克隆里 agy 改代码并本地提交，fuxiauto 跑测试；
     本用户只从 git bundle 取提交（不在 agent 的仓库里跑 git），查禁区和改动量，Claude 无工具交叉审查，
     通过才推分支、开 draft PR；不合并、不发版。

用法：
  fuxi-autopilot.py run          前台循环（launchd 调用）
  fuxi-autopilot.py once         只跑一轮
  fuxi-autopilot.py triage N     立刻分诊 FB-N（不看模式，结果照常私聊主人）
  fuxi-autopilot.py dryfix N     演练修复 FB-N：装依赖、agy 改代码、测试、审查都真跑，但不开 issue / 推送 / 开 PR
  fuxi-autopilot.py beta [--force]   演练 beta 车次：判断要不要发、改版本号、写说明、提交，不推送（--force 不管有没有修复都走一遍）
  fuxi-autopilot.py beta --now   现在就按规则发一班 beta（不等时间，真发）
  fuxi-autopilot.py nightly [--now]  演练或立即跑一次夜间复盘（沉淀 LESSONS.md 与 IMPOSSIBLE.md）
  fuxi-autopilot.py retry-impossible [--limit N] [--dry]  用当前最新模型批量重跑 IMPOSSIBLE.md 待攻克池
  fuxi-autopilot.py install      装成 launchd 常驻任务 com.fuxi.autopilot（先跑 setup-user.sh）
  fuxi-autopilot.py uninstall    卸载
  fuxi-autopilot.py status       自检：隧道、隔离用户、agy 登录与额度
"""

from __future__ import annotations

import datetime
import fcntl
import fnmatch
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

HOME = os.path.expanduser("~")
SRC_DIR = os.path.dirname(os.path.abspath(__file__))
WORK = os.environ.get("AUTOPILOT_HOME", os.path.join(HOME, ".fuxi-autopilot"))
LOGS = os.path.join(WORK, "logs")
PUSH_CLONE = os.path.join(WORK, "Fuyu")
STATE = os.path.join(WORK, "state.json")
AGENT_ENV = os.path.join(HOME, ".fuxi-agent", ".env")
PLIST = os.path.join(HOME, "Library", "LaunchAgents", "com.fuxi.autopilot.plist")

AUTO_USER = os.environ.get("AUTOPILOT_USER", "fuxiauto")
AUTO_HOME = f"/Users/{AUTO_USER}"
SHARED = os.environ.get("AUTOPILOT_SHARED", "/Users/Shared/fuxi-autopilot")
INBOX = os.path.join(SHARED, "in")
AUTO_WORK = os.path.join(SHARED, "work")
AUTO_CLONE = os.path.join(AUTO_WORK, "Fuyu")
AUTO_WT = os.path.join(AUTO_WORK, "wt")
AUTO_OUT = os.path.join(AUTO_WORK, "out")
AUTO_PATH = f"{AUTO_HOME}/.local/bin:{AUTO_HOME}/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
PATH = f"{HOME}/.local/bin:{HOME}/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
os.environ["PATH"] = PATH

GHOSTTY = "/Applications/Ghostty.app"
NO_UI = os.environ.get("AUTOPILOT_NO_UI", "") == "1"
TRIAGE_MODEL = os.environ.get("AUTOPILOT_TRIAGE_MODEL", "gemini-4-neon-high")
IMPL_MODEL = os.environ.get("AUTOPILOT_IMPL_MODEL", "gemini-4-carbon-high")
REVIEW_MODEL = os.environ.get("AUTOPILOT_REVIEW_MODEL", "")
POLL_SEC = 60
MIN_GEMINI_PCT = 20
# 额度路由：agy 有两个额度池（Gemini、Claude/GPT，各有 5 小时和每周额度），都在隔离用户的 agy 沙盒里跑。
# 分诊用便宜的、实现用强的，按顺序挑第一个额度池还剩 MIN_POOL_PCT 以上、没在冷却的；都不够就排队，不重试。
TRIAGE_ROUTE = [m.strip() for m in (os.environ.get("AUTOPILOT_TRIAGE_ROUTE")
                                    or f"{TRIAGE_MODEL},claude-sonnet-5-5-medium").split(",") if m.strip()]
IMPL_ROUTE = [m.strip() for m in (os.environ.get("AUTOPILOT_IMPL_ROUTE")
                                  or f"{IMPL_MODEL},claude-opus-5-5-high").split(",") if m.strip()]
ROUTES = {"triage": TRIAGE_ROUTE, "impl": IMPL_ROUTE}
MIN_POOL_PCT = MIN_GEMINI_PCT
AMPLE_PCT = 60            # 主实现模型的额度池还剩这么多时，每天开工上限放宽到 bridge 的「额度充足时修复上限」
QUOTA_HOLD = 3600         # 调用撞了额度、又读不到重置时间时，这个池先冷却多久
QUOTA_REPORT_EVERY = 600
POOL_ZH = {"gemini": "Gemini", "claude": "Claude/GPT"}
ROUTE_NOW = {"triage": TRIAGE_MODEL, "impl": IMPL_MODEL}
MAX_DIFF_LINES = 600
OWNER_MAX_DIFF_LINES = 3000
AUTO_MERGE_LINES = 300
AUTO_MERGE_FILES = 8
INNER_FAST_MAX_PAGES = 6
TRIAGE_TIMEOUT = 20 * 60
IMPL_TIMEOUT = 60 * 60
WRAPUP_TIMEOUT = 15 * 60
TEST_TIMEOUT = 40 * 60
MAX_IMPL_ROUNDS = 5
MAX_AUTO_RETRIES = 2
NAME_PREFIX = re.compile(r"^(\d{1,2}:\d{2})\s*[^：:]{1,24}[：:]")


CUR_LIVE = None   # 主线程兼容引用；并发双车道优先走线程局部 _TLS.live
_TLS = threading.local()
PUSH_LOCK = threading.RLock()
CLONE_LOCK = threading.RLock()
STATE_LOCK = threading.RLock()


class SleepGuard:
    """24 小时无人模式防休眠守护：只要有在途任务且接了电源，持有 caffeinate -ims 阻止 macOS 空闲挂起，全闲即放。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._refs = 0
        self._proc: subprocess.Popen | None = None

    def enter(self) -> None:
        with self._lock:
            self._refs += 1
            if self._refs == 1 and self._proc is None and os.path.exists("/usr/bin/caffeinate"):
                try:
                    self._proc = subprocess.Popen(
                        ["/usr/bin/caffeinate", "-ims", "-w", str(os.getpid())],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                except OSError:
                    self._proc = None

    def exit(self) -> None:
        with self._lock:
            self._refs = max(0, self._refs - 1)
            if self._refs == 0 and self._proc is not None:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=3)
                except Exception:
                    pass
                self._proc = None

    @property
    def active_refs(self) -> int:
        with self._lock:
            return self._refs


SLEEP_GUARD = SleepGuard()


def _get_live():
    return getattr(_TLS, "live", None) or CUR_LIVE


def log(msg: str) -> None:
    print(f"{time.strftime('%F %T')} [autopilot] {msg}", flush=True)
    lv = _get_live()
    if lv is not None:
        lv.say(msg)


def live_line(text: str) -> None:
    lv = _get_live()
    if lv is not None:
        lv.line("  \033[2m" + text[:400] + "\033[0m")


# ---------- 配置与状态 ----------
def load_env() -> dict:
    env = {}
    try:
        with open(AGENT_ENV, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    env.update({k: v for k, v in os.environ.items() if k.startswith(("FUXI_", "AUTOPILOT_"))})
    return env


ENV = load_env()
BASE = (ENV.get("FUXI_REMOTE_URL") or f"http://127.0.0.1:{ENV.get('FUXI_LOCAL_PORT', '18790')}").rstrip("/")
TOKEN = ENV.get("FUXI_API_TOKEN", "")


def load_state() -> dict:
    with STATE_LOCK:
        try:
            with open(STATE, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}


def save_state(st: dict) -> None:
    with STATE_LOCK:
        os.makedirs(WORK, exist_ok=True)
        tmp = STATE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE)


# ---------- bridge API ----------
def api(method: str, path: str, body: dict | None = None, timeout: float = 60, raw: bool = False,
        retries: int = 3):
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    attempts = max(1, retries if method.upper() == "GET" else 1)
    for idx in range(attempts):
        req = urllib.request.Request(BASE + path, data=data, method=method,
                                     headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                payload = r.read()
            break
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500 or idx + 1 >= attempts:
                raise
            time.sleep(1.5 * (2 ** idx))
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError):
            if idx + 1 >= attempts:
                raise
            time.sleep(1.5 * (2 ** idx))
    if raw:
        return payload
    res = json.loads(payload or b"{}")
    if not res.get("ok", True):
        raise RuntimeError(res.get("error") or "bridge 返回失败")
    return res


DRY = False   # dryfix：整条修复流程照跑，但不开 issue、不推送、不开 PR、不回写 bridge
AUTOPILOT_CLAIMANTS = frozenset({"autopilot", "orca"})


class ClaimConflict(RuntimeError):
    """条目已被其他代理认领、结单或 /别做：自动驾驶静默让路，不记 stuck、不自动重试。"""


def api_retry(method: str, path: str, body: dict | None = None) -> dict:
    """回写结果用：桥接重新部署要 1～2 分钟，只试一次的话 PR 开了却没记上，3 小时后会被当成断线重修（2026-12-04 FB-51）。
    HTTP 409 认领冲突和 4xx 客户端错误不重试。"""
    deadline = time.time() + 300
    while True:
        try:
            return api(method, path, body)
        except ClaimConflict:
            raise
        except urllib.error.HTTPError as e:
            if e.code == 409:
                raw = ""
                try:
                    raw = e.read().decode("utf-8", "replace")
                except Exception:
                    pass
                try:
                    msg = json.loads(raw).get("error") or raw
                except ValueError:
                    msg = raw or str(e)
                raise ClaimConflict(msg) from None
            if 400 <= e.code < 500 or time.time() > deadline:
                raise
            log(f"回写 {path} 失败（{e}），15 秒后重试")
            time.sleep(15)
        except Exception as e:
            if time.time() > deadline:
                raise
            log(f"回写 {path} 失败（{e}），15 秒后重试")
            time.sleep(15)


def ownership_lost(n: int, src: str) -> str:
    """开工中、每轮写代码前、推送/开 PR 前向 bridge 复核归属：已被其他代理认领/结单/接管或主人 /别做 时返回原因，否则空串。"""
    if DRY:
        return ""
    path = f"/autopilot/github/{n}" if src == "github" else f"/feedback/{n}"
    try:
        it = (api("GET", path).get("item") or {})
    except Exception:
        return ""
    if not it:
        return ""
    st = str(it.get("status") or "")
    if st in ("fixed", "answered", "ignored"):
        pr = it.get("agent_pr")
        return f"条目状态已变为 {st}" + (f"（PR #{pr}）" if pr else "")
    if st == "in_progress":
        who = str(it.get("claimed_by") or "").strip()
        if who and who.lower() not in AUTOPILOT_CLAIMANTS:
            return f"已被 {who} 认领处理中"
    ap = it.get("autopilot") or {}
    if ap.get("rejected"):
        return "主人回了 /别做"
    if ap.get("hands_off"):
        return f"已由 {ap.get('hands_off_by') or '其他代理'} 接管（hands_off）"
    ap_st = str(ap.get("stage") or "")
    if ap_st in ("handed_off", "external_done", "merged", "released"):
        return f"自动驾驶阶段已变为 {ap_st}"
    return ""


def item_source(it: dict) -> str:
    return "github" if it.get("source") == "github" else "feedback"


def item_code(it: dict) -> str:
    return f"GH-{it['id']}" if item_source(it) == "github" else f"FB-{it['id']}"


def item_slug(it: dict) -> str:
    return f"gh-{it['id']}" if item_source(it) == "github" else f"fb-{it['id']}"


def item_branch(it: dict) -> str:
    ap = it.get("autopilot") or {}
    if ap.get("impl_route") == "orca" and ap.get("branch"):   # 交给 Orca 的：修 CI、解冲突接着 Orca 开的分支做
        return ap["branch"]
    return f"autopilot/{item_slug(it)}"


def post_event(n: int, event: str, source: str = "feedback", **kw) -> None:
    if DRY:
        log(f"（演练）跳过回写 {event}")
        return
    path = f"/autopilot/github/{n}" if source == "github" else f"/feedback/{n}/autopilot"
    api_retry("POST", path, {"event": event, **kw})


# ---------- 进程 ----------
def _stop(p: subprocess.Popen) -> None:
    try:
        os.killpg(p.pid, signal.SIGTERM)
        time.sleep(20)
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGKILL)
    except OSError:
        pass


def run(args: list[str], cwd: str | None = None, timeout: float = 600, logf: str | None = None,
        stdin: str | None = None, env: dict | None = None, on_line=None) -> tuple[int, str]:
    """on_line 给了就逐行读输出并回调（实时窗口用），否则一次读完。"""
    p = subprocess.Popen(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                         start_new_session=True, env=env)
    if on_line is None:
        try:
            out, _ = p.communicate(stdin.encode() if stdin is not None else None, timeout=timeout)
            rc = p.returncode
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGTERM)
            try:
                out, _ = p.communicate(timeout=20)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
                out, _ = p.communicate()
            rc = 124
    else:
        timer = threading.Timer(timeout, _stop, (p,))
        timer.daemon = True
        timer.start()
        chunks = []
        for raw in p.stdout:
            chunks.append(raw)
            try:
                on_line(raw.decode("utf-8", "replace").rstrip("\n"))
            except Exception:
                pass
        p.wait()
        timer.cancel()
        rc = 124 if p.returncode in (-signal.SIGTERM, -signal.SIGKILL) else p.returncode
        out = b"".join(chunks)
    text = (out or b"").decode("utf-8", "replace")
    if logf:
        with open(logf, "a", encoding="utf-8") as f:
            f.write(f"\n$ {' '.join(a if len(a) < 200 else a[:200] + '…' for a in args)}  (rc={rc})\n{text}\n")
    return rc, text


def as_auto(args: list[str], cwd: str | None = None, **kw) -> tuple[int, str]:
    """在隔离用户下跑：它没有本用户的密钥、ssh、gh 登录态，也读不了 /Users/<本用户>。"""
    head = ["sudo", "-n", "-u", AUTO_USER, "-H", "env", f"PATH={AUTO_PATH}", f"HOME={AUTO_HOME}", "CI=1",
            "LANG=en_US.UTF-8"]
    if cwd:
        return run(head + ["/bin/sh", "-c", 'cd "$0" && exec "$@"', cwd] + args, cwd="/", **kw)
    return run(head + args, cwd="/", **kw)


# ---------- 本机检查限核 ----------
# 用户常开着开发版浮屿干活，自动任务的 pnpm check / test:changed / 回归 / clippy 不能把核占满：
# 同一时间只跑一条反馈的检查；CPU 忙就先等；nice 10 让着前台；node --test、cargo 压到 CHECK_JOBS 路，
# 回归页浏览器最多 CHECK_BROWSERS 个。全在这边做，不改浮屿仓库的脚本。
# 不用 taskpolicy -b：后台策略会节流计时器和 I/O，正是 plist 里 ProcessType=Interactive 要避开的回归页抖动。
CHECK_JOBS = int(os.environ.get("AUTOPILOT_CHECK_JOBS", "2"))   # 12-07 晚 Mac 负载到 400，3 → 2
CHECK_BROWSERS = 2
CHECK_MIN_IDLE = 30            # 起检查前 CPU 空闲低于这个百分比就先等
CHECK_WAIT_MAX = 15 * 60       # 最多等这么久，到点照跑（已经限了并发、降了优先级）
CHECK_LOCK = threading.Lock()
CPUCAP_DIR = os.path.join(SHARED, "cpucap")
_CHECK_NOTED = False

NODE_SHIM = """#!/bin/sh
# 浮汐自动任务跑检查时垫在 PATH 最前：node --test 没给并发就补上，免得一口气占满所有核。
self_dir=$(cd "$(dirname "$0")" && pwd)
real=
IFS=:
for d in $PATH; do
  [ "$d" = "$self_dir" ] && continue
  [ -x "$d/node" ] && { real="$d/node"; break; }
done
unset IFS
[ -n "$real" ] || { echo "node shim: PATH 里找不到 node" >&2; exit 127; }
case " $* " in
  *" --test-concurrency"*) ;;
  *" --test "*) exec "$real" --test-concurrency="${FUXI_TEST_CONCURRENCY:-3}" "$@" ;;
esac
exec "$real" "$@"
"""

NODE_PRELOAD = """// 浮汐自动任务跑检查时经 NODE_OPTIONS 预加载：脚本里再用 process.execPath 起 node --test 时补上并发上限。
const cp = require("node:child_process");
const n = process.env.FUXI_TEST_CONCURRENCY || "3";
const wrap = (fn) => function (cmd, args, ...rest) {
  if (Array.isArray(args) && args.includes("--test") && /(^|[\\\\/])node(\\.exe)?$/.test(String(cmd))
      && !args.some((a) => String(a).startsWith("--test-concurrency"))) {
    args = [`--test-concurrency=${n}`, ...args];
  }
  return fn.call(this, cmd, args, ...rest);
};
cp.spawn = wrap(cp.spawn);
cp.spawnSync = wrap(cp.spawnSync);
require("node:module").syncBuiltinESMExports();
"""


def _write_if_changed(path: str, text: str, mode: int) -> None:
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == text:
                return
    except OSError:
        pass
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def check_env() -> list[str]:
    """检查命令前缀：env 限并发 + nice。垫片写不出来就不碰 node，绝不因此让检查跑不起来。"""
    env = [f"CARGO_BUILD_JOBS={CHECK_JOBS}", f"FUYU_HEAVY_BROWSERS={CHECK_BROWSERS}", "FUYU_HEAVY_SLOTS=1",
           f"FUXI_TEST_CONCURRENCY={CHECK_JOBS}"]
    try:
        os.makedirs(os.path.join(CPUCAP_DIR, "bin"), exist_ok=True)
        _write_if_changed(os.path.join(CPUCAP_DIR, "bin", "node"), NODE_SHIM, 0o755)
        _write_if_changed(os.path.join(CPUCAP_DIR, "node-cap.cjs"), NODE_PRELOAD, 0o644)
        env += [f"PATH={CPUCAP_DIR}/bin:{AUTO_PATH}", f"NODE_OPTIONS=--require={CPUCAP_DIR}/node-cap.cjs"]
    except OSError as e:
        log(f"写 node 并发垫片失败（{e}），这次 node --test 不限并发")
    return ["env", *env, "nice", "-n", "15"]


def cpu_idle_pct() -> float | None:
    rc, out = run(["top", "-l", "2", "-n", "0", "-s", "1"], timeout=20)
    m = re.findall(r"CPU usage:.*?([\d.]+)% idle", out or "")
    return float(m[-1]) if rc == 0 and m else None


def wait_for_cpu(label: str) -> None:
    start, said = time.time(), False
    while time.time() - start < CHECK_WAIT_MAX:
        idle = cpu_idle_pct()
        if idle is None or idle >= CHECK_MIN_IDLE:
            if said:
                log(f"CPU 空闲回到 {idle:.0f}%，开始{label}" if idle is not None else f"开始{label}")
            return
        if not said:
            log(f"机器正忙（CPU 空闲 {idle:.0f}%），{label}先等空闲到 {CHECK_MIN_IDLE}% 再跑，最多等 {CHECK_WAIT_MAX // 60} 分钟")
            said = True
        time.sleep(30)
    log(f"等了 {CHECK_WAIT_MAX // 60} 分钟 CPU 还是忙，{label}照跑（后台优先级）")


REMOTE_CHECKS = False   # 设置「自动驾驶检查走 winrel」：浮屿的 pnpm 检查包一层 pnpm heavy，交给 winrel 跑


def remote_args(args: list[str]) -> list[str] | None:
    """检查走 winrel 时改写的命令；不走（开关关、不是 pnpm 命令、已经是 heavy）返回 None。
    远程连不上时由 fuxiauto 的 ~/.config/fuyu-heavy/remote.json 里 "fallback": "local" 退回本机跑（照旧限核）。"""
    if not REMOTE_CHECKS or not args or args[0] != "pnpm" or (len(args) > 1 and args[1] == "heavy"):
        return None
    return ["pnpm", "heavy", "--", *args]


def check_auto(args: list[str], cwd: str | None = None, label: str = "", **kw) -> tuple[int, str]:
    """跑重检查：同一时间只一条、CPU 忙先等、nice + 并发上限；开了「检查走 winrel」时浮屿的 pnpm 检查转到 winrel。"""
    global _CHECK_NOTED
    remote = remote_args(args)
    if remote is not None:
        with CHECK_LOCK:
            return as_auto(check_env() + remote, cwd=cwd, **kw)
    with CHECK_LOCK:
        wait_for_cpu(label or "本机检查")
        if not _CHECK_NOTED:
            _CHECK_NOTED = True
            log(f"本机检查限核：nice 15，node 测试并发 {CHECK_JOBS}、cargo {CHECK_JOBS} 路、回归浏览器 {CHECK_BROWSERS} 个，"
                "同一时间只跑一条反馈的检查")
        return as_auto(check_env() + args, cwd=cwd, **kw)


def git(*args: str, cwd: str | None = None, logf: str | None = None, timeout: float = 300) -> tuple[int, str]:
    return run(["git", *args], cwd=cwd or PUSH_CLONE, logf=logf, timeout=timeout)


def ensure_keychain(logf: str | None = None) -> None:
    """初始化或解锁隔离用户的专属钥匙串 autopilot.keychain-db（绝不删除已有钥匙串，永久保留 agy OAuth 登录态）。
    macOS 对 login.keychain-db 文件名强制绑定系统账户密码，sudo -u 下锁死后无法用口令解锁；
    改用独立文件名 autopilot.keychain-db 配合隔离用户自己的 0600 随机口令文件，重启后也能免交互自动解锁。"""
    script = (
        'set -e\n'
        'cd /tmp\n'
        'mkdir -p "$HOME/Library/Keychains"\n'
        'K="$HOME/Library/Keychains/autopilot.keychain-db"\n'
        'P="$HOME/.keychain-pass"\n'
        'OLD="$HOME/Library/Keychains/login.keychain-db"\n'
        'if [ ! -s "$P" ] || [ ! -f "$K" ]; then\n'
        '  rm -f "$K"\n'
        '  umask 077\n'
        '  openssl rand -hex 24 > "$P"\n'
        '  PASS=$(cat "$P")\n'
        '  security create-keychain -p "$PASS" "$K"\n'
        '  security delete-keychain "$OLD" 2>/dev/null || true\n'
        'else\n'
        '  PASS=$(cat "$P")\n'
        'fi\n'
        'security set-keychain-settings "$K"\n'
        'security default-keychain -d user -s "$K"\n'
        'security list-keychains -d user -s "$K" /Library/Keychains/System.keychain\n'
        'security unlock-keychain -p "$PASS" "$K"\n'
    )
    rc, out = as_auto(["/bin/sh", "-c", script], timeout=30, logf=logf)
    if rc != 0:
        log(f"给 {AUTO_USER} 初始化/解锁钥匙串失败：{out.strip()[-160:]}")


class AuthNeeded(RuntimeError):
    """隔离用户 agy 登录态失效：暂停领活并回退队列，绝不误标条目为 stuck。"""


class QuotaHit(RuntimeError):
    """agy 某个额度池用完了：这个池冷却到重置时间，条目放回队列，不计失败次数。"""

    def __init__(self, pool: str, msg: str):
        super().__init__(msg)
        self.pool = pool


QUOTA_ERR_RE = re.compile(r"quota|rate[ _-]?limit|resource[ _-]?exhausted|\b429\b|usage limit|"
                          r"limit (?:reached|exceeded)|too many requests", re.I)


class AgyTimeout(RuntimeError):
    """agy 执行单轮超时（rc=3 / 124）：若已写完代码或已提交则自动衔接快速收尾，不直接丢弃成果。"""


AUTH_ERR_RE = re.compile(
    r"authentication (?:required|failed|timed out)|please sign in|not logged into antigravity",
    re.I,
)


def open_auth_window() -> None:
    """在本机桌面弹出 Ghostty 窗口引导主人完成一次隔离用户 agy OAuth 登录。"""
    if NO_UI or not os.path.isdir(GHOSTTY):
        return
    helper = os.path.join(WORK, "login-fuxiauto.sh")
    os.makedirs(WORK, exist_ok=True)
    with open(helper, "w", encoding="utf-8") as f:
        f.write(
            "#!/bin/bash\n"
            "clear\n"
            "printf '\\033[1;36m============================================================\\n'\n"
            "printf '  浮汐自动驾驶：请为隔离用户 %s 完成一次 agy 登录\\n' " + repr(AUTO_USER) + "\n"
            "printf '  登录成功后按两次 Ctrl+D（或输入 /quit）退出即可自动恢复开工\\n'\n"
            "printf '============================================================\\033[0m\\n\\n'\n"
            f"sudo -u {AUTO_USER} -i agy\n"
        )
    os.chmod(helper, 0o755)
    subprocess.Popen(
        ["open", "-na", GHOSTTY, "--args", f"--title=浮汐自动驾驶 · 登录 {AUTO_USER} agy", "-e", "/bin/bash", helper],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def notify_auth_needed(st: dict, reason: str = "") -> None:
    now = time.time()
    if now - float(st.get("auth_alert_at") or 0) < 6 * 3600:
        return
    st["auth_alert_at"] = now
    save_state(st)
    open_auth_window()
    if not DRY:
        try:
            api("POST", "/autopilot/beta", {
                "event": "auth_needed",
                "text": reason or f"隔离用户 {AUTO_USER} 的 agy 登录态已失效",
            })
        except Exception as e:
            log(f"上报 agy 登录失效通知出错：{e}")


def on_ac_power() -> bool:
    rc, out = run(["pmset", "-g", "batt"], timeout=10)
    return rc != 0 or "AC Power" in out


CLIPPY_MIN_BATTERY = 30


def battery_pct() -> int | None:
    rc, out = run(["pmset", "-g", "batt"], timeout=10)
    m = re.search(r"(\d+)%", out or "") if rc == 0 else None
    return int(m.group(1)) if m else None


def clippy_power_ok() -> bool:
    """改了 Rust 就要跑 clippy（CI 在 Windows 和 macOS 上都以 -D warnings 跑）：插电直接跑；用电池时电量够也跑，
    只在电量低于 CLIPPY_MIN_BATTERY 时跳过（#1470 就是用电池时跳过 clippy、推上去才被 CI 拦下）。"""
    if on_ac_power():
        return True
    pct = battery_pct()
    return pct is None or pct >= CLIPPY_MIN_BATTERY


def pool_of(model: str) -> str:
    return "claude" if re.match(r"(claude|gpt)", model or "", re.I) else "gemini"


def _iso_ts(s: str) -> float:
    try:
        return datetime.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc).timestamp()
    except ValueError:
        return 0.0


def parse_usage(out: str) -> dict:
    """agy usage 的输出 → {池: {"pct": 剩余百分比（5 小时和每周取小的）, "reset": 那个更紧的额度的重置时间}}。"""
    pools: dict = {}
    for line in (out or "").splitlines():
        m = re.search(r"(\d+)%", line)
        if not m:
            continue
        low = line.lower()
        pool = "claude" if ("claude" in low or "gpt" in low) else "gemini" if "gemini" in low else ""
        if not pool:
            continue
        r = re.search(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", line)
        pct, reset = int(m.group(1)), _iso_ts(r.group(0)) if r else 0.0
        cur = pools.get(pool)
        if cur is None or pct < cur["pct"]:
            pools[pool] = {"pct": pct, "reset": reset}
    return pools


def agy_pools() -> tuple[dict | None, bool]:
    """返回 ({池: {pct, reset}}, 是否未登录)；读不了返回 (None, …)。调用前先自动解锁 autopilot.keychain-db。"""
    ensure_keychain()
    rc, out = as_auto(["agy", "usage"], timeout=60)
    if rc != 0:
        return None, bool(AUTH_ERR_RE.search(out or ""))
    return parse_usage(out), False


def gemini_pct() -> tuple[int | None, bool]:
    """返回 (Gemini 池剩余额度百分比, 是否未登录)。"""
    pools, auth = agy_pools()
    if pools is None:
        return None, auth
    return (pools.get("gemini") or {}).get("pct"), False


def pick_model(lane: str, pools: dict, holds: dict | None = None, now: float | None = None) -> str | None:
    """这条线（triage / impl）按顺序挑第一个额度够、没在冷却的模型；都不行返回 None（排队）。"""
    now = now or time.time()
    for m in ROUTES[lane]:
        p = pool_of(m)
        info = pools.get(p)
        if not info or info["pct"] < MIN_POOL_PCT or float((holds or {}).get(p) or 0) > now:
            continue
        return m
    return None


def live_holds(st: dict, now: float | None = None) -> dict:
    now = now or time.time()
    holds = {p: t for p, t in (st.get("quota_hold") or {}).items() if float(t) > now}
    if holds != (st.get("quota_hold") or {}):
        st["quota_hold"] = holds
        save_state(st)
    return holds


def hold_pool(st: dict, pool: str, pools: dict | None = None, now: float | None = None) -> float:
    """调用撞了额度：这个池冷却到它的重置时间（读不到就一小时），并马上换路由。"""
    now = now or time.time()
    reset = float(((pools if pools is not None else LAST_POOLS) or {}).get(pool, {}).get("reset") or 0)
    until = reset if reset > now else now + QUOTA_HOLD
    st.setdefault("quota_hold", {})[pool] = until
    save_state(st)
    for lane in ROUTE_NOW:
        ROUTE_NOW[lane] = pick_model(lane, LAST_POOLS or {}, st["quota_hold"], now)
    log(f"agy {POOL_ZH.get(pool, pool)} 额度撞线，冷却到 {time.strftime('%m-%d %H:%M', time.localtime(until))}；"
        f"现在分诊走 {ROUTE_NOW['triage'] or '排队'}，实现走 {ROUTE_NOW['impl'] or '排队'}")
    return until


LAST_POOLS: dict = {}


def report_quota(st: dict, pools: dict, holds: dict, ample: bool, now: float | None = None) -> None:
    """额度和路由变了、或每 10 分钟，报给 bridge（/autopilot 和管理台显示）。"""
    now = now or time.time()
    body = {"pools": pools, "holds": holds, "routes": dict(ROUTE_NOW), "ample": ample}
    sig = json.dumps({**body, "pools": {p: v["pct"] for p, v in pools.items()}}, sort_keys=True)
    if sig == st.get("quota_sig") and now - float(st.get("quota_reported_at") or 0) < QUOTA_REPORT_EVERY:
        return
    try:
        api("POST", "/autopilot/quota", body, timeout=8)
        st["quota_sig"], st["quota_reported_at"] = sig, now
        save_state(st)
    except Exception as e:
        log(f"上报额度出错：{e}")


# ---------- 材料 ----------
def strip_names(q: str) -> str:
    return NAME_PREFIX.sub(r"\1：", q)


GH_IMG_RE = re.compile(
    r"https://(?:github\.com/user-attachments/assets/[A-Za-z0-9-]+|"
    r"user-images\.githubusercontent\.com/\d+/[A-Za-z0-9_.-]+\.(?:png|jpe?g|gif|webp))",
    re.I,
)
UNSAFE_GH_REPLY = re.compile(r"<\s*script|javascript:", re.I)
HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
INVISIBLE_CHARS_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
LONG_BLOB_RE = re.compile(r"(?<![/A-Za-z0-9])[A-Za-z0-9+/=_-]{240,}")
NOTE_ZH_RE = re.compile(r"^Release note:\s*(.+)$", re.M)
NOTE_EN_RE = re.compile(r"^Release note \(en\):\s*(.+)$", re.M)
UNSAFE_NOTE_RE = re.compile(r"https?://|www\.|\]\(|!\[|<\s*[a-zA-Z/!]|javascript:", re.I)
AI_TRAILER_RE = re.compile(
    r"(?im)^(?:co-authored-by:\s*(?:claude|gemini|antigravity|openai|cursor|github copilot).*|"
    r"🤖\s*generated with \[claude code\].*)\n?"
)
GH_RESOLVED_RE = re.compile(
    r"(?:已(?:经)?(?:解决|修复|修好|正常|恢复|好使)|确认(?:已)?(?:修复|解决|好)|"
    r"\b(?:works?\s+now|fixed\s+in|issue\s+is\s+resolved|solved)\b)",
    re.I,
)
GH_BROKEN_RE = re.compile(
    r"(?:还(?:是|没|没有)(?:有)?(?:修|好|解决|这样|那样|不行|没用|一样|老样子|会|出现|有问题)|"
    r"(?:又|再次)(?:出现|这样|复现|坏了|不行)|依(?:旧|然)|仍(?:然|旧)|没(?:有)?(?:修好|修复|解决)|"
    r"\b(?:still\s+(?:broken|happens|persists|failing|not\s+working)|not\s+fixed)\b)",
    re.I,
)
GH_TRUSTED_ASSOC = {"OWNER", "MEMBER", "COLLABORATOR"}
GH_TRUSTED_LOGINS = {"tixxin", "shenglin1001", "github-actions[bot]"}
CLICKFIX_PS_EXEC_RE = re.compile(r"\b(?:iex|Invoke-Expression)\b", re.I)
CLICKFIX_PS_FETCH_RE = re.compile(
    r"\b(?:irm|iwr|Invoke-RestMethod|Invoke-WebRequest|DownloadString|DownloadData|DownloadFile|"
    r"Start-BitsTransfer|FromBase64String)\b|Net\.WebClient",
    re.I,
)
CLICKFIX_PS_FMT_RE = re.compile(r"""(['"])\s*\{0\}[^'"\n]{0,120}\1\s*-f\b""", re.I)
CLICKFIX_PS_ENC_RE = re.compile(
    r"\b(?:powershell|pwsh)(?:\.exe)?\b[^\n]{0,160}\s-(?:e|ec|enc|encodedcommand)\s+[A-Za-z0-9+/=]{20,}|"
    r"\[scriptblock\]::Create\([\s\S]{0,240}(?:FromBase64String|Invoke-RestMethod|Invoke-WebRequest|\birm\b|\biwr\b)",
    re.I,
)
CLICKFIX_LURE_RE = re.compile(
    r"(?:Win\s*\+\s*[XR]|Windows PowerShell)[\s\S]{0,260}\bpaste\s+the\s+(?:code|command|script)\b|"
    r"\bpaste\s+the\s+(?:code|command|script)\s+above\b[\s\S]{0,220}\b(?:PowerShell|Terminal|Run)\b",
    re.I,
)
CLICKFIX_PAYLOAD_RE = re.compile(
    r"\b(?:iex|irm|iwr|Invoke-Expression|Invoke-RestMethod|mshta|certutil|regsvr32|powershell|pwsh|curl|wget)\b",
    re.I,
)
CLICKFIX_LOLBIN_RE = re.compile(
    r"\bmshta(?:\.exe)?\s+(?:https?://|vbscript:|javascript:)|"
    r"\bregsvr32(?:\.exe)?\s+[^\n]*/i:https?://|"
    r"\bcertutil(?:\.exe)?\s+[^\n]*-urlcache\b",
    re.I,
)
CLICKFIX_PIPE_SH_RE = re.compile(
    r"(?:base64\s+(?:-d|--decode)|openssl\s+enc\s+-d)[^\n|]{0,160}\|\s*(?:sudo\s+)?(?:ba|z)?sh\b|"
    r"\b(?:curl|wget)\b[^\n|]{0,200}https?://(?!(?:sh\.rustup\.rs|get\.pnpm\.io|brew\.sh|"
    r"raw\.githubusercontent\.com/nvm-sh/)\b)[^\s|\"'`]+[^\n|]{0,120}\|\s*(?:sudo\s+)?(?:ba|z)?sh\b",
    re.I,
)


def _gh_comment_login(c: dict) -> str:
    return str((c.get("author") or c.get("user") or {}).get("login") or "").strip()


def _gh_comment_assoc(c: dict) -> str:
    return str(c.get("authorAssociation") or c.get("author_association") or "").strip().upper()


def _is_trusted_gh_author(c: dict, repo: str = "TixXin/Fuyu") -> bool:
    if _gh_comment_assoc(c) in GH_TRUSTED_ASSOC:
        return True
    who = _gh_comment_login(c).lower()
    if not who:
        return False
    owner = (repo or "").split("/")[0].strip().lower()
    return who in GH_TRUSTED_LOGINS or (bool(owner) and who == owner)


def _is_reporter_or_trusted(c: dict, reporter: str, repo: str = "TixXin/Fuyu") -> bool:
    if _is_trusted_gh_author(c, repo):
        return True
    who = _gh_comment_login(c).lower()
    return bool(who and reporter and who == reporter.strip().lower())


def _gh_comment_rest_id(c: dict) -> int | None:
    for k in ("databaseId", "id"):
        v = c.get(k)
        if isinstance(v, int) and v > 0:
            return v
        if isinstance(v, str) and v.isdigit():
            return int(v)
    url = str(c.get("url") or c.get("html_url") or "")
    m = re.search(r"#issuecomment-(\d+)\b", url) or re.search(r"/issues/comments/(\d+)\b", url)
    return int(m.group(1)) if m else None


def is_malicious_gh_comment(c: dict, repo: str = "TixXin/Fuyu") -> list[str]:
    if _is_trusted_gh_author(c, repo):
        return []
    raw = str(c.get("body") or "")
    clean = INVISIBLE_CHARS_RE.sub("", HTML_COMMENT_RE.sub("", raw))
    variants = (raw,) if raw == clean else (raw, clean)
    reasons: list[str] = []
    if any(CLICKFIX_PS_EXEC_RE.search(v) and (CLICKFIX_PS_FETCH_RE.search(v) or CLICKFIX_PS_FMT_RE.search(v))
           for v in variants):
        reasons.append("ps-download-exec")
    if any(CLICKFIX_PS_ENC_RE.search(v) for v in variants):
        reasons.append("ps-encoded-exec")
    if any(CLICKFIX_LURE_RE.search(v) and CLICKFIX_PAYLOAD_RE.search(v) for v in variants):
        reasons.append("clickfix-lure")
    if any(CLICKFIX_LOLBIN_RE.search(v) for v in variants):
        reasons.append("windows-lolbin")
    if any(CLICKFIX_PIPE_SH_RE.search(v) for v in variants):
        reasons.append("pipe-to-shell")
    return reasons


def sanitize_untrusted_text(text: str, limit: int = 8000) -> str:
    """剥离不可见 HTML 注释、零宽/双向控制字符与超长编码块，防隐藏提示词注入。"""
    s = HTML_COMMENT_RE.sub("", text or "")
    s = INVISIBLE_CHARS_RE.sub("", s)
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", s)
    s = LONG_BLOB_RE.sub("[已省略长编码片段]", s)
    return s.strip()[:limit]


def _download_gh_images(texts: list[str], media_dir: str, logf: str) -> None:
    urls: list[str] = []
    for txt in texts:
        for u in GH_IMG_RE.findall(txt or ""):
            if u not in urls:
                urls.append(u)
    for idx, url in enumerate(urls[:6], 1):
        ext = os.path.splitext(urllib.parse.urlparse(url).path)[1].lower()
        if ext not in (".png", ".jpg", ".jpeg", ".gif", ".webp"):
            ext = ".png"
        dst = os.path.join(media_dir, f"gh_img_{idx:02d}{ext}")
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "fuxi-autopilot"})
            with urllib.request.urlopen(req, timeout=30) as r:
                data = r.read(10 << 20)
            if data:
                with open(dst, "wb") as f:
                    f.write(data)
        except Exception as e:
            log(f"下载 GitHub Issue 图片失败（{url[:60]}）：{e}")


def fetch_gh_issue_full(repo: str, num: int, logf: str) -> dict:
    rc, out = run(["gh", "issue", "view", str(num), "-R", repo, "--json",
                   "number,title,body,author,labels,state,comments,createdAt,updatedAt,url"],
                  timeout=60, logf=logf)
    if rc != 0:
        return {}
    try:
        data = json.loads(out or "{}")
    except ValueError:
        return {}
    if isinstance(data.get("comments"), list):
        kept = []
        for c in data["comments"]:
            reasons = is_malicious_gh_comment(c, repo) if isinstance(c, dict) else []
            if not reasons:
                kept.append(c)
                continue
            cid = _gh_comment_rest_id(c)
            who = _gh_comment_login(c)
            if not DRY and cid:
                rc_del, _ = run(["gh", "api", "-X", "DELETE", f"repos/{repo}/issues/comments/{cid}"],
                                timeout=30, logf=logf)
                if rc_del == 0 and who:
                    run(["gh", "api", "-X", "PUT", f"/user/blocks/{who}"], timeout=15)
            log(f"[安全拦截] 已自动剔除并删除 #{num} 下 @{who or '?'} 的恶意投毒评论（{','.join(reasons)}）")
        data["comments"] = kept
    return data


def prepare_inbox(it: dict, repo: str, logf: str) -> str:
    n = it["id"]
    src = item_source(it)
    d = os.path.join(INBOX, item_slug(it))
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(os.path.join(d, "media"), mode=0o755)
    ap = it.get("autopilot") or {}
    if src == "github":
        live = fetch_gh_issue_full(repo, n, logf)
        raw_comments = (live.get("comments") or [])[-30:]
        comments = [
            {
                "author": (c.get("author") or {}).get("login") or "",
                "author_association": _gh_comment_assoc(c) or "NONE",
                "trusted": _is_trusted_gh_author(c, repo),
                "created_at": c.get("createdAt") or "",
                "body": sanitize_untrusted_text(c.get("body") or "", 3000),
            }
            for c in raw_comments
        ]
        raw_body = HTML_COMMENT_RE.sub("", (live.get("body") if live else it.get("detail")) or "")
        fbj = {
            "source": "github",
            "code": f"GH-{n}",
            "issue": n,
            "title": sanitize_untrusted_text((live.get("title") if live else it.get("title")) or "", 300),
            "state": (live.get("state") if live else "OPEN") or "OPEN",
            "author": ((live.get("author") or {}).get("login") if live else it.get("author")) or "",
            "labels": [lb.get("name") for lb in (live.get("labels") or []) if isinstance(lb, dict)] if live else list(it.get("labels") or []),
            "url": (live.get("url") if live else it.get("html_url")) or "",
            "body": sanitize_untrusted_text(raw_body, 8000),
            "comments": comments,
            "total_comments": len(live.get("comments") or []) if live else int(it.get("comments") or 0),
            "owner_note": ap.get("note") or "",
        }
        with open(os.path.join(d, "feedback.json"), "w", encoding="utf-8") as f:
            json.dump(fbj, f, ensure_ascii=False, indent=1)
        _download_gh_images(
            [raw_body] + [HTML_COMMENT_RE.sub("", c.get("body") or "") for c in raw_comments],
            os.path.join(d, "media"),
            logf,
        )
    else:
        fbj = {k: it.get(k) for k in ("code", "category_zh", "title", "detail", "platform", "count", "status", "issue",
                                       "fixed_in", "progress")}
        fbj["title"] = sanitize_untrusted_text(str(fbj.get("title") or ""), 300)
        fbj["detail"] = sanitize_untrusted_text(str(fbj.get("detail") or ""), 2000)
        fbj["source"] = "feedback"
        fbj["quotes"] = [sanitize_untrusted_text(strip_names(q), 600) for q in it.get("quotes") or []]
        fbj["owner_note"] = ap.get("note") or ""
        linked_issue = int(it.get("issue") or 0)
        if linked_issue > 0:
            live = fetch_gh_issue_full(repo, linked_issue, logf)
            if live:
                raw_comments = (live.get("comments") or [])[-20:]
                raw_body = HTML_COMMENT_RE.sub("", live.get("body") or "")
                fbj["linked_github_issue"] = {
                    "issue": linked_issue,
                    "title": sanitize_untrusted_text(live.get("title") or "", 300),
                    "body": sanitize_untrusted_text(raw_body, 5000),
                    "comments": [
                        {
                            "author": (c.get("author") or {}).get("login") or "",
                            "author_association": _gh_comment_assoc(c) or "NONE",
                            "trusted": _is_trusted_gh_author(c, repo),
                            "created_at": c.get("createdAt") or "",
                            "body": sanitize_untrusted_text(c.get("body") or "", 2000),
                        }
                        for c in raw_comments
                    ],
                }
                _download_gh_images(
                    [raw_body] + [HTML_COMMENT_RE.sub("", c.get("body") or "") for c in raw_comments],
                    os.path.join(d, "media"),
                    logf,
                )
        with open(os.path.join(d, "feedback.json"), "w", encoding="utf-8") as f:
            json.dump(fbj, f, ensure_ascii=False, indent=1)
        for m in it.get("media") or []:
            name = os.path.basename(m.get("name") or "")
            if not name:
                continue
            dst = os.path.join(d, "media", name)
            try:
                data = api("GET", f"/feedback/{n}/media/{urllib.parse.quote(name)}", timeout=180, raw=True)
            except Exception as e:
                log(f"FB-{n} 附件 {name} 下载失败：{e}")
                continue
            with open(dst, "wb") as f:
                f.write(data)
            if name.endswith(".mp4") and shutil.which("ffmpeg"):
                stem = os.path.join(d, "media", name[:-4])
                run(["ffmpeg", "-loglevel", "error", "-i", dst, "-vf", "fps=1", "-frames:v", "20", f"{stem}_f%02d.jpg"],
                    timeout=120, logf=logf)
                os.remove(dst)
    with open(os.path.join(d, "context.md"), "w", encoding="utf-8") as f:
        f.write(repo_context(repo, n if src == "feedback" else -1, logf))
    for root, dirs, files in os.walk(d):
        for x in dirs:
            os.chmod(os.path.join(root, x), 0o755)
        for x in files:
            os.chmod(os.path.join(root, x), 0o644)
    return d


def repo_context(repo: str, n: int, logf: str) -> str:
    parts = []
    for title, args in (
        ("最近的版本", ["release", "list", "-R", repo, "-L", "6"]),
        ("开着的 issue", ["issue", "list", "-R", repo, "-L", "60", "--state", "open"]),
        ("最近关掉的 issue", ["issue", "list", "-R", repo, "-L", "40", "--state", "closed"]),
        ("开着的 PR", ["pr", "list", "-R", repo, "-L", "40", "--state", "open"]),
        ("最近合并的 PR", ["pr", "list", "-R", repo, "-L", "40", "--state", "merged"]),
    ):
        rc, out = run(["gh", *args], timeout=60, logf=logf)
        parts.append(f"## {title}\n\n{out.strip() if rc == 0 else '（没取到）'}\n")
    try:
        rows = api("GET", "/feedback?days=30&ignored=1")["items"]
        lines = [f"- {r['code']} [{r.get('status')}] {r.get('title')}" + (f" issue#{r['issue']}" if r.get("issue") else "")
                 for r in rows if r.get("id") != n]
        parts.append("## 近 30 天其他群反馈\n\n" + "\n".join(lines[:80]) + "\n")
    except Exception as e:
        parts.append(f"## 近 30 天其他群反馈\n\n（没取到：{e}）\n")
    return "\n".join(parts)


def sync_coverage_table(logf: str | None = None) -> None:
    """将主工作区的回归页覆盖率表同步进隔离克隆，避免 fuxiauto 退回引用图误跑全部 126 个回归页。"""
    src = os.path.join(HOME, "Desktop", "projects", "Fuyu", ".git", "fuyu-regression-coverage.json")
    if not os.path.isfile(src) or not os.path.isdir(os.path.join(AUTO_CLONE, ".git")):
        return
    try:
        os.makedirs(INBOX, mode=0o755, exist_ok=True)
        stage = os.path.join(INBOX, "_fuyu-regression-coverage.json")
        dst = os.path.join(AUTO_CLONE, ".git", "fuyu-regression-coverage.json")
        rc, out = as_auto(["stat", "-f", "%m", dst], timeout=10)
        dst_mtime = int(out.strip()) if rc == 0 and out.strip().isdigit() else 0
        if int(os.path.getmtime(src)) <= dst_mtime:
            return
        shutil.copy2(src, stage)
        os.chmod(stage, 0o644)
        as_auto(["cp", stage, dst], timeout=30, logf=logf)
        os.remove(stage)
    except OSError:
        pass


def wt_has_uncommitted(wt: str, logf: str | None = None) -> bool:
    if not os.path.isdir(wt):
        return False
    rc, out = as_auto(["git", "status", "--porcelain"], cwd=wt, timeout=30, logf=logf)
    return rc == 0 and bool((out or "").strip())


def auto_checkout(name: str, branch: str | None, logf: str, from_remote: bool = False,
                  allow_resume: bool = False) -> str:
    """在隔离用户的克隆里准备工作区：分诊用 detached，修复用新分支；allow_resume 为真时保留上一轮超时留下的已完成改动。"""
    with CLONE_LOCK:
        wt = os.path.join(AUTO_WT, name)
        if not os.path.isdir(os.path.join(AUTO_CLONE, ".git")):
            rc, out = as_auto(["git", "clone", "--filter=blob:none", f"https://github.com/{REPO}.git", AUTO_CLONE],
                              timeout=1800, logf=logf)
            if rc != 0:
                raise RuntimeError(f"克隆失败：{out[-300:]}")
        rc, out = as_auto(["git", "fetch", "-q", "origin", "main"], cwd=AUTO_CLONE, timeout=600, logf=logf)
        if rc != 0:
            raise RuntimeError(f"fetch 失败：{out[-300:]}")
        sync_coverage_table(logf)
        if allow_resume and branch and not from_remote and os.path.isdir(wt):
            rc_b, cur_b = as_auto(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=wt, timeout=15)
            if rc_b == 0 and cur_b.strip() == branch and not notes_of(wt):
                if wt_has_uncommitted(wt, logf) or auto_commits(wt, logf) > 0:
                    log(f"检测到 {wt} 保留有上一轮未走完的改动，直接复用现有工作区继续收尾")
                    return wt
        base = "origin/main"
        if branch and from_remote:
            rc, out = as_auto(["git", "fetch", "-q", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}"],
                              cwd=AUTO_CLONE, timeout=600, logf=logf)
            if rc != 0:
                raise RuntimeError(f"拉 PR 分支失败：{out[-300:]}")
            base = f"origin/{branch}"
        as_auto(["git", "worktree", "remove", "--force", wt], cwd=AUTO_CLONE, logf=logf)
        as_auto(["git", "worktree", "prune"], cwd=AUTO_CLONE, logf=logf)
        if branch:
            args = ["git", "worktree", "add", "-q", "-B", branch, wt, base]
        else:
            args = ["git", "worktree", "add", "-q", "--detach", wt, "origin/main"]
        rc, out = as_auto(args, cwd=AUTO_CLONE, logf=logf)
        if rc != 0:
            raise RuntimeError(f"建工作区失败：{out[-300:]}")
        return wt


def render(name: str, **kw) -> str:
    with open(os.path.join(SRC_DIR, "prompts", name), encoding="utf-8") as f:
        text = f.read()
    for k, v in kw.items():
        text = text.replace("{" + k + "}", str(v))
    return text


class Live:
    """一个任务一份实时日志，并弹一个 Ghostty 窗口跟着看；任务结束约 12 秒后连同 Ghostty 实例一起关掉。"""

    def __init__(self, title: str, slug: str):
        os.makedirs(LOGS, exist_ok=True)
        self.path = os.path.join(LOGS, f"live-{slug}-{time.strftime('%m%d-%H%M%S')}.log")
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(f"\033[1;36m{'=' * 60}\n  {title}\n{'=' * 60}\033[0m\n\n")
        self._open_window(title)

    def _open_window(self, title: str) -> None:
        if NO_UI or not os.path.isdir(GHOSTTY):
            return
        watch = os.path.join(WORK, "watch.sh")
        with open(watch, "w", encoding="utf-8") as f:
            f.write(
                '#!/bin/bash\n'
                'LIVE="$1"\n'
                'OWNER_PID="$2"\n'
                'clear\n'
                'tail -n +1 -f "$LIVE" &\n'
                'T=$!\n'
                'while [ ! -f "$LIVE.done" ]; do\n'
                '  if [ -n "$OWNER_PID" ] && ! kill -0 "$OWNER_PID" 2>/dev/null; then\n'
                '    sleep 1\n'
                '    kill "$T" 2>/dev/null\n'
                "    printf '\\n\\033[2m守护进程已重启或退出，窗口 3 秒后自动关闭\\033[0m\\n'\n"
                '    read -t 3 _\n'
                '    exit 0\n'
                '  fi\n'
                '  sleep 1\n'
                'done\n'
                'sleep 1\n'
                'kill "$T" 2>/dev/null\n'
                "printf '\\n\\033[2m任务已完成，窗口 10 秒后自动关闭（按回车立即关闭）\\033[0m\\n'\n"
                'read -t 10 _\n'
                'exit 0\n'
            )
        os.chmod(watch, 0o755)
        subprocess.Popen(
            [
                "open", "-gna", GHOSTTY, "--args",
                "--quit-after-last-window-closed=true",
                "--window-save-state=never",
                "--wait-after-command=false",
                f"--title={title}",
                "-e", "/bin/bash", watch, self.path, str(os.getpid()),
            ],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    def say(self, text: str) -> None:
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(f"\033[2m{time.strftime('%H:%M:%S')}\033[0m {text}\n")

    def line(self, text: str) -> None:
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(text + "\n")

    def close(self, text: str) -> None:
        self.say(text)
        open(self.path + ".done", "w").close()
        reap_live_windows(self.path, delay=12)


def reap_live_windows(live_path: str = "", delay: int = 0) -> None:
    """后台（open -g）启动的 Ghostty 实例在被点开前不建窗口，命令不跑就永远不退出；任务结束后按日志路径直接结束它。"""
    if NO_UI or not os.path.isdir(GHOSTTY):
        return
    pattern = "Ghostty.app/Contents/MacOS/ghostty .*" + os.path.join(WORK, "watch.sh") + (" " + live_path if live_path else "")
    subprocess.Popen(
        ["/bin/sh", "-c", f"sleep {int(delay)}; pkill -f \"$0\"", pattern],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )


def _tool_arg(info: dict) -> str:
    params = info.get("parameters") or {}
    for k in ("CommandLine", "Path", "AbsolutePath", "DirectoryPath", "Query", "Pattern", "SearchPath", "Url"):
        if params.get(k):
            return str(params[k])
    return " ".join(f"{k}={v}" for k, v in list(params.items())[:2])


def fmt_agy(ev: dict) -> str | None:
    """agy stream-json 的一行事件转成给人看的一行。"""
    kind = ev.get("event")
    if kind == "init":
        return f"\033[1m▶ agy 启动\033[0m（{(ev.get('init') or {}).get('model', '')}）"
    if kind == "result":
        r = ev.get("result") or {}
        tok = (r.get("usage") or {}).get("total_tokens", 0)
        return f"\033[1;32m✓ agy 结束\033[0m {r.get('status')}，{int(r.get('duration_seconds') or 0)} 秒，{tok} tokens"
    s = ev.get("step_update") or {}
    typ, st = s.get("step_type"), s.get("state")
    if typ == "tool" and st == "ACTIVE":
        arg = _tool_arg(s.get("tool_info") or {}).replace("\n", " ")
        return f"  \033[33m🔧 {s.get('tool_name')}\033[0m {arg[:200]}"
    if typ == "tool" and st == "DONE" and s.get("tool_name") == "run_command":
        m = re.search(r"exited with code (\d+)", (s.get("tool_info") or {}).get("output") or "")
        return f"     ↳ 退出码 {m.group(1)}" if m else None
    if typ == "agent_response" and st == "DONE" and (s.get("text_delta") or "").strip():
        text = s["text_delta"].strip()
        return "  💬 " + (text if len(text) < 1500 else text[:1500] + "…").replace("\n", "\n     ")
    return None


def agy_json(prompt: str, cwd: str, inbox: str, model: str, schema: str | None, timeout: int, logf: str,
             live: Live | None = None) -> dict:
    args = ["agy", "-p", prompt, "--model", model, "--sandbox", "--dangerously-skip-permissions",
            "--add-dir", inbox, "--output-format", "stream-json", "--print-timeout", f"{timeout - 60}s"]
    if schema:
        dst = os.path.join(inbox, os.path.basename(schema))
        shutil.copy(schema, dst)
        os.chmod(dst, 0o644)
        args += ["--json-schema", dst]
    res: dict = {}
    live = live or _get_live()
    t0 = time.monotonic()
    last_ev = [t0]
    stop_hb = threading.Event()

    def _heartbeat() -> None:
        while not stop_hb.wait(30.0):
            if live and (time.monotonic() - last_ev[0]) >= 28.0:
                el = int(time.monotonic() - t0)
                live.say(f"⏳ agy 正在后台执行编译或测试子任务（已运行 {el // 60}m{el % 60:02d}s）…")

    hb = threading.Thread(target=_heartbeat, name="agy-hb", daemon=True)
    hb.start()

    def on_line(line: str) -> None:
        last_ev[0] = time.monotonic()
        try:
            ev = json.loads(line)
        except ValueError:
            if live and line.strip():
                live.line("  " + line[:300])
            return
        if ev.get("event") == "result":
            res.update(ev.get("result") or {})
        if live:
            text = fmt_agy(ev)
            if text:
                live.line(text)

    try:
        rc, out = as_auto(args, cwd=cwd, timeout=timeout, logf=logf, on_line=on_line)
    finally:
        stop_hb.set()
    if rc != 0 or res.get("status") != "SUCCESS":
        err_tail = (res.get("error") or res.get("response") or out)[-400:]
        if AUTH_ERR_RE.search(err_tail) or AUTH_ERR_RE.search(out[-1000:]):
            raise AuthNeeded(f"agy 未登录或认证过期：{err_tail[-200:]}")
        # 只看报错本身（模型的回答里可能正好在讲限流代码）
        quota_src = (res.get("error") or "") + ("" if res else out[-600:])
        if QUOTA_ERR_RE.search(quota_src):
            raise QuotaHit(pool_of(model), f"agy {model} 额度用完：{quota_src[-200:]}")
        if rc in (3, 124) or "timed out" in (res.get("error") or "").lower():
            raise AgyTimeout(f"agy 超时（rc={rc}）：{err_tail[-240:]}")
        raise RuntimeError(f"agy 失败（rc={rc}）：{(res.get('response') or out)[-400:]}")
    return res


# ---------- 闸门 ----------
def hits_deny(paths: list[str], deny: list[str]) -> list[str]:
    """禁区路径匹配：
    - 以 `/` 结尾的视为目录前缀（如 `.github/`、`scripts/release/`）；
    - 含通配符（`*` `?` `[`）的走 fnmatch；
    - 其他具体文件路径（如 `package.json`、`src-tauri/tauri.conf.json`）只做仓库根路径精确匹配，
      避免 `package.json` 误杀 `plugins/v3/official/stock/package.json`（12-07 FB-77）。"""
    rules = [d.strip().lstrip("./").lstrip("/") for d in deny if d and d.strip()]
    out: list[str] = []
    for raw in paths:
        p = (raw or "").strip().lstrip("./").lstrip("/")
        if not p:
            continue
        for d in rules:
            if d.endswith("/"):
                if p.startswith(d):
                    out.append(raw)
                    break
            elif any(ch in d for ch in "*?["):
                if fnmatch.fnmatch(p, d):
                    out.append(raw)
                    break
            elif p == d:
                out.append(raw)
                break
    return out


def gate(t: dict, deny: list[str]) -> tuple[str, list[str]]:
    """模型说 auto_fix 不算数：任一条不满足就降成 propose，返回 (结论, 拦下的理由)。"""
    d = t.get("decision") or "propose"
    if d != "auto_fix":
        return (d if d in ("propose", "needs_info", "reply", "ignore") else "propose"), []
    why = []
    if float(t.get("confidence") or 0) < 0.75:
        why.append(f"把握只有 {int(float(t.get('confidence') or 0) * 100)}%")
    if t.get("risk") != "low":
        why.append(f"风险{t.get('risk')}")
    if t.get("effort") not in ("S", "M"):
        why.append("改动大")
    if t.get("product_call"):
        why.append("涉及设计取舍")
    if t.get("verifiable") != "auto":
        why.append("要真机验证")
    if t.get("kind") not in ("bug", "ux"):
        why.append(f"类型是{t.get('kind')}")
    if not t.get("valid"):
        why.append("代码里没对上")
    if t.get("duplicate_of") or t.get("fixed_in"):
        why.append("可能重复或已修")
    bad = hits_deny(t.get("files") or [], deny)
    if bad:
        why.append("碰到禁区 " + "、".join(bad[:3]))
    return ("propose" if why else "auto_fix"), why


# ---------- 分诊 ----------
def item_lock(n):
    """同一条反馈同时只许一个任务（守护进程、手动 triage、dryfix）；拿不到返回 None。
    2026-12-04 演练和主人 /做 批准的正式修复撞在同一个工作区上。"""
    os.makedirs(WORK, exist_ok=True)
    fh = open(os.path.join(WORK, f"fb-{n}.lock"), "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def with_live(title: str, slug: str, key, fn, *args):
    """一个任务一个实时窗口；嵌套调用（修复前先补分诊）共用外层窗口。key 是锁名（反馈编号或 "beta"）。"""
    global CUR_LIVE
    if getattr(_TLS, "live", None) is not None or CUR_LIVE is not None:
        return fn(*args)
    lock = item_lock(key)
    if lock is None:
        log(f"{key} 已有别的任务在跑，这次跳过")
        return None
    lv = Live(title, slug)
    _TLS.live = lv
    if threading.current_thread() is threading.main_thread():
        CUR_LIVE = lv
    SLEEP_GUARD.enter()
    end = "任务结束"
    try:
        return fn(*args)
    except Exception as e:
        end = f"任务出错：{e}"
        raise
    finally:
        SLEEP_GUARD.exit()
        _TLS.live = None
        if CUR_LIVE is lv:
            CUR_LIVE = None
        lv.close(end)
        lock.close()


def triage(it: dict, q: dict, st: dict) -> dict | None:
    code = item_code(it)
    slug = item_slug(it)
    return with_live(f"浮汐自动驾驶 · 分诊 {code}：{it.get('title', '')}", f"{slug}-triage",
                     slug, _triage, it, q, st)


def maybe_reply_github_issue(it: dict, t: dict, g: str, logf: str,
                             existing_comments: list[dict] | None = None,
                             decided: dict | None = None) -> None:
    """GitHub Issue 分诊完成后自动礼貌首评（覆盖 needs_info / reply / duplicate 及 auto_fix / propose 接单说明，幂等防重复）。"""
    if DRY or item_source(it) != "github":
        return
    ap = it.get("autopilot") or {}
    if ap.get("gh_replied") and g not in ("needs_info",):
        return
    if ap.get("gh_replied") and not ap.get("triaged_at"):
        return
    num = int(it["id"])
    text = ""
    label = ""
    kind = ""
    if g == "needs_info":
        q_text = (t.get("question") or t.get("reply_draft") or "").strip()
        if q_text:
            text = f"感谢反馈！为了更准确复现和定位，麻烦补充以下信息：\n\n{q_text}"
            label = "needs-info"
            kind = "needs_info"
    elif g == "reply":
        draft = (t.get("reply_draft") or "").strip()
        if draft:
            text = draft
            kind = "reply"
    elif g == "ignore" and t.get("duplicate_of"):
        dup = str(t.get("duplicate_of") or "").strip()
        draft = (t.get("reply_draft") or f"感谢反馈，这个问题与 {dup} 重复，将在原条目统一跟进。").strip()
        text = draft
        label = "duplicate"
        kind = "duplicate"
    elif g in ("auto_fix", "propose"):
        draft = (t.get("reply_draft") or "").strip()
        if draft:
            text = draft
        elif g == "auto_fix" or (decided or {}).get("verdict") == "go":
            text = "感谢反馈！已定位相关代码并排入处理队列，后续测试版发布后会在这里同步更新说明。"
        else:
            text = "感谢反馈！已记录并转交维护者评估范围与方案，后续有进展会在这里同步。"
        kind = "ack"
    if not text or len(text) > 800 or UNSAFE_GH_REPLY.search(text):
        return
    # 防止模型在评论里输出指向非本仓库的可疑外链
    for m in re.finditer(r"https?://([^\s)>\"']+)", text, re.I):
        if not m.group(1).lower().startswith(f"github.com/{REPO.lower()}"):
            log(f"GH-{num} 自动评论草稿含外部链接，跳过自动评论")
            return
    cmts = existing_comments or []
    if any((c.get("body") or "").strip() == text.strip() for c in cmts):
        return
    rc, out = run(["gh", "issue", "comment", str(num), "-R", REPO, "--body", text], timeout=60, logf=logf)
    if rc == 0:
        if label:
            run(["gh", "label", "create", label, "-R", REPO, "--color", "fbca04"], timeout=30)
            run(["gh", "issue", "edit", str(num), "-R", REPO, "--add-label", label], timeout=60, logf=logf)
        post_event(num, "gh_replied", source="github", kind=kind, comments=len(cmts) + 1)
        log(f"GH-{num} 已在 GitHub Issue 自动回复（{kind}）")
    else:
        log(f"GH-{num} 自动评论失败：{out.strip()[-150:]}")


def _is_bot_or_auto_comment(c: dict) -> bool:
    login = str((c.get("author") or {}).get("login") or "")
    body = c.get("body") or ""
    if login.endswith("[bot]"):
        return True
    if "感谢反馈！为了更准确复现和定位" in body or "已在测试版 **" in body or "<!-- released:" in body:
        return True
    if "已定位相关代码并排入处理队列" in body or "已记录并转交维护者评估范围与方案" in body:
        return True
    return False


def _triage(it: dict, q: dict, st: dict) -> dict | None:
    n = it["id"]
    src = item_source(it)
    code = item_code(it)
    slug = item_slug(it)
    ap = it.get("autopilot") or {}
    logf = os.path.join(LOGS, f"{slug}-triage-{time.strftime('%m%d%H%M')}.log")
    live_comments: list[dict] = []
    if src == "github" and ap.get("triaged_at") and ap.get("gate") == "needs_info":
        live = fetch_gh_issue_full(q["repo"], n, logf)
        live_comments = live.get("comments") or []
        prev_cnt = int(ap.get("triaged_comments") or 0)
        new_slice = live_comments[prev_cnt:] if prev_cnt < len(live_comments) else []
        reporter = str((live.get("author") or {}).get("login") or it.get("author") or "")
        meaningful = [c for c in new_slice
                      if not _is_bot_or_auto_comment(c) and _is_reporter_or_trusted(c, reporter, q["repo"])]
        if not meaningful:
            post_event(n, "gh_comments_synced", source="github", comments=len(live_comments))
            log(f"{code} 新增评论无提单人或维护者补充，同步评论水位（{len(live_comments)}），不重复分诊")
            return None
        log(f"{code} 收到 {len(meaningful)} 条补充评论，移除 needs-info 并唤醒复诊")
        if not DRY:
            run(["gh", "issue", "edit", str(n), "-R", q["repo"], "--remove-label", "needs-info"],
                timeout=60, logf=logf)
    log(f"{code} 开始分诊：{it.get('title')}")
    model = ROUTE_NOW["triage"] or TRIAGE_MODEL
    try:
        log("准备材料：原话/Issue 全部评论、截图、仓库近况")
        inbox = prepare_inbox(it, q["repo"], logf)
        with open(os.path.join(inbox, "feedback.json"), encoding="utf-8") as f:
            fb_loaded = json.load(f)
        if src == "github" and not live_comments:
            live_comments = [{"body": c.get("body") or ""} for c in fb_loaded.get("comments") or []]
        log("准备 main 分支只读检出")
        wt = auto_checkout("triage", None, logf)
        log(f"agy 分诊中（{model}）")
        source_label = "GitHub 仓库公开 Issue" if src == "github" else "微信用户群反馈"
        prompt = render("triage.md", repo=q["repo"], code=code, source_label=source_label, inbox=inbox,
                        deny="、".join(q.get("deny_paths") or []))
        res = agy_json(prompt, wt, inbox, model, os.path.join(SRC_DIR, "triage.schema.json"),
                       TRIAGE_TIMEOUT, logf)
        t = res.get("structured_output") or {}
        if not t.get("decision"):
            raise RuntimeError("agy 没给出结构化结论")
    except AuthNeeded as e:
        log(f"{code} 分诊因 agy 未登录暂停（不计失败次数）：{e}")
        notify_auth_needed(st, str(e))
        return None
    except QuotaHit as e:
        log(f"{code} 分诊撞了额度，放回队列（不计失败次数）：{e}")
        hold_pool(st, e.pool)
        return None
    except Exception as e:
        fails[slug] = fails.get(slug, 0) + 1
        save_state(st)
        log(f"{code} 分诊失败（第 {fails[slug]} 次）：{e}")
        if fails[slug] >= 3:
            post_event(n, "triage", source=src,
                       triage={"decision": "propose", "reason": f"自动分诊连续失败：{str(e)[:200]}"},
                       gate="propose", model=model)
        return None
    g, why = gate(t, q.get("deny_paths") or [])
    decided = None
    if g == "propose" and q.get("mode") != "off":
        decided = decide("start", {"feedback": {"source": src, "code": code,
                                                "title": sanitize_untrusted_text(it.get("title") or "", 300),
                                                "detail": sanitize_untrusted_text(it.get("detail") or "", 2000),
                                                "quotes": [sanitize_untrusted_text(strip_names(x), 600) for x in it.get("quotes") or []][-6:],
                                                "count": it.get("count")},
                                   "triage": t, "rules_held_back": why}, logf)
    extra_ev = {}
    if src == "github":
        extra_ev["comments"] = int(fb_loaded.get("total_comments") or it.get("comments") or 0)
        extra_ev["author"] = fb_loaded.get("author") or it.get("author") or ""
    post_event(n, "triage", source=src, triage=t, gate=g, gate_why=why, model=model,
               decided=decided or {}, **extra_ev)
    if src == "github":
        maybe_reply_github_issue(it, t, g, logf, existing_comments=live_comments, decided=decided)
    log(f"{code} 分诊：{t.get('decision')} → {g} {why}")
    zh = {"auto_fix": "直接修", "propose": "先问你", "needs_info": "要补充信息", "reply": "回复就行", "ignore": "不用处理"}
    log(f"结论：{zh.get(g, g)}" + (f"（规则拦下：{'；'.join(why)}）" if why else "") + f"。{t.get('reason', '')[:200]}")
    log("卡片已交给浮汐私聊主人")
    return t


def fallback_followup_verdict(comments: list[dict], reporter: str) -> tuple[str, str]:
    """决策模型不可用时的确定性兜底：先认『还没好』重开，再认原提单人明确确认解决。"""
    for c in reversed(comments):
        txt = sanitize_untrusted_text(c.get("body") or "", 1000)
        who = str((c.get("author") or {}).get("login") or "")
        if GH_BROKEN_RE.search(txt):
            return "reopen", f"@{who} 反馈：{txt[:120]}"
        if GH_RESOLVED_RE.search(txt) and (not reporter or who.lower() == reporter.lower()):
            return "resolved", f"提单人 @{who} 确认已解决"
    return "ignore", "未明确给出复测结论"


def handle_gh_followup(it: dict, q: dict) -> None:
    """跟进带 fixed-in-beta 的 GitHub Issue 新评论（发 beta 时已关闭；旧的可能还开着）：确认修好则致谢（还开着就关），
    反馈未好则移除标签、关着的重新打开，并重开复诊。"""
    n = int(it["id"])
    code = f"GH-{n}"
    logf = os.path.join(LOGS, f"gh-{n}-followup-{time.strftime('%m%d%H%M')}.log")
    live = fetch_gh_issue_full(q["repo"], n, logf)
    if not live:
        return
    all_cmts = live.get("comments") or []
    ap = it.get("autopilot") or {}
    beta_idx = -1
    for idx, c in enumerate(all_cmts):
        if "已在测试版 **" in (c.get("body") or ""):
            beta_idx = idx
    start_idx = beta_idx + 1 if beta_idx >= 0 else max(0, int(ap.get("released_comments") or 1) - 1)
    reporter = str((live.get("author") or {}).get("login") or it.get("author") or "")
    after = [c for c in all_cmts[start_idx:]
             if not _is_bot_or_auto_comment(c) and _is_reporter_or_trusted(c, reporter, q["repo"])]
    if not after:
        post_event(n, "gh_comments_synced", source="github", comments=len(all_cmts))
        return
    material = {
        "issue": n,
        "title": sanitize_untrusted_text(live.get("title") or "", 300),
        "reporter": reporter,
        "released_in": ap.get("released_in") or "",
        "new_comments": [
            {"author": (c.get("author") or {}).get("login") or "", "body": sanitize_untrusted_text(c.get("body") or "", 1200)}
            for c in after[-6:]
        ],
    }
    d = decide("followup", material, logf)
    if d and d.get("verdict") in ("resolved", "reopen", "ignore"):
        verdict, reason = d["verdict"], d.get("reason") or ""
    else:
        verdict, reason = fallback_followup_verdict(after, reporter)
    # 只有提单人本人（或仓库维护者）确认才自动关单，避免路人误关
    owner_login = q["repo"].split("/")[0].lower()
    authors_lower = {str((c.get("author") or {}).get("login") or "").lower() for c in after}
    if verdict == "resolved" and reporter and reporter.lower() not in authors_lower and owner_login not in authors_lower:
        verdict = "ignore"
    closed = str(live.get("state") or "").upper() == "CLOSED"   # 发 beta 时已经关了（2026-12-07 起的规则）
    if verdict == "resolved":
        log(f"{code} 提单人确认测试版修复有效，礼貌回复" + ("" if closed else "并关闭 Issue"))
        if not DRY:
            thanks = ("感谢确认反馈！该修复也会随下个正式版一并发布。后续如有其他问题欢迎随时留言或新开 Issue。" if closed else
                      "感谢确认反馈！既然测试版中问题已经解决，这个 Issue 先关闭了，该修复也会随下个正式版一并发布。后续如有其他问题欢迎随时留言或新开 Issue。")
            run(["gh", "issue", "comment", str(n), "-R", q["repo"], "--body", thanks], timeout=60, logf=logf)
            run(["gh", "issue", "edit", str(n), "-R", q["repo"], "--remove-label", "fixed-in-beta"], timeout=60, logf=logf)
            if not closed:
                run(["gh", "issue", "close", str(n), "-R", q["repo"]], timeout=60, logf=logf)
        post_event(n, "gh_closed_resolved", source="github", comments=len(all_cmts) + 1)
    elif verdict == "reopen":
        log(f"{code} 反馈测试版仍未修好（{reason}），移除 fixed-in-beta" + ("、重新打开 Issue" if closed else "") + "并重开调查")
        if not DRY:
            run(["gh", "issue", "edit", str(n), "-R", q["repo"], "--remove-label", "fixed-in-beta"], timeout=60, logf=logf)
            if closed:
                run(["gh", "issue", "reopen", str(n), "-R", q["repo"]], timeout=60, logf=logf)
                run(["gh", "issue", "comment", str(n), "-R", q["repo"], "--body",
                     "收到，更新后问题还在，这个 Issue 重新打开继续查。"], timeout=60, logf=logf)
        post_event(n, "reopened", source="github", comments=len(all_cmts) + (1 if closed else 0), reason=reason)
    else:
        post_event(n, "gh_comments_synced", source="github", comments=len(all_cmts))


# ---------- 修复 ----------
class Stuck(Exception):
    pass


WRAPUP_EXTRA = (
    "## 紧急收尾提交（重要！不要重跑全量测试）\n\n"
    "当前工作区（`git status`）里**已经包含上一轮写完并通过了单测的全部代码改动**（上一轮只是在最后跑全量门禁时超时，还没执行 `git commit`）。\n"
    "请你：\n"
    "1. 先跑 `git status --short` 和 `git diff --stat` 核对当前工作区里的既有改动，**不要推倒重写**；\n"
    "2. 只做最小快速校验（`pnpm exec tsc --noEmit`、对修改过的 TS/TSX 文件跑 `pnpm exec eslint <修改的文件>`，确认没有留下注释或超行数）；"
    "**严禁运行 `pnpm check`、`pnpm build`、`cargo clippy --all-targets` 或全量 `pnpm test:changed`**（外层守护进程会在你退出后专门跑全套检查）；\n"
    "3. 立即执行 `git add` 并 `git commit`（按上方规则第 5 条写全英文标题、`Verified:`、`Siblings checked:`、中英文 `Release note:` 与 `Refs #{issue}`），提交完立刻结束对话！"
)


def implement_round(it: dict, q: dict, t: dict, wt: str, inbox: str, issue: int, extra: str, logf: str,
                    timeout: int = IMPL_TIMEOUT) -> None:
    note = (it.get("autopilot") or {}).get("note") or "（无）"
    prompt = render("implement.md", repo=q["repo"], code=item_code(it), issue=issue, branch=item_branch(it),
                    inbox=inbox, note=note, deny="、".join(q.get("deny_paths") or []),
                    title_en=t.get("title_en") or "fix: ...", release_note=t.get("release_note") or "…",
                    release_note_en=t.get("release_note_en") or "…", extra=extra)
    try:
        agy_json(prompt, wt, inbox, ROUTE_NOW["impl"] or IMPL_MODEL, None, timeout, logf)
    except (AuthNeeded, QuotaHit):
        raise
    except AgyTimeout as e:
        if auto_commits(wt, logf) > 0:
            log("agy 末尾超时，但已完成本地 git commit，直接衔接外层门禁校验")
            return
        if wt_has_uncommitted(wt, logf) and timeout > WRAPUP_TIMEOUT:
            log("agy 在内部检查阶段超时，检测到工作区已有完整未提交修改，启动 15 分钟快速收尾提交")
            wrap_prompt = render(
                "implement.md", repo=q["repo"], code=item_code(it), issue=issue, branch=item_branch(it),
                inbox=inbox, note=note, deny="、".join(q.get("deny_paths") or []),
                title_en=t.get("title_en") or "fix: ...", release_note=t.get("release_note") or "…",
                release_note_en=t.get("release_note_en") or "…", extra=WRAPUP_EXTRA,
            )
            try:
                agy_json(wrap_prompt, wt, inbox, ROUTE_NOW["impl"] or IMPL_MODEL, None, WRAPUP_TIMEOUT, logf)
                if auto_commits(wt, logf) > 0:
                    return
            except (AuthNeeded, QuotaHit):
                raise
            except Exception as e2:
                raise Stuck(f"{e}；快速收尾提交仍失败：{e2}") from None
        raise Stuck(str(e)) from None
    except RuntimeError as e:
        raise Stuck(str(e)) from None


def auto_commits(wt: str, logf: str) -> int:
    rc, out = as_auto(["git", "rev-list", "--count", "origin/main..HEAD"], cwd=wt, logf=logf)
    return int(out.strip() or 0) if rc == 0 and out.strip().isdigit() else 0


def notes_of(wt: str) -> str:
    rc, out = as_auto(["cat", os.path.join(wt, "AUTOPILOT_NOTES.md")], timeout=30)
    return out.strip()[:600] if rc == 0 else ""


def changed_files_in_wt(wt: str, logf: str, diff_filter: str = "") -> list[str]:
    args = ["git", "diff", "--name-only"]
    if diff_filter:
        args.append(f"--diff-filter={diff_filter}")
    args.append("origin/main...HEAD")
    rc, out = as_auto(args, cwd=wt, logf=logf)
    return [x.strip() for x in out.splitlines() if x.strip()] if rc == 0 else []


REGRESSION_FAIL_RE = re.compile(r"^✗\s+(\S+\.html(?:\?\S+)?)\s+failed", re.M)
KEY_ERR_LINE_RE = re.compile(r"(?:^\s*(?:✗|✖|FAIL\b|Error:|error\[E|error TS))")


def summarize_test_failures(out: str, tail: int = 1800) -> str:
    """保留被大量 ✓ 通过行顶出末尾窗口的 ✗ / FAIL / Error 关键报错行，避免模型看不到具体失败项。"""
    lines = (out or "").splitlines()
    picked: list[str] = []
    take_after = 0
    for ln in lines:
        if KEY_ERR_LINE_RE.search(ln):
            picked.append(ln)
            take_after = 3
        elif take_after > 0:
            picked.append(ln)
            take_after -= 1
        if sum(len(x) + 1 for x in picked) > 1500:
            break
    head = "\n".join(picked).strip()
    end = (out or "")[-tail:].strip()
    if head and head not in end:
        return f"【关键失败项摘要】\n{head}\n\n【末尾日志】\n{end}"
    return end


def extract_only_regression_flakes(out: str) -> list[str]:
    """当 test:changed 里单测/lint/Rust 均通过、仅有少量回归页失败时，提取失败页面列表供 --jobs 1 单跑复核。"""
    if re.search(r"ℹ fail [1-9]|error\[E\d+\]|error TS\d+", out or ""):
        return []
    m_sum = re.search(r"^(\d+) of \d+ regression pages did not pass\.", out or "", re.M)
    pages = list(dict.fromkeys(REGRESSION_FAIL_RE.findall(out or "")))
    if not m_sum or not pages or len(pages) != int(m_sum.group(1)) or len(pages) > 6:
        return []
    return pages


DRY_RUN_PAGE_RE = re.compile(r"^\s*页\s+(\S+)\s*$", re.M)


def pick_targeted_regression_pages(wt: str, files: list[str], logf: str,
                                   max_pages: int = INNER_FAST_MAX_PAGES) -> tuple[list[str], int]:
    """分层极速门禁：当共享 i18n/types 将变更回归放大到百页时，内层轮次优先抽取直接关联的 <=max_pages 个核心页。"""
    rc, out = as_auto(["pnpm", "test:changed", "--dry-run", "--since", "origin/main"], cwd=wt, timeout=120, logf=logf)
    if rc != 0:
        return [], -1
    hits = [h.strip() for h in DRY_RUN_PAGE_RE.findall(out or "") if h.strip()]
    total = len(hits)
    if total <= max_pages:
        return hits, total
    picked: list[str] = []
    for f in files or []:
        if f.startswith("tests/regression/") and not f.startswith("tests/regression/snapshots/") and f.endswith((".tsx", ".ts", ".html")):
            stem = os.path.splitext(os.path.basename(f))[0]
            for h in hits:
                if (h == f"{stem}.html" or h.startswith(f"{stem}.html?")) and h not in picked:
                    picked.append(h)
                    if len(picked) >= max_pages:
                        return picked, total
    feats: list[str] = []
    for f in files or []:
        parts = f.split("/")
        if len(parts) >= 3 and parts[0] == "src" and parts[1] in ("features", "windows"):
            tok = parts[2].lower()
            for cand in (tok, tok.rstrip("s")):
                if len(cand) >= 3 and cand not in feats:
                    feats.append(cand)
    for cand in feats:
        for h in hits:
            if h.startswith(cand) and h not in picked:
                picked.append(h)
                if len(picked) >= max_pages:
                    return picked, total
    return picked, total


def run_regression_with_deflake(wt: str, cmd: list[str], label: str, logf: str) -> tuple[bool, str]:
    rc2, out2 = check_auto(cmd, cwd=wt, timeout=TEST_TIMEOUT, logf=logf, on_line=live_line)
    if rc2 == 0:
        return True, out2
    flake_pages = extract_only_regression_flakes(out2)
    if flake_pages:
        remaining = list(flake_pages)
        last_re_out = out2
        for attempt in (1, 2, 3):
            log(f"检测到 {len(remaining)} 个回归页未通过（{'、'.join(remaining)}），第 {attempt}/3 次 --jobs 1 单跑消抖复核")
            rc_re, out_re = check_auto(
                ["pnpm", "heavy", "--label", "test:regression", "--", "node", "scripts/run-regression.mjs",
                 "--jobs", "1", *remaining],
                cwd=wt, timeout=600, logf=logf, on_line=live_line,
            )
            last_re_out = out_re
            if rc_re == 0:
                remaining = []
                break
            still_bad = list(dict.fromkeys(REGRESSION_FAIL_RE.findall(out_re or "")))
            remaining = still_bad if still_bad else remaining
        if not remaining:
            log("单浏览器三连消抖复核全部通过（已排除帧计时与并发抖动）")
            return True, out2[-1000:] + "\n" + last_re_out
        return False, f"[{label} 回归页连续单跑复核仍未过]\n{summarize_test_failures(last_re_out)}"
    return False, f"[{label} 没过]\n{summarize_test_failures(out2)}"


def _run_rust_clippy_if_needed(wt: str, touched: list[str], logf: str) -> tuple[bool, str]:
    if any(f.startswith("src-tauri/") for f in touched) and not clippy_power_ok():
        log(f"改动涉及 src-tauri/，但电量低于 {CLIPPY_MIN_BATTERY}% 且没插电，这轮跳过 cargo clippy（CI 会再查）")
    if any(f.startswith("src-tauri/") for f in touched) and clippy_power_ok():
        log("改动涉及 src-tauri/，跑 cargo clippy --all-targets -- -D warnings")
        rc3, out3 = check_auto(
            ["pnpm", "heavy", "--label", "autopilot-cargo", "--", "cargo", "clippy", "--all-targets",
             "--manifest-path", "src-tauri/Cargo.toml", "--", "-D", "warnings"],
            cwd=wt, timeout=TEST_TIMEOUT, logf=logf, on_line=live_line,
        )
        if rc3 != 0:
            return False, f"[cargo clippy --all-targets 没过]\n{out3[-3000:]}"
        return True, out3
    return True, ""


def run_inner_gate(wt: str, logf: str) -> tuple[bool, str, bool]:
    """Tier-1 分层极速门禁：跑全量 pnpm check + 核心定向回归页 + cargo clippy；返回 (通过?, 摘要, 是否已跑完全量关联回归)。"""
    log("跑全套静态检查与单测：pnpm check")
    rc1, out1 = check_auto(["pnpm", "check"], cwd=wt, timeout=TEST_TIMEOUT, logf=logf, on_line=live_line)
    if rc1 != 0:
        return False, f"[pnpm check 没过]\n{summarize_test_failures(out1)}", False
    touched = changed_files_in_wt(wt, logf)
    picked, total = pick_targeted_regression_pages(wt, touched, logf)
    if 0 < len(picked) < total:
        log(f"内层极速门禁：关联回归共 {total} 页，本轮先跑核心 {len(picked)} 页（{'、'.join(picked)}），全量留至终审通过后总闸")
        reg_ok, out2 = run_regression_with_deflake(
            wt, ["pnpm", "heavy", "--label", "test:regression", "--", "node", "scripts/run-regression.mjs", *picked],
            "定向核心回归", logf,
        )
        ran_full = False
    else:
        log("跑变更关联测试：pnpm test:changed --since origin/main")
        reg_ok, out2 = run_regression_with_deflake(
            wt, ["pnpm", "test:changed", "--since", "origin/main"], "pnpm test:changed", logf,
        )
        ran_full = True
    if not reg_ok:
        return False, out2, ran_full
    rust_ok, out3 = _run_rust_clippy_if_needed(wt, touched, logf)
    if not rust_ok:
        return False, out3, ran_full
    combined = "\n".join(x for x in (out1[-1200:], out2[-1500:], out3[-800:]) if x).strip()
    return True, combined[-3000:], ran_full


def run_tests(wt: str, logf: str) -> tuple[bool, str]:
    """对齐浮屿全量门禁：先跑 pnpm check，再跑全量 test:changed，碰 Rust 且插电再跑 cargo clippy。"""
    log("跑全套静态检查与单测：pnpm check")
    rc1, out1 = check_auto(["pnpm", "check"], cwd=wt, timeout=TEST_TIMEOUT, logf=logf, on_line=live_line)
    if rc1 != 0:
        return False, f"[pnpm check 没过]\n{summarize_test_failures(out1)}"
    log("跑变更关联测试：pnpm test:changed --since origin/main")
    reg_ok, out2 = run_regression_with_deflake(
        wt, ["pnpm", "test:changed", "--since", "origin/main"], "pnpm test:changed", logf,
    )
    if not reg_ok:
        return False, out2
    touched = changed_files_in_wt(wt, logf)
    rust_ok, out3 = _run_rust_clippy_if_needed(wt, touched, logf)
    if not rust_ok:
        return False, out3
    combined = "\n".join(x for x in (out1[-1200:], out2[-1500:], out3[-800:]) if x).strip()
    return True, combined[-3000:]


def verify_red_check(wt: str, branch: str, t: dict, logf: str) -> tuple[bool, str]:
    """确定性机械物理证伪：修 bug 时必须有测试改动，且新增/修改的 Node 测试单独放到未修 origin/main 上必须失败（红）。"""
    if t.get("kind") != "bug":
        return True, "非 bug 类修复，免机械证伪"
    _, msgs = as_auto(["git", "log", "--format=%B", "origin/main..HEAD"], cwd=wt, logf=logf)
    if re.search(r"^Manual check:", msgs or "", re.M):
        return True, "含 Manual check，免机械证伪"
    active_files = changed_files_in_wt(wt, logf, diff_filter="ACMR")
    all_files = changed_files_in_wt(wt, logf)
    node_tests = [
        f for f in active_files
        if re.match(r"^(?:tests/.+\.test\.mjs|packages/[^/]+/test/.+\.test\.mjs)$", f)
    ]
    test_overlay = [
        f for f in active_files
        if f.startswith("tests/") or re.match(r"^packages/[^/]+/test/", f)
    ]
    _, full_diff = as_auto(["git", "diff", "origin/main...HEAD"], cwd=wt, logf=logf)
    has_other_tests = (
        any(f.startswith("tests/") or f.endswith("tests.rs") or "/tests/" in f for f in all_files)
        or (any(f.endswith(".rs") for f in all_files) and bool(re.search(r"#\[(?:tokio::)?test\]", full_diff or "")))
    )
    if not node_tests and not has_other_tests:
        return False, (
            "物理证伪（Red Check）未通过：这是 bug 修复且未标注 Manual check，但分支没有新增或修改任何自动化测试文件"
            "（如 tests/**/*.test.mjs 或 Rust #[test]）。请补写能复现该故障的回归测试。"
        )
    if not node_tests:
        return True, "包含回归页或 Rust 测试变更"
    rc_h, head_out = as_auto(["git", "rev-parse", "HEAD"], cwd=wt, logf=logf)
    head_sha = head_out.strip()
    if rc_h != 0 or not head_sha:
        return False, "读取当前修复提交 SHA 失败"
    log(f"机械物理证伪（Red Check）：将 {', '.join(node_tests[:3])} 放到 origin/main 验证必红")
    rc_red = 0
    try:
        rc_co, out_co = as_auto(["git", "checkout", "-q", "--detach", "origin/main"], cwd=wt, logf=logf)
        if rc_co != 0:
            return False, f"切回 origin/main 做机械证伪失败：{out_co[-200:]}"
        rc_ov, out_ov = as_auto(["git", "checkout", head_sha, "--", *test_overlay], cwd=wt, logf=logf)
        if rc_ov != 0:
            return False, f"检出测试文件做机械证伪失败：{out_ov[-200:]}"
        rc_red, _ = as_auto(["node", "--test", *node_tests], cwd=wt, timeout=180, logf=logf)
    finally:
        as_auto(["git", "reset", "--hard", "-q"], cwd=wt, logf=logf)
        as_auto(["git", "clean", "-fdq"], cwd=wt, logf=logf)
        as_auto(["git", "checkout", "-q", "-B", branch, head_sha], cwd=wt, logf=logf)
    if rc_red == 0:
        return False, (
            f"机械物理证伪（Red Check）未通过：新增/修改的测试（{'、'.join(node_tests)}）在未应用修复的 origin/main 代码上运行"
            "竟然也全部通过（退出码 0），说明这是未能复现原故障的『假测试』。请重写断言，确保在修改前必红、修改后变绿。"
        )
    log(f"机械物理证伪通过：{len(node_tests)} 个测试文件在 origin/main 复现失败（红），在修复分支通过（绿）")
    return True, f"机械 Red Check 通过（{'、'.join(node_tests[:3])} 红→绿）"


def strip_ai_trailers(branch: str, logf: str) -> bool:
    """确定性清洗 PUSH_CLONE 分支提交里的 AI 署名行（对齐浮屿 .githooks/commit-msg 无署名规范）。"""
    _, all_msgs = git("log", "--format=%B", f"origin/main..{branch}")
    if not AI_TRAILER_RE.search(all_msgs or ""):
        return False
    rc, revs = git("rev-list", "--reverse", f"origin/main..{branch}", logf=logf)
    commits = [x.strip() for x in revs.splitlines() if x.strip()] if rc == 0 else []
    if not commits:
        return False
    remap: dict[str, str] = {}
    for c in commits:
        _, tree = git("rev-parse", f"{c}^{{tree}}")
        _, parents_raw = git("log", "-1", "--format=%P", c)
        _, msg = git("log", "-1", "--format=%B", c)
        clean_msg = AI_TRAILER_RE.sub("", msg or "").rstrip() + "\n"
        p_args: list[str] = []
        for p in parents_raw.split():
            p_args += ["-p", remap.get(p, p)]
        rc_ct, new_sha = run(["git", "commit-tree", tree.strip(), *p_args], cwd=PUSH_CLONE, stdin=clean_msg, logf=logf)
        if rc_ct != 0 or not new_sha.strip():
            return False
        remap[c] = new_sha.strip()
    last_new = remap.get(commits[-1])
    if last_new:
        git("update-ref", f"refs/heads/{branch}", last_new, logf=logf)
        log(f"已清洗分支 {branch} 提交中的 AI 署名行")
        return True
    return False


def _valid_note_line(text: str) -> bool:
    s = (text or "").strip()
    if not s or s in ("…", "...", "-", "无", "none", "N/A"):
        return False
    if len(s) > 240 or UNSAFE_NOTE_RE.search(s):
        return False
    return True


def extract_release_notes(branch: str, t: dict) -> tuple[str, str, str]:
    """从提交说明或分诊结果提取并严格校验中英文 Release note，杜绝合并后阻塞晚 21:00 beta_train。"""
    _, body = git("log", "--reverse", "--format=%B", f"origin/main..{branch}")
    zh_hits = [x.strip() for x in NOTE_ZH_RE.findall(body or "") if x.strip()]
    en_hits = [x.strip() for x in NOTE_EN_RE.findall(body or "") if x.strip()]
    zh = zh_hits[0] if zh_hits else str(t.get("release_note") or "").strip()
    en = en_hits[0] if en_hits else str(t.get("release_note_en") or "").strip()
    if not _valid_note_line(zh):
        return "", "", f"提交说明缺少合法的中文 `Release note: ...` 行（不得为空、不得含链接或 HTML、不超过 240 字，当前：{zh[:80]!r}）"
    if not _valid_note_line(en):
        return "", "", f"提交说明缺少合法的英文 `Release note (en): ...` 行（不得为空、不得含链接或 HTML、不超过 240 字，当前：{en[:80]!r}）"
    return zh, en, ""


def build_squash_commit(it: dict, t: dict, issue: int, pr: int, branch: str,
                        zh_note: str, en_note: str, red_summary: str = "") -> tuple[str, str]:
    """构造显式传给 gh pr merge --squash 的规范标题与正文，100% 保真 Release note 与关联号。"""
    _, raw_titles = git("log", "--reverse", "--format=%s", f"origin/main..{branch}")
    base_title = (raw_titles.splitlines() or [t.get("title_en") or f"fix: {item_code(it)}"])[0].strip()
    base_title = re.sub(r"\s*\(#\d+\)\s*$", "", base_title)[:100]
    subject = f"{base_title} (#{pr})"

    _, all_body = git("log", "--reverse", "--format=%B", f"origin/main..{branch}")
    verified_lines = re.findall(r"^Verified:\s*(.+)$", all_body or "", re.M)
    sibling_lines = re.findall(r"^Siblings checked:\s*(.+)$", all_body or "", re.M)
    manual_lines = re.findall(r"^Manual check:\s*(.+)$", all_body or "", re.M)

    summary = (t.get("summary") or it.get("title") or "").strip()
    root_cause = (t.get("root_cause") or "").strip()
    parts = [p for p in (summary, root_cause) if p]
    meta_lines = []
    if verified_lines or red_summary:
        meta_lines.append("Verified: " + (verified_lines[-1].strip() if verified_lines else red_summary))
    if sibling_lines:
        meta_lines.append("Siblings checked: " + sibling_lines[-1].strip())
    if manual_lines:
        meta_lines.append("Manual check: " + manual_lines[-1].strip())
    if meta_lines:
        parts.append("\n".join(meta_lines))
    trailers = [
        f"Release note: {zh_note}",
        f"Release note (en): {en_note}",
        f"修复 #{issue}",
    ]
    parts.append("\n".join(trailers))
    return subject, "\n\n".join(parts) + "\n"


def save_squash_meta(pr: int, subject: str, body: str) -> None:
    os.makedirs(LOGS, exist_ok=True)
    p = os.path.join(LOGS, f"pr-{pr}-squash.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"subject": subject, "body": body}, f, ensure_ascii=False, indent=1)


def load_squash_meta(pr: int) -> dict:
    try:
        with open(os.path.join(LOGS, f"pr-{pr}-squash.json"), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def verify_clean_main_sync(branch: str, reviewed_sha: str, remote_sha: str, logf: str) -> bool:
    """检查 PR 远端 HEAD 从 reviewed_sha 推进到 remote_sha 是否完全由 updateBehind 合入 origin/main 产生（零额外代码篡改）。"""
    if not branch or not reviewed_sha or not remote_sha:
        return False
    if reviewed_sha == remote_sha:
        return True
    if not os.path.isdir(os.path.join(PUSH_CLONE, ".git")):
        return False
    rc1, _ = git("fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main", logf=logf, timeout=300)
    rc2, _ = git("fetch", "-q", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}", logf=logf, timeout=300)
    if rc1 != 0 or rc2 != 0:
        return False
    if git("merge-base", "--is-ancestor", reviewed_sha, remote_sha, logf=logf)[0] != 0:
        return False
    # 沿第一父链（PR 分支演进线）从 reviewed_sha 到 remote_sha 不得有任何非 merge 提交
    rc_nm, non_merges = git("rev-list", "--first-parent", "--no-merges", f"{reviewed_sha}..{remote_sha}", logf=logf)
    if rc_nm != 0 or non_merges.strip():
        return False
    rc_all, merges_out = git("rev-list", "--first-parent", "--reverse", f"{reviewed_sha}..{remote_sha}", logf=logf)
    merges = [x.strip() for x in merges_out.splitlines() if x.strip()] if rc_all == 0 else []
    if not merges:
        return False
    expected_first_parent = reviewed_sha
    for m_sha in merges:
        _, parents_raw = git("log", "-1", "--format=%P", m_sha, logf=logf)
        parents = parents_raw.split()
        if len(parents) != 2 or parents[0] != expected_first_parent:
            return False
        # 第二父提交必须是 origin/main 的祖先
        if git("merge-base", "--is-ancestor", parents[1], "origin/main", logf=logf)[0] != 0:
            return False
        # 用 git merge-tree --write-tree 验证合并树零夹带（防 Evil Merge）
        rc_mt, mt_out = git("merge-tree", "--write-tree", parents[0], parents[1], logf=logf)
        _, actual_tree = git("rev-parse", f"{m_sha}^{{tree}}", logf=logf)
        if rc_mt != 0 or not actual_tree.strip() or mt_out.strip().splitlines()[0].strip() != actual_tree.strip():
            return False
        expected_first_parent = m_sha
    return expected_first_parent == remote_sha


def fetch_bundle(slug: str, wt: str, branch: str, logf: str) -> None:
    bundle = os.path.join(AUTO_OUT, f"{slug}.bundle")
    rc, out = as_auto(["git", "bundle", "create", bundle, f"origin/main..{branch}"], cwd=wt, logf=logf)
    if rc != 0:
        raise Stuck(f"打包提交失败：{out[-200:]}")
    with PUSH_LOCK:
        if not os.path.isdir(os.path.join(PUSH_CLONE, ".git")):
            rc, out = run(["gh", "repo", "clone", REPO, PUSH_CLONE, "--", "--filter=blob:none"], timeout=1800, logf=logf)
            if rc != 0:
                raise Stuck(f"克隆推送用仓库失败：{out[-200:]}")
        git("fetch", "-q", "origin", "main", logf=logf, timeout=600)
        rc, out = git("fetch", "-q", "--force", bundle, f"+refs/heads/{branch}:refs/heads/{branch}", logf=logf)
        if rc != 0:
            raise Stuck(f"取回提交失败：{out[-200:]}")


def branch_head_sha(branch: str) -> str:
    with PUSH_LOCK:
        rc, out = git("rev-parse", branch)
        return out.strip() if rc == 0 else ""


def is_test_or_doc_path(path: str) -> bool:
    p = (path or "").strip().replace("\\", "/")
    if p.startswith(("tests/", "docs/")) or p.endswith((".md", "tests.rs")) or "/tests/" in p:
        return True
    return bool(re.search(r"\.(?:test|spec)\.[mc]?[jt]sx?$", p))


def prod_diff_stats(branch: str) -> tuple[list[str], int]:
    """仅统计非测试、非文档的业务代码文件与变更行数，避免详尽补测试反而触发自动合并软阻断。"""
    with PUSH_LOCK:
        _, out = git("diff", "--numstat", f"origin/main...{branch}")
    prod_files: list[str] = []
    prod_lines = 0
    for ln in (out or "").splitlines():
        parts = ln.split("\t")
        if len(parts) != 3:
            continue
        add_s, del_s, path = parts
        if is_test_or_doc_path(path):
            continue
        prod_files.append(path)
        if add_s.isdigit():
            prod_lines += int(add_s)
        if del_s.isdigit():
            prod_lines += int(del_s)
    return prod_files, prod_lines


def diff_facts(branch: str) -> tuple[list[str], int, str]:
    with PUSH_LOCK:
        _, names = git("diff", "--name-only", f"origin/main...{branch}")
        _, stat = git("diff", "--shortstat", f"origin/main...{branch}")
        nums = [int(x) for x in re.findall(r"(\d+) (?:insertion|deletion)", stat)]
        _, diff = git("diff", f"origin/main...{branch}")
        _, msgs = git("log", "--format=%B%n----", f"origin/main..{branch}")
    return [x for x in names.splitlines() if x.strip()], sum(nums), msgs + "\n\n" + diff


def claude_json(prompt: str, body: str, schema_file: str, logf: str, timeout: int = 900) -> dict | None:
    """Claude 无工具、不连 MCP，只读标准输入里的文字给结构化结论：审查和决策都用它，最坏只是结论错，做不了事。"""
    d = os.path.join(WORK, "review")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(SRC_DIR, schema_file), encoding="utf-8") as f:
        schema = f.read()
    args = ["claude", "-p", prompt, "--tools", "", "--strict-mcp-config", "--disable-slash-commands",
            "--no-session-persistence", "--output-format", "json", "--json-schema", schema]
    if REVIEW_MODEL:
        args += ["--model", REVIEW_MODEL]
    rc, out = run(args, cwd=d, stdin=body, timeout=timeout, logf=logf)
    start = out.find("{")
    try:
        res = json.loads(out[start:]) if start >= 0 else {}
    except ValueError:
        res = {}
    v = res.get("structured_output")
    if not v and isinstance(res.get("result"), str):
        m = re.search(r"\{.*\}", res["result"], re.S)
        try:
            v = json.loads(m.group(0)) if m else None
        except ValueError:
            v = None
    return v if isinstance(v, dict) else None


APPROVAL_SOURCES = ("owner_command", "decision_agent", "silence_auto_go", "auto_fix_rule")


def approval_of(ap: dict) -> tuple[bool, str]:
    """主人 /做、静默自动开工、决策 agent 判 go、规则自动修，四种都算正式批准。认 bridge 批准时记下的 approved_by：
    go 一开工就清了，解冲突、修 CI 时拿 go 判断就成了没批（12-07 FB-60 #1578 解完冲突复审拿到 go=false、
    approval_source=pending，判成「越权开工」退回，其实主人 13:33、13:57 都 /做 60 了）。
    老条目没记来源的按留下的痕迹推；主人后来 /别做 的算没批。和 bridge autopilot.approval_source 同一套规则。"""
    if ap.get("rejected"):
        return False, "rejected"
    src = ap.get("approved_by") or ""
    if src not in APPROVAL_SOURCES:
        if ap.get("decided_go"):
            src = "decision_agent"
        elif ap.get("auto_go"):
            src = "silence_auto_go"
        elif ap.get("go") or ap.get("owner_override_kind") == "go":
            src = "owner_command"
        elif ap.get("gate") == "auto_fix":
            src = "auto_fix_rule"
        else:
            src = "pending"
    return src != "pending", src


def review(it: dict, t: dict, tests: str, diff: str, logf: str, enrichment: str = "") -> dict:
    ap = it.get("autopilot") or {}
    is_approved, ap_src = approval_of(ap)
    approval = {
        "gate": ap.get("gate") or "",
        "go": is_approved,
        "approval_source": ap_src,
        "decided_by_agent": ap_src == "decision_agent",
        "approved_scope_or_note": ap.get("note") or ("按分诊推荐方案执行" if is_approved else ""),
        "decided_reason": (ap.get("decided_reason") or "") if ap.get("stage") != "pr" else "",
    }
    extra_sec = f"\n\n{enrichment}" if enrichment else ""
    meta_json = json.dumps(
        {"title": it.get("title"), "detail": it.get("detail"), "triage": t, "approval": approval},
        ensure_ascii=False,
    )
    body = (f"# 反馈、分诊与开工拍板\n{meta_json}"
            f"\n\n# 自测\n{tests[-1500:]}{extra_sec}\n\n# 提交说明与 diff\n{diff[:140000]}")
    v = claude_json(render("review.md", repo=REPO), body, "review.schema.json", logf)
    if not v or v.get("verdict") not in ("approve", "request_changes", "reject"):
        raise Stuck("交叉审查没给出结论")
    return v


ALLOWED = {
    "start": ("go", "skip", "hold"),
    "merge": ("merge", "hold"),
    "ci": ("rerun", "fix", "give_up"),
    "followup": ("resolved", "reopen", "ignore"),
    "yank": ("yank", "keep"),
}


def decide(kind: str, material: dict, logf: str) -> dict | None:
    """决策 agent（替主人拍板）：start 要不要开工、merge 要不要合、ci 重跑还是改代码。失败返回 None，退回原来的规则。"""
    log(f"决策 agent 判断：{kind}")
    v = claude_json(render("decide.md", repo=REPO, kind=kind), json.dumps(material, ensure_ascii=False)[:120000],
                    "decide.schema.json", logf, timeout=600)
    if not v or v.get("verdict") not in ALLOWED[kind]:
        log(f"决策 agent 没给出有效结论（{kind}），按原规则走")
        return None
    log(f"决策：{v['verdict']}。{v.get('reason', '')}" + (f" 方案：{v['choice']}" if v.get("choice") else ""))
    return v


def merge_blockers(q: dict, it: dict, files: list[str], lines: int, text: str, rv: dict,
                   prod_files: list[str] | None = None, prod_lines: int | None = None) -> tuple[list[str], list[str]]:
    """自动合并的条件。返回 (硬条件不满足的理由, 软条件不满足的理由)：硬的谁也不能越过；
    软的（不是规则放行的、业务代码改动偏大、要真机确认）交给决策 agent 拍板。"""
    hard, soft = [], []
    if q.get("mode") not in ("merge", "beta"):
        hard.append("当前模式不自动合并")
    if rv.get("suspicious") or rv.get("verdict") != "approve":
        hard.append("交叉审查没有干净通过")
    cooled = [m for m in (q.get("cooled_modules") or []) if any(f.startswith(m) for f in files)]
    if cooled:
        hard.append("触及 7 天冷却冻结模块 " + "、".join(cooled[:3]))
    if (it.get("autopilot") or {}).get("gate") != "auto_fix":
        soft.append("不是规则直接放行的那类")
    p_files = prod_files if prod_files is not None else [f for f in files if not is_test_or_doc_path(f)]
    p_lines = prod_lines if prod_lines is not None else lines
    if p_lines > AUTO_MERGE_LINES or len(p_files) > AUTO_MERGE_FILES:
        soft.append(f"业务代码改动 {len(p_files)} 个文件 {p_lines} 行，超过自动合并上限")
    if re.search(r"^Manual check:", text, re.M):
        soft.append("提交里写了要真机确认")
    return hard, soft


def auto_merge_blocked(n: int, src: str, rearm: bool = True) -> str:
    """修 CI、解冲突、开 PR 都要跑好一阵，中间主人可能 /别做、/别合，别的会话也可能拦了合并：
    开自动合并前按 bridge 现在的状态再看一眼，不用开工时拿到的旧状态。返回拦下的理由，空串 = 可以开。
    rearm=True 是重开（之前开过）：还得 bridge 上记着开着、没被拦；首次开 PR 只看有没有 /别做。"""
    path = f"/autopilot/github/{n}" if src == "github" else f"/feedback/{n}"
    try:
        ap = (api("GET", path).get("item") or {}).get("autopilot") or {}
    except Exception as e:
        return f"读不到 bridge 上的最新状态（{str(e)[:80]}）"
    if ap.get("rejected"):
        return "主人回了 /别做"
    if rearm and (ap.get("merge_hold") or ap.get("disable_auto_merge") or not ap.get("auto_merge")):
        return "合并现在拦着（/别合 或合并保持）"
    return ""


def enable_auto_merge(pr: int, logf: str, head_sha: str = "", branch: str = "",
                      item_info: dict | None = None) -> tuple[str, str]:
    """转正式并开 GitHub 自动合并（CI 全过才合，不用 --admin）；支持识别 updateBehind 主干同步并显式注入 Squash Release note。
    返回 (错误信息, 最终锁定的 head_sha)。"""
    rc_v, out_v = run(["gh", "pr", "view", str(pr), "-R", REPO, "--json", "isDraft,headRefOid,headRefName"],
                      timeout=60, logf=logf)
    if rc_v == 0:
        try:
            pv = json.loads(out_v or "{}")
        except ValueError:
            pv = {}
        remote_sha = pv.get("headRefOid") or ""
        branch = branch or pv.get("headRefName") or ""
        if head_sha and remote_sha and remote_sha != head_sha:
            if verify_clean_main_sync(branch, head_sha, remote_sha, logf):
                log(f"PR #{pr} 检测到 updateBehind 纯主干同步（{head_sha[:8]} → {remote_sha[:8]}），安全刷新 reviewed_sha")
                head_sha = remote_sha
                if item_info:
                    post_event(item_info["id"], "sha_refreshed", source=item_info["source"], reviewed_sha=remote_sha)
            else:
                return f"PR #{pr} 远端提交已变（审查 {head_sha[:8]} ≠ 远端 {remote_sha[:8]}）且非纯主干同步，拒绝自动合并", head_sha
    rc, out = run(["gh", "pr", "ready", str(pr), "-R", REPO], timeout=120, logf=logf)
    if rc != 0 and "already" not in out.lower():
        return f"转正式失败：{out.strip()[-150:]}", head_sha
    args = ["gh", "pr", "merge", str(pr), "-R", REPO, "--auto", "--squash"]
    sq = load_squash_meta(pr)
    if sq.get("subject"):
        args += ["--subject", sq["subject"]]
    if sq.get("body"):
        sq_file = os.path.join(LOGS, f"pr-{pr}-squash-body.md")
        with open(sq_file, "w", encoding="utf-8") as f:
            f.write(sq["body"])
        args += ["--body-file", sq_file]
    if head_sha:
        args += ["--match-head-commit", head_sha]
    rc, out = run(args, timeout=120, logf=logf)
    return ("" if rc == 0 else f"开自动合并失败：{out.strip()[-150:]}"), head_sha


BAD_CHECKS = ("FAILURE", "TIMED_OUT", "STARTUP_FAILURE")


def watch_prs(q: dict) -> None:
    """跟进自动驾驶开的 PR：合上了、被关了、/别合 撤回自动合并、updateBehind 刷新 SHA、CI 没过。"""
    for w in q.get("watch") or []:
        src = "github" if w.get("source") == "github" else "feedback"
        code = f"GH-{w['id']}" if src == "github" else f"FB-{w['id']}"
        slug = f"gh-{w['id']}" if src == "github" else f"fb-{w['id']}"
        mlog = os.path.join(LOGS, f"{slug}-merge.log")
        rc, out = run(["gh", "pr", "view", str(w["pr"]), "-R", REPO, "--json",
                       "state,mergeable,mergeCommit,headRefOid,headRefName,autoMergeRequest,statusCheckRollup"],
                      timeout=60)
        if rc != 0:
            continue
        try:
            d = json.loads(out)
        except ValueError:
            continue
        if d.get("state") == "MERGED":
            post_event(w["id"], "merged", source=src, sha=(d.get("mergeCommit") or {}).get("oid", ""))
            log(f"{code} 的 PR #{w['pr']} 已合并")
            continue
        if d.get("state") == "CLOSED":
            post_event(w["id"], "closed", source=src)
            log(f"{code} 的 PR #{w['pr']} 被关了")
            continue
        if w.get("disable_auto_merge"):
            rc_dis, _ = run(["gh", "pr", "merge", str(w["pr"]), "-R", REPO, "--disable-auto"], timeout=60, logf=mlog)
            if rc_dis == 0 or not d.get("autoMergeRequest"):
                post_event(w["id"], "auto_merge_off", source=src)
                log(f"{code} 的 PR #{w['pr']} 已按 /别合 关闭 GitHub 自动合并")
            continue
        if w.get("merge_hold") and not w.get("merge_go") and d.get("autoMergeRequest"):
            # 合并拦着，GitHub 上却开着自动合并（比如修 CI 那一轮拿旧状态重开了）：关掉，免得 CI 一过就合
            rc_dis, _ = run(["gh", "pr", "merge", str(w["pr"]), "-R", REPO, "--disable-auto"], timeout=60, logf=mlog)
            if rc_dis == 0:
                post_event(w["id"], "auto_merge_off", source=src)
                log(f"{code} 的 PR #{w['pr']} 合并拦着却开着 GitHub 自动合并，已关掉")
            continue
        if d.get("mergeable") == "CONFLICTING" and not w.get("conflict_pending"):
            post_event(w["id"], "conflict_detected", source=src)
            log(f"{code} 的 PR #{w['pr']} 与最新 main 产生冲突（CONFLICTING）")
            continue
        remote_sha = d.get("headRefOid") or ""
        rev_sha = w.get("reviewed_sha") or ""
        branch = d.get("headRefName") or f"autopilot/{slug}"
        if rev_sha and remote_sha and remote_sha != rev_sha:
            if verify_clean_main_sync(branch, rev_sha, remote_sha, mlog):
                log(f"{code} 的 PR #{w['pr']} 检测到 updateBehind 主干同步（{rev_sha[:8]} → {remote_sha[:8]}），更新 reviewed_sha")
                rev_sha = remote_sha
                post_event(w["id"], "sha_refreshed", source=src, reviewed_sha=remote_sha)
                if w.get("auto_merge") and not w.get("merge_hold") and not d.get("autoMergeRequest"):
                    err, _ = enable_auto_merge(w["pr"], mlog, head_sha=rev_sha, branch=branch)
                    if err:
                        log(f"{code} 主干同步后重挂自动合并失败：{err}")
        if w.get("merge_go") and not w.get("auto_merge"):
            log(f"{code} 的 PR #{w['pr']} 通知后没等到回复，开自动合并（CI 全过才合）")
            err, rev_sha = enable_auto_merge(
                w["pr"], mlog, head_sha=rev_sha, branch=branch, item_info={"id": w["id"], "source": src}
            )
            if err:
                post_event(w["id"], "auto_merge_failed", source=src, error=err)
            else:
                post_event(w["id"], "auto_merge_on", source=src)
        elif not w.get("ci_failed"):
            checks = d.get("statusCheckRollup") or []
            pending = [c for c in checks if (c.get("status") or "COMPLETED").upper() != "COMPLETED"
                       or (c.get("state") or "").upper() == "PENDING"]
            bad = [c.get("name") or c.get("context") or "?" for c in checks
                   if (c.get("conclusion") or c.get("state") or "").upper() in BAD_CHECKS]
            if bad and not pending:   # 全跑完再报：重跑要整个 run 结束，决策 agent 也要看到全部失败
                post_event(w["id"], "ci_failed", source=src, checks="、".join(bad[:5]))
                log(f"{code} 的 PR #{w['pr']} CI 没过：{bad}")


def failed_jobs(pr: int) -> list[dict]:
    rc, out = run(["gh", "pr", "view", str(pr), "-R", REPO, "--json", "statusCheckRollup"], timeout=60)
    if rc != 0:
        return []
    jobs = []
    for c in (json.loads(out or "{}").get("statusCheckRollup") or []):
        if (c.get("conclusion") or c.get("state") or "").upper() not in BAD_CHECKS:
            continue
        url = c.get("detailsUrl") or c.get("targetUrl") or ""
        run_id = re.search(r"/runs/(\d+)", url)
        job_id = re.search(r"/job/(\d+)", url)
        jobs.append({"name": c.get("name") or c.get("context") or "?", "run": run_id.group(1) if run_id else "",
                     "job": job_id.group(1) if job_id else ""})
    return jobs


def job_log(job: str, lines: int = 120) -> str:
    if not job:
        return "（没有日志地址）"
    rc, out = run(["gh", "api", f"repos/{REPO}/actions/jobs/{job}/logs"], timeout=120)
    if rc != 0:
        return f"（取日志失败：{out.strip()[-150:]}）"
    text = [re.sub(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ", "", x) for x in out.splitlines()]
    text = [x for x in text if x.strip() and not x.startswith(("##[group]", "##[endgroup]"))]
    return "\n".join(text[-lines:])


def ci_fix(it: dict, q: dict, st: dict) -> None:
    code = item_code(it)
    slug = item_slug(it)
    with_live(f"浮汐自动驾驶 · 修 CI {code}：{it.get('title', '')}", f"{slug}-ci", slug, _ci_fix, it, q, st)


def _ci_fix(it: dict, q: dict, st: dict) -> None:
    n = it["id"]
    src = item_source(it)
    code = item_code(it)
    slug = item_slug(it)
    ap = it.get("autopilot") or {}
    pr, branch = ap.get("pr"), item_branch(it)
    logf = os.path.join(LOGS, f"{slug}-ci-{time.strftime('%m%d%H%M')}.log")
    jobs = failed_jobs(pr)
    try:
        post_event(n, "ci_fix_start", source=src)
    except ClaimConflict as e:
        log(f"{code} 修 CI 让路：{e}")
        return
    if not jobs:
        post_event(n, "ci_rerun", source=src, reason="现在没有失败的检查了（可能已经有人重跑过）")
        return
    logs = {j["name"]: job_log(j["job"]) for j in jobs[:4]}
    log(f"PR #{pr} 没过的检查：{'、'.join(logs)}")
    t = ap.get("triage") or {}
    d = decide("ci", {"pr": pr, "round": int(ap.get("ci_rounds") or 0) + 1, "max_rounds": 2,
                      "feedback": it.get("title"), "triage_summary": t.get("summary"), "planned_files": t.get("files"),
                      "failed_checks": logs}, logf)
    verdict = (d or {}).get("verdict") or ("rerun" if not ap.get("ci_rounds") else "give_up")
    reason = (d or {}).get("reason") or "决策 agent 没给结论，按默认处理"
    try:
        if verdict == "rerun":
            runs = sorted({j["run"] for j in jobs if j["run"]})
            errs = []
            for r in runs:
                rc, out = run(["gh", "run", "rerun", r, "-R", REPO, "--failed"], timeout=120, logf=logf)
                if rc != 0:
                    errs.append(out.strip()[-150:])
            if errs:
                raise Stuck("重跑失败：" + "；".join(errs))
            post_event(n, "ci_rerun", source=src, reason=f"重跑 {'、'.join(logs)}：{reason}")
        elif verdict == "fix":
            reviewed_sha = repair_ci(it, q, t, branch, logs, d, logf)
            if ap.get("auto_merge") and not ap.get("disable_auto_merge"):
                held = auto_merge_blocked(n, src)
                if held:
                    log(f"{code} 修完 CI 不重开自动合并：{held}")
                else:
                    enable_auto_merge(pr, logf, head_sha=reviewed_sha, branch=branch, item_info={"id": n, "source": src})
            post_event(n, "ci_fix_pushed", source=src, reason=reason, reviewed_sha=reviewed_sha)
        else:
            post_event(n, "ci_gave_up", source=src, reason=reason)
    except ClaimConflict as e:
        log(f"{code} 修 CI 中途归属变更，停止推送：{e}")
    except AuthNeeded as e:
        log(f"{code} 修 CI 因 agy 未登录暂停并保留重试资格：{e}")
        post_event(n, "auth_hold", source=src, reason=str(e))
        notify_auth_needed(st, str(e))
    except QuotaHit as e:
        log(f"{code} 修 CI 撞了额度，排队并保留重试资格：{e}")
        post_event(n, "quota_hold", source=src, reason=str(e))
        hold_pool(st, e.pool)
    except Stuck as e:
        log(f"{code} 修 CI 没成：{e}")
        post_event(n, "ci_gave_up", source=src, reason=str(e))
    except Exception as e:
        log(f"{code} 修 CI 出错：{e}")
        post_event(n, "ci_gave_up", source=src, reason=f"自动驾驶出错：{str(e)[:300]}")


def repair_ci(it: dict, q: dict, t: dict, branch: str, logs: dict, d: dict | None, logf: str) -> str:
    n = it["id"]
    src = item_source(it)
    slug = item_slug(it)
    issue = n if src == "github" else ((it.get("autopilot") or {}).get("issue") or it.get("issue") or 0)
    ensure_keychain(logf)
    inbox = prepare_inbox(it, q["repo"], logf)
    with open(os.path.join(inbox, "triage.json"), "w", encoding="utf-8") as f:
        json.dump(t, f, ensure_ascii=False, indent=1)
    os.chmod(os.path.join(inbox, "triage.json"), 0o644)
    log(f"接着 GitHub 上的 {branch} 修")
    wt = auto_checkout(slug, branch, logf, from_remote=True)
    rc, out = as_auto(["pnpm", "install", "--frozen-lockfile", "--prefer-offline"], cwd=wt, timeout=1800, logf=logf,
                      on_line=live_line)
    if rc != 0:
        raise Stuck(f"pnpm install 失败：{out[-200:]}")
    _, before = as_auto(["git", "rev-parse", "HEAD"], cwd=wt)
    extra = ("## 这次是修 PR 的 CI：已有的修改都在当前分支上，只修 CI 报的问题\n\n"
             + (f"决策 agent 的判断：{d.get('reason')}\n\n" if d else "")
             + "".join(f"### {name}\n```\n{text[-3000:]}\n```\n" for name, text in logs.items())
             + "\n提交信息写 `fix(ci): ...`，正文说明修了什么；**不要**再写 Release note 行（第一个提交已经写过）。"
             + "这台机器是 macOS，Windows 专属的失败没法在本地复现，就按日志推断改。")
    log(f"agy 按 CI 日志修（{ROUTE_NOW['impl'] or IMPL_MODEL}）")
    implement_round(it, q, t, wt, inbox, issue, extra, logf)
    rc, new = as_auto(["git", "rev-list", "--count", f"{before.strip()}..HEAD"], cwd=wt, logf=logf)
    if rc != 0 or not new.strip().isdigit() or int(new.strip()) == 0:
        raise Stuck(notes_of(wt) or "agent 没有提交新的修改")
    log("跑全套本地门禁：pnpm check + pnpm test:changed")
    tests_ok, tests = run_tests(wt, logf)
    if not tests_ok:
        raise Stuck("修完 CI 后本地门禁没过")
    fetch_bundle(slug, wt, branch, logf)
    strip_ai_trailers(branch, logf)
    files, lines, _ = diff_facts(branch)
    bad = hits_deny(files, q.get("deny_paths") or [])
    if bad:
        raise Stuck("改到了禁区：" + "、".join(bad[:5]))
    _, inc_diff = git("log", "-p", f"{before.strip()}..{branch}")
    ci_note = (
        "# 本次为 PR 增量修 CI 审查（基线提交此前已通过审查）\n"
        "请仅针对下方增量 `fix(ci)` 提交审查：确认其精准修复了 CI 报错、未破坏既有逻辑且无安全风险；"
        "不要因基线 PR 的既有历史设计或增量提交未重复写 Release note 而拦截。"
    )
    log(f"交叉审查：Claude 读增量修 CI diff（基线 {before.strip()[:8]} 之后）")
    rv = review(it, t, tests, inc_diff or "", logf, enrichment=ci_note)
    log(f"审查结论：{rv.get('verdict')}，{rv.get('summary')}")
    if rv.get("suspicious") or rv["verdict"] != "approve":
        raise Stuck(f"修 CI 后交叉审查没通过：{rv.get('summary')}")
    reviewed_sha = branch_head_sha(branch)
    lost = ownership_lost(n, src)
    if lost:
        raise ClaimConflict(lost)
    rc, out = git("push", "-q", "origin", f"{branch}:{branch}", logf=logf, timeout=600)
    if rc != 0:
        raise Stuck(f"推送失败（分支可能被别人改过）：{out[-200:]}")
    log(f"已推到 {branch}（{reviewed_sha[:8]}），CI 会重跑")
    return reviewed_sha


def rebase_conflict(it: dict, q: dict, st: dict) -> None:
    code = item_code(it)
    slug = item_slug(it)
    with_live(f"浮汐自动驾驶 · 解冲突 {code}：{it.get('title', '')}", f"{slug}-rebase", slug, _rebase_conflict, it, q, st)


def _rebase_conflict(it: dict, q: dict, st: dict) -> None:
    import visual_diff
    n = it["id"]
    src = item_source(it)
    code = item_code(it)
    slug = item_slug(it)
    ap = it.get("autopilot") or {}
    pr, branch = int(ap.get("pr") or 0), item_branch(it)
    t = ap.get("triage") or {}
    issue = n if src == "github" else int(ap.get("issue") or it.get("issue") or 0)
    logf = os.path.join(LOGS, f"{slug}-rebase-{time.strftime('%m%d%H%M')}.log")
    try:
        post_event(n, "rebase_start", source=src)
        ensure_keychain(logf)
        inbox = prepare_inbox(it, q["repo"], logf)
        with open(os.path.join(inbox, "triage.json"), "w", encoding="utf-8") as f:
            json.dump(t, f, ensure_ascii=False, indent=1)
        os.chmod(os.path.join(inbox, "triage.json"), 0o644)
        wt = auto_checkout(slug, branch, logf, from_remote=True)
        rc_i, out_i = as_auto(["pnpm", "install", "--frozen-lockfile", "--prefer-offline"], cwd=wt, timeout=1800,
                              logf=logf, on_line=live_line)
        if rc_i != 0:
            raise Stuck(f"pnpm install 失败：{out_i[-200:]}")
        log(f"在沙盒中对 {branch} 执行 git rebase origin/main")
        rc_rb, _ = as_auto(["git", "rebase", "origin/main"], cwd=wt, timeout=180, logf=logf)
        if rc_rb != 0:
            log("存在代码冲突，唤醒 agy 按原方案消解冲突")
            prompt = render("rebase.md", repo=q["repo"], code=code, issue=issue, branch=branch,
                            inbox=inbox, deny="、".join(q.get("deny_paths") or []))
            agy_json(prompt, wt, inbox, ROUTE_NOW["impl"] or IMPL_MODEL, None, IMPL_TIMEOUT, logf)
        # 确认 rebase 已彻底完成且基于最新 origin/main
        if as_auto(["test", "-d", ".git/rebase-merge"], cwd=wt)[0] == 0 or as_auto(["test", "-d", ".git/rebase-apply"], cwd=wt)[0] == 0:
            as_auto(["git", "rebase", "--abort"], cwd=wt, logf=logf)
            raise Stuck(notes_of(wt) or "agent 未完成 rebase 消解")
        if as_auto(["git", "merge-base", "--is-ancestor", "origin/main", "HEAD"], cwd=wt, logf=logf)[0] != 0:
            raise Stuck(notes_of(wt) or "消解后分支仍未包含最新 origin/main")
        tests_ok, tests = run_tests(wt, logf)
        if not tests_ok:
            raise Stuck("消解冲突后本地门禁未通过")
        red_ok, red_msg = verify_red_check(wt, branch, t, logf)
        if not red_ok:
            raise Stuck(red_msg)
        fetch_bundle(slug, wt, branch, logf)
        strip_ai_trailers(branch, logf)
        zh_note, en_note, note_err = extract_release_notes(branch, t)
        if note_err:
            raise Stuck(note_err)
        files, lines, diff = diff_facts(branch)
        bad = hits_deny(files, q.get("deny_paths") or [])
        if bad:
            raise Stuck("消解冲突碰到了禁区：" + "、".join(bad[:5]))
        enrichment = visual_diff.build_review_enrichment(sys.modules[__name__], diff, "", logf)
        rv = review(it, t, f"{tests}\n{red_msg}".strip(), diff, logf, enrichment=enrichment)
        if rv.get("suspicious") or rv["verdict"] != "approve":
            raise Stuck(f"消解冲突后交叉审查未通过：{rv.get('summary')}")
        reviewed_sha = branch_head_sha(branch)
        lost = ownership_lost(n, src)
        if lost:
            raise ClaimConflict(lost)
        rc_p, out_p = git("push", "-q", "--force-with-lease", "origin", f"{branch}:{branch}", logf=logf, timeout=600)
        if rc_p != 0:
            raise Stuck(f"推送 Rebase 后分支失败：{out_p[-200:]}")
        if pr > 0:
            sq_subj, sq_body = build_squash_commit(it, t, issue, pr, branch, zh_note, en_note, red_msg)
            save_squash_meta(pr, sq_subj, sq_body)
            if ap.get("auto_merge") and not ap.get("disable_auto_merge"):
                held = auto_merge_blocked(n, src)
                if held:
                    log(f"{code} 解完冲突不重开自动合并：{held}")
                else:
                    enable_auto_merge(pr, logf, head_sha=reviewed_sha, branch=branch)
        post_event(n, "rebased", source=src, reviewed_sha=reviewed_sha)
    except ClaimConflict as e:
        log(f"{code} 解冲突让路：{e}")
    except AuthNeeded as e:
        log(f"{code} 解冲突因 agy 未登录暂停并保留重试资格：{e}")
        post_event(n, "auth_hold", source=src, reason=str(e))
        notify_auth_needed(st, str(e))
    except QuotaHit as e:
        log(f"{code} 解冲突撞了额度，排队并保留重试资格：{e}")
        post_event(n, "quota_hold", source=src, reason=str(e))
        hold_pool(st, e.pool)
    except Stuck as e:
        log(f"{code} 解冲突没成：{e}")
        post_event(n, "rebase_gave_up", source=src, reason=str(e))
    except Exception as e:
        log(f"{code} 解冲突出错：{e}")
        post_event(n, "rebase_gave_up", source=src, reason=f"自动驾驶出错：{str(e)[:300]}")


def pr_body(it: dict, t: dict, issue: int, tests_ok: bool, rv: dict, files: list[str], lines: int,
            reviewed_sha: str = "", red_summary: str = "", visual_url: str = "", visual_page: str = "") -> str:
    plan = "\n".join(f"- {p}" for p in t.get("plan") or [])
    probs = "\n".join(f"- {p}" for p in rv.get("problems") or []) or "- 无"
    src = item_source(it)
    # 用「修复 #N」而不是英文 Fixes #N：fuyu.py 照常关联修复版本，同时不会在 beta 尚未发布前提前关掉 issue，
    # 等 beta 发布并核对安装包齐备后再评论版本号、保持 open 等用户确认（借鉴 Magpie 实践）。
    link_line = (f"修复 #{issue}（GitHub Issue）" if src == "github" else f"修复 #{issue}（群反馈 FB-{it['id']}）")
    sha_line = f"- 审查对应提交：`{reviewed_sha[:12]}`\n" if reviewed_sha else ""
    red_line = f"- 物理证伪（Red Check）：{red_summary}\n" if red_summary else ""
    vis_sec = (
        f"\n## 视觉对比（左：修改前 main ｜ 右：本分支 · `{visual_page or '回归页'}`）\n\n"
        f"![Before vs After]({visual_url})\n"
    ) if visual_url else ""
    return (f"## 改了什么\n\n{t.get('summary') or it.get('title')}\n\n{t.get('root_cause') or ''}\n\n{plan}\n"
            f"{vis_sec}\n"
            f"## 关联\n\n{link_line}\n\n"
            f"## 自动驾驶\n\n本 PR 由浮汐反馈自动驾驶生成：分诊 `{(it.get('autopilot') or {}).get('model') or TRIAGE_MODEL}`，"
            f"实现 `{ROUTE_NOW['impl'] or IMPL_MODEL}`（agy 沙盒、隔离用户），"
            f"交叉审查 Claude（无工具）。\n\n"
            f"{sha_line}"
            f"- 本地门禁 `pnpm check` + `pnpm test:changed --since origin/main`：{'通过' if tests_ok else '未通过'}\n"
            f"{red_line}"
            f"- 交叉审查：{rv.get('verdict')}，{rv.get('summary')}\n- 改动：{len(files)} 个文件，{lines} 行\n\n"
            f"审查意见：\n{probs}\n")


def with_live_note(it: dict) -> dict:
    """先批后分诊的（12-07 FB-71、FB-72 主人在分诊出来前就 /做 了）：bridge 收到分诊才按路线补上开工说明，
    领活时拿到的是旧的，开工前按 bridge 现在的说明和批准来源更新一下；读不到就照旧。"""
    n = it["id"]
    path = f"/autopilot/github/{n}" if item_source(it) == "github" else f"/feedback/{n}"
    try:
        live = (api("GET", path).get("item") or {}).get("autopilot") or {}
    except Exception:
        return it
    ap = dict(it.get("autopilot") or {})
    for k in ("note", "approved_by", "approved_at"):
        if live.get(k):
            ap[k] = live[k]
    return {**it, "autopilot": ap}


INFLIGHT = os.path.join(WORK, "inflight.json")


def _inflight(update=None) -> dict:
    """正在修的条目 {"feedback:70": 开工时间}：守护进程被重装、重启打断时，下次启动凭它马上放回队列。"""
    with STATE_LOCK:
        try:
            with open(INFLIGHT, encoding="utf-8") as f:
                cur = json.load(f)
        except (OSError, ValueError):
            cur = {}
        if update is not None:
            update(cur)
            os.makedirs(WORK, exist_ok=True)
            tmp = INFLIGHT + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cur, f)
            os.replace(tmp, INFLIGHT)
        return cur


def requeue_interrupted() -> bool:
    """上一个守护进程开了工没做完就被停掉（重装、重启、断电）：这些条目在 bridge 上还是「在修」，
    要等 3 小时才算断了重新领。启动时把它们放回队列（12-07 19:06 重装打断了刚开工的 FB-65、FB-70）。
    返回是否处理完（bridge 连不上就留着，下一轮再试；只试一次，不像 api_retry 那样卡住主循环 5 分钟）。"""
    done, left = [], []
    for key in list(_inflight()):
        src, _, num = key.partition(":")
        path = f"/autopilot/github/{num}" if src == "github" else f"/feedback/{num}/autopilot"
        try:
            api("POST", path, {"event": "interrupted"})
            log(f"{'GH' if src == 'github' else 'FB'}-{num} 上次开工被打断，放回队列")
            done.append(key)
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500:
                log(f"被打断的 {key} 在 bridge 上对不上（{e.code}），不再放回")
                done.append(key)
            else:
                log(f"把被打断的 {key} 放回队列失败，下一轮再试：{e}")
                left.append(key)
        except Exception as e:
            log(f"把被打断的 {key} 放回队列失败，下一轮再试：{e}")
            left.append(key)
    if done:
        _inflight(lambda cur: [cur.pop(k, None) for k in done])
    return not left


def work(it: dict, q: dict, st: dict) -> None:
    code = item_code(it)
    slug = item_slug(it)
    key = f"{item_source(it)}:{it['id']}"
    _inflight(lambda cur: cur.__setitem__(key, time.time()))
    try:
        with_live(f"浮汐自动驾驶 · 修复 {code}：{it.get('title', '')}", f"{slug}-fix", slug, _work, it, q, st)
    finally:
        _inflight(lambda cur: cur.pop(key, None))


def _work(it: dict, q: dict, st: dict) -> None:
    n = it["id"]
    src = item_source(it)
    code = item_code(it)
    slug = item_slug(it)
    branch = item_branch(it)
    logf = os.path.join(LOGS, f"{slug}-fix-{time.strftime('%m%d%H%M')}.log")
    t = (it.get("autopilot") or {}).get("triage") or {}
    if not t.get("plan"):
        t = triage(it, q, st) or {}
        if not t:
            return
        it = with_live_note(it)
    log(f"{code} 开工 → {branch}")
    try:
        post_event(n, "start", source=src, branch=branch)
        if src == "github":
            issue = n
        else:
            issue = it.get("issue") or (0 if DRY else api("POST", f"/feedback/{n}/issue", {}).get("issue"))
            if not issue and not DRY:
                raise Stuck("开 issue 失败")
            post_event(n, "issue", source=src, issue=issue)
        inbox = prepare_inbox(it, q["repo"], logf)
        with open(os.path.join(inbox, "triage.json"), "w", encoding="utf-8") as f:
            json.dump(t, f, ensure_ascii=False, indent=1)
        os.chmod(os.path.join(inbox, "triage.json"), 0o644)
        ensure_keychain(logf)
        log(f"issue #{issue}，准备工作区 {branch}")
        # PR 被关了再 /做 是要重做：不复用工作区里上一版的提交（解冲突后留在那里的就是被关掉的那份实现）
        wt = auto_checkout(slug, branch, logf, allow_resume=not (it.get("autopilot") or {}).get("fresh_start"))
        log("装依赖（pnpm install）")
        rc, out = as_auto(["pnpm", "install", "--frozen-lockfile", "--prefer-offline"], cwd=wt, timeout=1800, logf=logf,
                          on_line=live_line)
        if rc != 0:
            raise Stuck(f"pnpm install 失败：{out[-200:]}")
        import visual_diff
        extra, rv, tests_ok, tests, red_summary = "", {}, False, "", ""
        zh_note, en_note = "", ""
        vis_png, vis_page = "", ""
        files, lines, diff = [], 0, ""
        prev_rev_sha = ""
        prev_problems: list[str] = []
        t_work0 = time.monotonic()
        code_sec = gate_sec = visual_sec = review_sec = 0.0
        rounds_used = 0
        resumed_committed = auto_commits(wt, logf) > 0 and not wt_has_uncommitted(wt, logf)
        resumed_uncommitted = auto_commits(wt, logf) == 0 and wt_has_uncommitted(wt, logf)
        if resumed_uncommitted:
            extra = WRAPUP_EXTRA
        start_rnd = 0 if resumed_committed else 1
        for rnd in range(start_rnd, MAX_IMPL_ROUNDS + 1):
            lost = ownership_lost(n, src)
            if lost:
                log(f"{code} 中途归属已变更（{lost}），自动驾驶停止本次修复，不再继续写代码或开 PR")
                return
            if rnd == 0:
                log("第 0 轮（不占修复配额）：复用工作区已有的本地提交，直接进入外层门禁校验")
            else:
                rounds_used = rnd
                round_to = WRAPUP_TIMEOUT if (rnd == 1 and resumed_uncommitted) else IMPL_TIMEOUT
                log(f"第 {rnd}/{MAX_IMPL_ROUNDS} 轮：agy {'快速收尾提交' if (rnd == 1 and resumed_uncommitted) else '写代码'}（{ROUTE_NOW['impl'] or IMPL_MODEL}）")
                t_c0 = time.monotonic()
                implement_round(it, q, t, wt, inbox, issue, extra, logf, timeout=round_to)
                code_sec += time.monotonic() - t_c0
            if not auto_commits(wt, logf):
                raise Stuck(notes_of(wt) or "agent 没有提交任何修改，也没留说明")
            log("跑内层分层门禁：pnpm check + 核心关联回归")
            t_g0 = time.monotonic()
            tests_ok, tests, ran_full_reg = run_inner_gate(wt, logf)
            gate_sec += time.monotonic() - t_g0
            log("内层门禁" + ("通过" if tests_ok else "没过"))
            if not tests_ok:
                if rnd < MAX_IMPL_ROUNDS:
                    extra = f"## 上一轮的本地门禁没过，先修好并提交\n\n```\n{tests[-3000:]}\n```"
                    continue
                raise Stuck(f"{MAX_IMPL_ROUNDS} 轮后本地门禁（pnpm check / test:changed）仍未通过")
            red_ok, red_msg = verify_red_check(wt, branch, t, logf)
            if not red_ok:
                log(red_msg)
                if rnd < MAX_IMPL_ROUNDS:
                    extra = f"## 机械物理证伪（Red Check）未通过，必须修正\n\n{red_msg}"
                    continue
                raise Stuck(red_msg)
            red_summary = red_msg
            fetch_bundle(slug, wt, branch, logf)
            with PUSH_LOCK:
                strip_ai_trailers(branch, logf)
            zh_note, en_note, note_err = extract_release_notes(branch, t)
            if note_err:
                log(note_err)
                if rnd < MAX_IMPL_ROUNDS:
                    extra = f"## 提交说明格式不合规，请修正后再提交\n\n- {note_err}"
                    continue
                raise Stuck(note_err)
            files, lines, diff = diff_facts(branch)
            bad = hits_deny(files, q.get("deny_paths") or [])
            if bad:
                raise Stuck("改到了禁区：" + "、".join(bad[:5]))
            ap_meta = it.get("autopilot") or {}
            is_owner_or_large = bool(
                t.get("effort") == "L"
                or (ap_meta.get("gate") != "auto_fix" and not ap_meta.get("decided_go"))
            )
            max_lines = OWNER_MAX_DIFF_LINES if is_owner_or_large else MAX_DIFF_LINES
            if lines > max_lines:
                if rnd < MAX_IMPL_ROUNDS:
                    extra = f"## 改动行数超限（当前 {lines} 行，上限 {max_lines} 行），请精简无关或冗余改动后再提交"
                    continue
                raise Stuck(f"改动 {lines} 行，超过 {max_lines} 行上限")
            t_v0 = time.monotonic()
            vis_png, vis_page = visual_diff.generate_before_after(sys.modules[__name__], slug, wt, branch, files, logf)
            visual_sec += time.monotonic() - t_v0
            enrichment = visual_diff.build_review_enrichment(sys.modules[__name__], diff, vis_page, logf)
            cur_head_sha = branch_head_sha(branch)
            if prev_rev_sha and prev_problems and prev_rev_sha != cur_head_sha:
                with PUSH_LOCK:
                    _, round_inc = git("diff", f"{prev_rev_sha}..{branch}")
                mem_sec = (
                    f"# 多轮收敛复审记忆（上一轮提交 `{prev_rev_sha[:8]}` → 本轮 `{cur_head_sha[:8]}`）\n"
                    "上一轮审查指出的待修问题清单：\n"
                    + "\n".join(f"- {p}" for p in prev_problems)
                    + f"\n\n本轮针对上述问题的增量改动（`{prev_rev_sha[:8]}..{cur_head_sha[:8]}`）：\n```diff\n"
                    + (round_inc or "")[:30000]
                    + "\n```"
                )
                enrichment = (f"{enrichment}\n\n{mem_sec}" if enrichment else mem_sec)
            log(f"交叉审查：Claude 读 diff 与契约/调用链证据（{len(files)} 个文件，{lines} 行）")
            t_r0 = time.monotonic()
            rv = review(it, t, f"{tests}\n{red_summary}".strip(), diff, logf, enrichment=enrichment)
            review_sec += time.monotonic() - t_r0
            log(f"审查结论：{rv.get('verdict')}，{rv.get('summary')}")
            if rv.get("suspicious"):
                raise Stuck(f"交叉审查拦截可疑改动：{rv.get('summary')}")
            if rv["verdict"] in ("request_changes", "reject") and rnd < MAX_IMPL_ROUNDS:
                prev_rev_sha = cur_head_sha
                prev_problems = list(rv.get("problems") or [])
                probs = "\n".join(f"- {p}" for p in prev_problems)
                extra = (
                    f"## 交叉审查未通过（{rv['verdict']}：{rv.get('summary') or ''}），请逐条彻底修复后再提交\n\n"
                    f"{probs}"
                ).strip()
                continue
            if rv.get("verdict") == "approve" and not ran_full_reg:
                log("审查已通过，推 PR 前执行全量回归总闸：pnpm test:changed --since origin/main")
                t_fg = time.monotonic()
                full_ok, full_out = run_regression_with_deflake(
                    wt, ["pnpm", "test:changed", "--since", "origin/main"], "pnpm test:changed", logf,
                )
                gate_sec += time.monotonic() - t_fg
                if not full_ok:
                    log("终审后全量回归总闸未通过")
                    if rnd < MAX_IMPL_ROUNDS:
                        prev_rev_sha = cur_head_sha
                        prev_problems = ["修复终审后全量回归总闸暴露的跨模块测试失败"]
                        extra = f"## 终审后全量回归（pnpm test:changed）未通过，请修复后再提交\n\n```\n{full_out[-3000:]}\n```"
                        continue
                    raise Stuck("终审后全量回归（pnpm test:changed）仍未通过")
            break
        if rv.get("verdict") != "approve":
            raise Stuck(f"{MAX_IMPL_ROUNDS} 轮后审查仍要求修改：{rv.get('summary')}")
        reviewed_sha = branch_head_sha(branch)
        vis_url, vis_b64 = visual_diff.upload_visual_asset(sys.modules[__name__], slug, vis_png) if vis_png else ("", "")
        if DRY:
            log(f"（演练）到此为止：分支 {branch}（{reviewed_sha[:8]}）在 {PUSH_CLONE}，{len(files)} 个文件 {lines} 行，{red_summary}，没推送、没开 PR")
            return
        lost = ownership_lost(n, src)
        if lost:
            log(f"{code} 开 PR 前复核发现归属已变更（{lost}），放弃推送与开 PR，避免重复 PR")
            return
        log("推分支、开 draft PR")
        with PUSH_LOCK:
            rc, out = git("push", "-q", "-f", "origin", f"{branch}:{branch}", logf=logf, timeout=600)
            if rc != 0:
                raise Stuck(f"推送失败：{out[-200:]}")
            _, title = git("log", "--reverse", "--format=%s", f"origin/main..{branch}")
        title = (title.splitlines() or [t.get("title_en") or f"fix: {code}"])[0][:120]
        bodyf = os.path.join(LOGS, f"{slug}-pr.md")
        with open(bodyf, "w", encoding="utf-8") as f:
            f.write(pr_body(it, t, issue, tests_ok, rv, files, lines, reviewed_sha=reviewed_sha,
                            red_summary=red_summary, visual_url=vis_url, visual_page=vis_page))
        run(["gh", "label", "create", "autopilot", "-R", REPO, "--color", "5319e7",
             "--description", "浮汐反馈自动驾驶生成"], timeout=60)
        pr_args = ["gh", "pr", "create", "-R", REPO, "--draft", "--base", "main", "--head", branch,
                   "--title", title, "--body-file", bodyf, "--label", "autopilot"]
        if src == "feedback":
            pr_args += ["--label", "from-wechat"]
        rc, out = run(pr_args, timeout=120, logf=logf)
        m = re.search(r"/pull/(\d+)", out)
        if rc != 0 or not m:
            raise Stuck(f"开 PR 失败：{out[-200:]}")
        pr = int(m.group(1))
        url = out.strip().splitlines()[-1]
        sq_subj, sq_body = build_squash_commit(it, t, issue, pr, branch, zh_note, en_note, red_summary)
        save_squash_meta(pr, sq_subj, sq_body)
        prod_files, prod_lines = prod_diff_stats(branch)
        hard, soft = merge_blockers(q, it, files, lines, diff, rv, prod_files=prod_files, prod_lines=prod_lines)
        why = hard + soft
        dm = None
        if not hard and soft:
            dm = decide("merge", {"feedback": {"source": src, "code": code,
                                               "title": sanitize_untrusted_text(it.get("title") or "", 300),
                                               "detail": sanitize_untrusted_text(it.get("detail") or "", 2000)},
                                  "triage": t,
                                  "review": rv, "tests": "通过" if tests_ok else "未通过", "files": files,
                                  "lines": lines, "prod_files": len(prod_files), "prod_lines": prod_lines,
                                  "why_not_automatic": soft, "commits_and_diff": diff[:60000]}, logf)
            if dm and dm["verdict"] == "merge":
                why = []
        if not why:
            held = auto_merge_blocked(n, src, rearm=False)
            if held:
                why = [held]
        if not why:
            log(f"满足自动合并条件：转正式并开 GitHub 自动合并（匹配 {reviewed_sha[:8]}，显式注入 Release note，CI 全过才合）")
            err, reviewed_sha = enable_auto_merge(
                pr, logf, head_sha=reviewed_sha, branch=branch, item_info={"id": n, "source": src}
            )
            if err:
                why = [err]
        if why:
            log("不自动合并：" + "；".join(why))
        metrics = {
            "total_sec": int(time.monotonic() - t_work0),
            "code_sec": int(code_sec),
            "gate_sec": int(gate_sec),
            "visual_sec": int(visual_sec),
            "review_sec": int(review_sec),
            "rounds": int(rounds_used),
            "prod_lines": int(prod_lines),
        }
        post_event(n, "pr", source=src, pr=pr, url=url, reviewed_sha=reviewed_sha,
                   visual_url=vis_url, visual_base64=vis_b64 if vis_b64 else "",
                   review=f"{rv['verdict']}，{rv.get('summary')}",
                   tests="通过" if tests_ok else "未通过", auto_merge=not why, why_manual="；".join(why),
                   decided_merge=(dm or {}).get("verdict", ""), decided_reason=(dm or {}).get("reason", ""),
                   metrics=metrics)
        log(f"{code} → PR #{m.group(1)}")
    except ClaimConflict as e:
        log(f"{code} 认领冲突，自动驾驶放弃本次开工：{e}")
    except AuthNeeded as e:
        log(f"{code} 因 agy 未登录暂停并放回待修队列：{e}")
        post_event(n, "auth_hold", source=src, reason=str(e))
        notify_auth_needed(st, str(e))
    except QuotaHit as e:
        log(f"{code} 撞了额度，放回待修队列（不计失败次数）：{e}")
        post_event(n, "quota_hold", source=src, reason=str(e))
        hold_pool(st, e.pool)
    except Stuck as e:
        msg = str(e)
        hard_stop = msg.startswith(("改到了禁区", "交叉审查拦截可疑改动")) or bool(notes_of(os.path.join(AUTO_WT, slug)))
        cur_retries = int((it.get("autopilot") or {}).get("auto_retries") or 0)
        if not hard_stop and cur_retries < MAX_AUTO_RETRIES:
            log(f"{code} 本周期未收敛（{msg[:120]}），静默排入自动重跑（第 {cur_retries + 1}/{MAX_AUTO_RETRIES} 次，不打扰主人）")
            post_event(n, "retry_hold", source=src, reason=msg[:300])
        else:
            log(f"{code} 没修成：{e}")
            post_event(n, "stuck", source=src, reason=msg)
    except Exception as e:
        msg = f"自动驾驶出错：{str(e)[:300]}"
        cur_retries = int((it.get("autopilot") or {}).get("auto_retries") or 0)
        if cur_retries < MAX_AUTO_RETRIES:
            log(f"{code} 遇临时异常（{msg[:120]}），静默排入自动重跑（第 {cur_retries + 1}/{MAX_AUTO_RETRIES} 次，不打扰主人）")
            post_event(n, "retry_hold", source=src, reason=msg)
        else:
            log(f"{code} 出错：{e}")
            post_event(n, "stuck", source=src, reason=msg)


# ---------- beta 车次、紧急撤回、正式版毕业与凌晨夜审 ----------
BETA_FOLLOW_EVERY = 600   # 「beta 由别处发」时多久看一次有没有新版本
_BETA_FOLLOW_AT = 0.0


def beta(q: dict, dry: bool = False, force: bool = False) -> None:
    import beta_train
    title = "浮汐自动驾驶 · " + ("演练 beta 车次" if dry else "自动 beta 车次")
    with_live(title, "beta", "beta", beta_train.run_train, sys.modules[__name__], q, dry, force)


def beta_follow(q: dict, dry: bool = False) -> None:
    import beta_train
    try:
        beta_train.follow_external(sys.modules[__name__], q, dry)
    except Exception as e:
        log(f"跟进别处发的 beta 出错，下一轮再看：{e}")


def yank(req: dict, dry: bool = False) -> None:
    import beta_train
    with_live(f"浮汐自动驾驶 · 撤回测试版 {req.get('bad_tag', '')} → {req.get('good_tag', '')}",
              "yank", "beta", beta_train.yank_beta, sys.modules[__name__], req, dry)


def graduate(req: dict, dry: bool = False) -> None:
    import beta_train
    beta_train.graduate_stable_issues(sys.modules[__name__], req, dry=dry)


def nightly_run(q: dict, dry: bool = False) -> None:
    import nightly
    with_live("浮汐自动驾驶 · 凌晨自进化夜审（LESSONS.md + IMPOSSIBLE.md）",
              "nightly", "nightly", nightly.run_nightly, sys.modules[__name__], q, dry)


# ---------- 快慢双车道并发池与循环 ----------
REPO = "TixXin/Fuyu"


def item_lane(it: dict) -> str:
    effort = (((it.get("autopilot") or {}).get("triage") or {}).get("effort") or "").upper()
    return "heavy" if effort == "L" else "fast"


class LanePool:
    """快慢双车道隔离执行器：
    - fast 车道专跑 S/M 级日常修复与小优化，绝不被 L 级巨石任务阻塞；
    - heavy 车道承载 L 级复杂特性（若无 L 级积压且队列有多条 S/M，也可协助分担第 2 条）；
    - aux 车道承载分诊、CI 修复、Rebase、Beta 发车与凌晨夜审，保持主轮询每 60s 实时响应 watch_prs。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._lanes: dict[str, tuple[threading.Thread, str]] = {}

    def reap(self) -> None:
        with self._lock:
            dead = [k for k, (th, _) in self._lanes.items() if not th.is_alive()]
            for k in dead:
                self._lanes.pop(k, None)

    def is_busy(self, lane: str) -> bool:
        self.reap()
        with self._lock:
            return lane in self._lanes

    def is_slug_active(self, slug: str) -> bool:
        self.reap()
        with self._lock:
            return any(s == slug for _, s in self._lanes.values())

    def active_count(self) -> int:
        self.reap()
        with self._lock:
            return len(self._lanes)

    def dispatch(self, lane: str, slug: str, fn, *args) -> bool:
        self.reap()
        with self._lock:
            if lane in self._lanes or any(s == slug for _, s in self._lanes.values()):
                return False

            def _runner():
                try:
                    fn(*args)
                except Exception as e:
                    log(f"[{lane}车道:{slug}] 异常：{e}")

            th = threading.Thread(target=_runner, name=f"lane-{lane}-{slug}", daemon=False)
            self._lanes[lane] = (th, slug)
            th.start()
            return True


LANE_POOL = LanePool()


def idle_patrol() -> None:
    """闲时主动研发巡航：队列连续空闲且模型额度充裕时，尝试用最新工具链重拾 1 条历史挂起项。"""
    import nightly
    with_live("浮汐自动驾驶 · 闲时主动研发巡航", "idle-patrol", "idle",
              nightly.retry_impossible, sys.modules[__name__], 1, False)
    try:
        api_retry("POST", "/autopilot/idle_patrol", {"ok": True})
    except Exception:
        pass


def select_dual_lane_work(candidates: list[dict], fast_busy: bool, heavy_busy: bool) -> list[tuple[str, dict]]:
    """按快慢车道挑选本轮可并发派发的任务列表 [(lane, item), ...]。"""
    fast_items = [x for x in candidates if item_lane(x) == "fast"]
    heavy_items = [x for x in candidates if item_lane(x) == "heavy"]
    picked: list[tuple[str, dict]] = []
    used_slugs: set[str] = set()
    if not fast_busy and fast_items:
        it0 = fast_items[0]
        picked.append(("fast", it0))
        used_slugs.add(item_slug(it0))
    if not heavy_busy:
        if heavy_items:
            picked.append(("heavy", heavy_items[0]))
        else:
            rem_fast = [x for x in fast_items if item_slug(x) not in used_slugs]
            if rem_fast:
                picked.append(("heavy", rem_fast[0]))
    return picked


def orca_tick(q: dict, st: dict, async_lanes: bool = False) -> None:
    """「交给 Orca」的条目：交出去（开 issue、起 Orca 工作区和 agent），等 PR 出来接回审查、合并（见 orca_route.py）。"""
    import orca_route
    me = sys.modules[__name__]
    if DRY:
        return
    for it in (q.get("orca") or {}).get("handoff") or []:
        if not LANE_POOL.is_slug_active(item_slug(it)):
            orca_route.handoff(me, it, q)
    for it, pr in orca_route.ready(me, q, st):
        if not async_lanes:
            orca_route.adopt(me, it, pr, q, st)
        elif not LANE_POOL.is_busy("aux") and not LANE_POOL.is_slug_active(item_slug(it)):
            LANE_POOL.dispatch("aux", item_slug(it), orca_route.adopt, me, it, pr, q, st)


def orca_intake_tick(async_lanes: bool = False) -> None:
    """群反馈 5 分钟无新增说明后，唤起 Mac 本机 Orca 专属 agy Chat 会话查聊天记录、看图并建/更新 issue（见 orca_intake.py）。"""
    import orca_intake
    me = sys.modules[__name__]
    if DRY or LANE_POOL.is_slug_active("orca-intake"):
        return
    if not async_lanes:
        orca_intake.tick(me)
        return
    if not LANE_POOL.is_busy("aux"):
        LANE_POOL.dispatch("aux", "orca-intake", orca_intake.tick, me)


def tick(st: dict, async_lanes: bool = False) -> None:
    global REPO, REMOTE_CHECKS
    LANE_POOL.reap()
    q = api("GET", "/autopilot")
    REPO = q.get("repo") or REPO
    REMOTE_CHECKS = bool(q.get("checks_remote"))
    if q.get("yank_due"):
        yank(q["yank_due"])
        return
    if q.get("graduate_due"):
        graduate(q["graduate_due"])
    if q.get("watch"):
        watch_prs(q)
    if q.get("gh_followup") and q["mode"] != "off":
        for fu in q["gh_followup"]:
            handle_gh_followup(fu, q)
    global _BETA_FOLLOW_AT
    if q.get("beta_follow") and time.time() - _BETA_FOLLOW_AT >= BETA_FOLLOW_EVERY:
        _BETA_FOLLOW_AT = time.time()
        if async_lanes:
            if not LANE_POOL.is_busy("aux"):
                LANE_POOL.dispatch("aux", "beta-follow", beta_follow, q)
        else:
            beta_follow(q)
    orca = q.get("orca") or {}
    if q.get("mode") != "off" and (orca.get("handoff") or orca.get("watch")):
        try:
            orca_tick(q, st, async_lanes)
        except Exception as e:
            log(f"交给 Orca 这一段出错：{e}")
    try:
        orca_intake_tick(async_lanes)
    except Exception as e:
        log(f"Orca 群反馈自动建单检查出错：{e}")
    if q.get("beta_due"):
        b_force = bool(q.get("beta_force"))
        if async_lanes:
            if LANE_POOL.active_count() == 0:
                LANE_POOL.dispatch("aux", "beta", beta, q, False, b_force)
        else:
            beta(q, force=b_force)
        return
    if q.get("nightly_due"):
        if async_lanes:
            if not LANE_POOL.is_busy("aux"):
                LANE_POOL.dispatch("aux", "nightly", nightly_run, q)
        else:
            nightly_run(q)
        return
    has_idle_due = bool(q.get("idle_due"))
    if q["mode"] == "off" or not (q["triage"] or q["work"] or has_idle_due):
        return
    pools, auth_err = agy_pools()
    if pools is None:
        log(f"{AUTO_USER} 下 agy usage 失败（没登录？跑 status 自检）")
        if auth_err:
            notify_auth_needed(st)
        return
    if st.get("auth_alert_at"):
        st.pop("auth_alert_at", None)
        save_state(st)
    LAST_POOLS.clear()
    LAST_POOLS.update(pools)
    holds = live_holds(st)
    for lane in ROUTE_NOW:
        ROUTE_NOW[lane] = pick_model(lane, pools, holds)
    pct = int((pools.get(pool_of(IMPL_ROUTE[0])) or {}).get("pct") or 0)
    ample = pct >= AMPLE_PCT
    report_quota(st, pools, holds, ample)
    if not ROUTE_NOW["triage"] and not ROUTE_NOW["impl"]:
        brief = "，".join(f"{POOL_ZH.get(p, p)} {v['pct']}%" for p, v in pools.items())
        log(f"agy 额度都不够（{brief}），排队等额度")
        return
    if q["triage"] and ROUTE_NOW["triage"]:
        t0 = q["triage"][0]
        slug = f"triage-{item_slug(t0)}"
        if async_lanes:
            if not LANE_POOL.is_busy("aux") and not LANE_POOL.is_slug_active(slug):
                LANE_POOL.dispatch("aux", slug, triage, t0, q, st)
        else:
            triage(t0, q, st)
            return
    if not ROUTE_NOW["impl"]:   # 实现额度不够：修 CI、解冲突、新开工都排队
        return
    rebases = [
        x for x in q["work"]
        if (x.get("autopilot") or {}).get("stage") == "pr"
        and ((x.get("autopilot") or {}).get("rebase_due") or (x.get("autopilot") or {}).get("rebasing"))
        and not LANE_POOL.is_slug_active(item_slug(x))
    ]
    if rebases:   # 自动解冲突不占每天的新开工名额
        if async_lanes:
            if not LANE_POOL.is_busy("aux"):
                LANE_POOL.dispatch("aux", item_slug(rebases[0]), rebase_conflict, rebases[0], q, st)
        else:
            rebase_conflict(rebases[0], q, st)
            return
    ci = [
        x for x in q["work"]
        if (x.get("autopilot") or {}).get("stage") == "pr"
        and not LANE_POOL.is_slug_active(item_slug(x))
    ]
    if ci:   # 修 CI 不占每天的开工名额
        if async_lanes:
            if not LANE_POOL.is_busy("aux"):
                LANE_POOL.dispatch("aux", item_slug(ci[0]), ci_fix, ci[0], q, st)
        else:
            ci_fix(ci[0], q, st)
            return
    fresh_work = [
        x for x in q["work"]
        if (x.get("autopilot") or {}).get("stage") != "pr"
        and not LANE_POOL.is_slug_active(item_slug(x))
    ]
    if not fresh_work:
        if has_idle_due and pct >= 50 and on_ac_power() and LANE_POOL.active_count() == 0:
            if async_lanes:
                LANE_POOL.dispatch("aux", "idle-patrol", idle_patrol)
            else:
                idle_patrol()
        return
    manual_go = [
        x for x in fresh_work
        if (x.get("autopilot") or {}).get("go") and not (x.get("autopilot") or {}).get("decided_go")
    ]
    auto_go = [x for x in fresh_work if x not in manual_go]
    cap = int((q.get("daily_cap_ample") if ample else 0) or q.get("daily_cap") or 0)   # 额度充足时放宽
    rem_cap = max(0, cap - int(q.get("started_today") or 0))
    eligible = manual_go + auto_go[:rem_cap]
    if not eligible:
        return
    if not on_ac_power():
        log("没接电源，修复先等等")
        return
    if not async_lanes:
        work(eligible[0], q, st)
        return
    dispatches = select_dual_lane_work(eligible, LANE_POOL.is_busy("fast"), LANE_POOL.is_busy("heavy"))
    for lane_name, target_it in dispatches:
        if LANE_POOL.dispatch(lane_name, item_slug(target_it), work, target_it, q, st):
            log(f"派发 {item_code(target_it)} 进入 [{lane_name}] 车道并行执行")


def main_loop(once: bool = False) -> None:
    os.makedirs(LOGS, exist_ok=True)
    lock = open(os.path.join(WORK, "autopilot.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("已有一个 autopilot 在跑")
        return
    if not TOKEN:
        log(f"{AGENT_ENV} 里没有 FUXI_API_TOKEN")
        return
    reap_live_windows()
    log(f"启动：{BASE}，隔离用户 {AUTO_USER}，分诊 {' → '.join(TRIAGE_ROUTE)}，实现 {' → '.join(IMPL_ROUTE)}")
    requeued = False
    while True:
        if not requeued and not DRY:
            requeued = requeue_interrupted()
        st = load_state()
        try:
            tick(st, async_lanes=not once)
        except Exception as e:
            log(f"本轮出错：{e}")
        if once:
            return
        time.sleep(POLL_SEC)


def fetch_target(raw: str) -> dict:
    s = (raw or "").strip()
    m_gh = re.fullmatch(r"(?:#|gh-?|issue-?)(\d+)", s, re.I)
    if m_gh:
        num = int(m_gh.group(1))
        try:
            return api("GET", f"/autopilot/github/{num}")["item"]
        except Exception:
            live = fetch_gh_issue_full(REPO, num, os.path.join(LOGS, f"gh-{num}-fetch.log"))
            if not live:
                raise RuntimeError(f"仓库和缓存里都找不到 issue #{num}") from None
            return {
                "source": "github", "id": num, "code": f"GH-{num}", "issue": num,
                "title": live.get("title") or f"Issue #{num}", "detail": live.get("body") or "",
                "author": (live.get("author") or {}).get("login") or "",
                "html_url": live.get("url") or "", "labels": [lb.get("name") for lb in live.get("labels") or []],
                "status": "new", "count": 1, "quotes": [], "media": [], "autopilot": {},
            }
    n = int(re.sub(r"\D", "", s))
    return api("GET", f"/feedback/{n}")["item"] | {"source": "feedback"}


def triage_now(raw: str) -> None:
    global REPO
    q = api("GET", "/autopilot")
    REPO = q.get("repo") or REPO
    triage(fetch_target(raw), q, load_state())


def status() -> None:
    print("bridge:", end=" ")
    try:
        q = api("GET", "/autopilot", timeout=8)
        print(f"模式 {q['mode']}，待分诊 {len(q['triage'])}，待修 {len(q['work'])}，今天开工 {q['started_today']}/{q['daily_cap']}")
    except Exception as e:
        print(f"连不上 {BASE}（{e}）")
    rc, out = run(["id", AUTO_USER], timeout=10)
    print(f"隔离用户：{out.strip() if rc == 0 else '不存在，先 sudo scripts/autopilot/setup-user.sh'}")
    if rc == 0:
        if "(staff)" in out:
            print("⚠️ 隔离用户在 staff 组里，能读到你主目录下 staff 可读的文件")
        ok, _ = as_auto(["true"], timeout=10)
        if ok != 0:
            print("❌ 不能免密 sudo -u 到隔离用户（/etc/sudoers.d/fuxi-autopilot）")
        else:
            rc2, _ = as_auto(["ls", HOME], timeout=10)
            print("隔离检查：" + ("✅ 读不到你的主目录" if rc2 != 0 else "❌ 隔离用户能读你的主目录！"))
            ensure_keychain()
            rc2, out2 = as_auto(["agy", "usage"], timeout=60)
            print("agy：" + (out2.strip() if rc2 == 0 else f"不可用（{out2.strip()[-200:]}）"))
            if rc2 == 0:
                pools = parse_usage(out2)
                holds = {p: t for p, t in (load_state().get("quota_hold") or {}).items() if float(t) > time.time()}
                print(f"路由：分诊 {pick_model('triage', pools, holds) or '排队'}（{' → '.join(TRIAGE_ROUTE)}），"
                      f"实现 {pick_model('impl', pools, holds) or '排队'}（{' → '.join(IMPL_ROUTE)}）")
    print("launchd：" + ("运行中" if run(["launchctl", "list", "com.fuxi.autopilot"], timeout=10)[0] == 0 else "未安装"))


def install() -> None:
    dst = os.path.join(WORK, "bin")
    shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(SRC_DIR, dst)
    os.makedirs(LOGS, exist_ok=True)
    py = "/opt/homebrew/bin/python3" if os.path.exists("/opt/homebrew/bin/python3") else "/usr/bin/python3"
    os.makedirs(os.path.dirname(PLIST), exist_ok=True)
    with open(PLIST, "w", encoding="utf-8") as f:
        f.write(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.fuxi.autopilot</string>
  <key>ProgramArguments</key><array><string>{py}</string><string>{dst}/fuxi-autopilot.py</string><string>run</string></array>
  <key>ProcessType</key><string>Interactive</string>
  <key>LegacyTimers</key><true/>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>{LOGS}/autopilot.log</string>
  <key>StandardErrorPath</key><string>{LOGS}/autopilot.log</string>
</dict></plist>
""")
    uid = os.getuid()
    run(["launchctl", "bootout", f"gui/{uid}", PLIST], timeout=30)
    rc, out = run(["launchctl", "bootstrap", f"gui/{uid}", PLIST], timeout=30)
    print("已安装 com.fuxi.autopilot（日志 " + os.path.join(LOGS, "autopilot.log") + "）" if rc == 0 else f"安装失败：{out}")
    print("改了脚本或提示词要重新 install（launchd 读不了 ~/Desktop，跑的是拷到 ~/.fuxi-autopilot/bin 的副本）。")


def uninstall() -> None:
    run(["launchctl", "bootout", f"gui/{os.getuid()}", PLIST], timeout=30)
    if os.path.exists(PLIST):
        os.remove(PLIST)
    print(f"已卸载（{WORK} 和 {SHARED} 保留）")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "run":
        main_loop()
    elif cmd == "once":
        main_loop(once=True)
    elif cmd == "triage" and len(sys.argv) > 2:
        triage_now(sys.argv[2])
    elif cmd == "dryfix" and len(sys.argv) > 2:
        DRY = True
        q = api("GET", "/autopilot")
        REPO = q.get("repo") or REPO
        work(fetch_target(sys.argv[2]), q, load_state())
    elif cmd == "beta":
        q = api("GET", "/autopilot")
        REPO = q.get("repo") or REPO
        if "--now" in sys.argv:
            beta(q, force="--force" in sys.argv)
        else:
            beta(q, dry=True, force="--force" in sys.argv)
    elif cmd == "nightly":
        q = api("GET", "/autopilot")
        REPO = q.get("repo") or REPO
        nightly_run(q, dry="--now" not in sys.argv)
    elif cmd == "intake":
        import orca_intake
        q = api("GET", "/autopilot")
        REPO = q.get("repo") or REPO
        route = "claude" if "--claude" in sys.argv else ("orca" if "--orca" in sys.argv else "")
        orca_intake.tick(sys.modules[__name__], force="--force" in sys.argv, route=route)
    elif cmd == "retry-impossible":
        import nightly
        lim = 3
        if "--limit" in sys.argv:
            idx = sys.argv.index("--limit")
            if idx + 1 < len(sys.argv) and sys.argv[idx + 1].isdigit():
                lim = int(sys.argv[idx + 1])
        nightly.retry_impossible(sys.modules[__name__], limit=lim, dry="--dry" in sys.argv)
    elif cmd == "install":
        install()
    elif cmd == "uninstall":
        uninstall()
    elif cmd == "status":
        status()
    else:
        print(__doc__)
        sys.exit(2)
