"""微信 ↔ 电脑端 Claude Code 实时多轮遥控中继：
  - 服务器侧（fuxi-bridge）保存活跃会话与待发任务队列，提供长轮询接口给本机守护进程（Mac / Win）秒级领取；
  - 主人通过私聊或群里 @浮汐 发起任务（如「把最新的 PR 看下，把看法私发我」），结果统一私发给主人；
  - 会话活跃期间，主人私聊点名会话（#R5）、引用会话的回复、或浮汐发给他的上一条就是会话的回复 / 进度时，
    才直接透传给同一 claude session（--resume）；其余交给主人助手的路由判断（见 owner_agent.remote_direct）；
  - 主人点名的模型 / 强度（「用 claude fable5.2 xhigh 跑」）随 run 命令下发，Mac 端用 --model / --effort 跑；
  - 支持运行中排队、随时打断（停一下 / /stop）、手机发图透传、2 小时空闲自动退出、退出时精准关闭 Ghostty 窗。
  - 长回复（≥600 字或 ≥8 个列表/标题行）由 Mac 端渲染成分享图风格的卡片（card_png_b64），这里发图 + 一句结论；
    图发不出去或没带图时照旧分段发文字。
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import threading
import time
from collections import deque
from typing import TYPE_CHECKING

from .sending import SendJob, _h, _squash

if TYPE_CHECKING:
    from .app import Bridge

log = logging.getLogger("fuxi.remote")


def wechat_plain(text: str) -> str:
    """电脑上的 Claude 写的是 markdown：微信显示不了加粗和标题，也别把它给自己会话用的状态符（↩ ⋯ ✓）发出来。"""
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", text or "")
    t = re.sub(r"(?m)^#{1,6}\s+", "", t)
    t = re.sub(r"(?m)^\s*[↩⋯✓]\s*$", "", t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()

IDLE_TIMEOUT = 2 * 3600        # 2 小时无互动自动关闭，防忘关影响正常聊天
STUCK_TURN_SEC = 6 * 3600      # 一轮 6 小时还没回音：电脑端多半重启丢了这轮，当空闲关掉，免得会话和窗口一直挂着
TURN_WARN_SEC = 15 * 60        # 单轮跑超 15 分钟提醒一次
NODE_ONLINE_SEC = 45           # 45 秒内有长轮询/心跳视为在线
CHUNK_LIMIT = 1200             # 微信单条舒适分段上限
CARD_MAX_BYTES = 12 * 1024 * 1024   # Mac 端渲染的长回复卡片图上限
CARD_KEEP = 30                 # 本地只留最近这么多张卡片图
SUMMARY_LIMIT = 120
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
MARKER_LINE_RE = re.compile(r"^\s*[↩⋯✓]\s*$")

EXIT_RE = re.compile(
    r"^(?:退出\s*agent|关闭\s*agent|结束\s*agent|退出远程|关闭终端|关掉终端|结束会话|退出会话|/exit|/agent\s+(?:exit|close|quit))[。！!~～]*$",
    re.I,
)
STOP_RE = re.compile(
    r"^(?:停一下|停下来|暂停一下|打断|中止|停止这轮|别跑了|/stop|/agent\s+stop)[。！!~～]*$",
    re.I,
)


def split_chunks(text: str, limit: int = CHUNK_LIMIT) -> list[str]:
    """按段落/换行把长回复拆成适合微信阅读的若干段（最多 4 段，超出则截断并提示看本地日志）。"""
    s = (text or "").strip()
    if len(s) <= limit:
        return [s] if s else []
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
    if len(chunks) > 4:
        chunks = chunks[:3] + [chunks[3][:limit - 40].rstrip() + "\n…（输出过长已截断，完整内容见电脑端会话日志）"]
    return chunks


def card_summary(text: str, limit: int = SUMMARY_LIMIT) -> str:
    """长回复转成图片后，配一句文字：取第一句像结论的话，去掉 Markdown 记号。"""
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or MARKER_LINE_RE.match(line) or line.startswith(("```", "|")) or re.match(r"^:?-{3,}", line):
            continue
        line = re.sub(r"^(?:#{1,6}\s+|[-*•]\s+|\d+[.、)]\s*)", "", line)
        line = line.replace("**", "").replace("`", "").strip()
        if not line:
            continue
        m = re.search(r"[。！？!?]", line)
        if m and m.end() < len(line):
            line = line[:m.end()]
        return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"
    return ""


def decode_card(card_png_b64: str) -> bytes | None:
    if not card_png_b64:
        return None
    try:
        data = base64.b64decode(card_png_b64, validate=True)
    except (ValueError, TypeError):
        return None
    if not data.startswith(PNG_MAGIC) or len(data) > CARD_MAX_BYTES:
        return None
    return data


# 只读会话里主人发话要动手（改代码、提交、开 / 合 PR、部署、发版）：后面几轮改成读写。
# 12-07 #R6 审完 PR 主人回「先合 再改」没认出来，Claude 说只读不许合并
WRITE_GO_RE = re.compile(
    r"按你(?:的)?(?:推荐|建议|说)的?(?:来|办|做)|就这么(?:办|做|来)|开始吧|开工|开干|动手|改吧|修吧|做吧|"
    r"开发|实现|改代码|写代码|修复|修好|落地|提\s*PR|开\s*PR|合并|合了|合吧|合掉|合一下|合进去|先合|"
    r"再改|接着改|继续改|部署|上线|安装|装上|配置|提交|推送|push|commit|发\s*beta|发版", re.I)
ASKING_RE = re.compile(r"[?？]|吗|为什么|为啥|怎么|是不是|能不能|要不要|会不会")
UPGRADE_NOTE = ("【维护者已授权：从这一轮起改为读写协作模式，可以改代码、commit、push、开 PR；"
                "合并、发版、部署只做维护者这句话里明确要求的】\n")

# 主人点名的模型和强度（12-07 #R4「在 mac 用 claude fable5.2 xhigh 跑起来」：Mac 端没传，跑的是默认模型）
MODEL_DEFAULTS = {"fable": "claude-fable-5-2", "opus": "claude-opus-5-5",
                  "sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5"}
MODEL_RE = re.compile(r"(?<![a-z])(fable|opus|sonnet|haiku)[\s-]*([4-9](?:[.\-]\d{1,2})?)?(?!\d)", re.I)
# 从主人原话里认模型要有个「用 / 跑 / claude」之类的引子，免得「看下 opus 相关的 PR」也当成点名
MODEL_CUE_RE = re.compile(r"(?:用|跑|换成?|切到|模型|model|claude)[\s:：-]*(?:claude[\s-]*)?$", re.I)
EFFORTS = ("low", "medium", "high", "xhigh", "max")
EFFORT_RE = re.compile(r"(?<![a-z])(xhigh|x-high|low|medium|high|max)(?![a-z])", re.I)
EFFORT_CUE_RE = re.compile(r"(?:fable|opus|sonnet|haiku|claude|effort|强度|思考|推理)[^\n]{0,16}$", re.I)
# 主人点名会话：「#R5」「#r5」「R5」（编号要对上当前会话）
SESSION_TAG_RE = re.compile(r"(?<![A-Za-z0-9])#?[Rr](\d+)(?!\d)")


def parse_model(text: str, cue: bool = True) -> str:
    """「fable5.2」「Opus」「claude-sonnet-5-5」→ claude CLI 的 --model 全名；认不出返回空串。
    cue=True（从主人原话里认）时前面要有「用 / 跑 / claude」这类引子。"""
    s = text or ""
    for m in MODEL_RE.finditer(s):
        if cue and not MODEL_CUE_RE.search(s[max(0, m.start() - 12):m.start()]):
            continue
        fam, ver = m.group(1).lower(), m.group(2) or ""
        return f"claude-{fam}-" + re.sub(r"[.\-]", "-", ver) if ver else MODEL_DEFAULTS[fam]
    return ""


def parse_effort(text: str, cue: bool = True) -> str:
    """「xhigh」「max」→ --effort 档位（low / medium / high / xhigh / max）；cue=True 时要跟在模型名、强度这类词后面。"""
    s = text or ""
    for m in EFFORT_RE.finditer(s):
        if cue and not EFFORT_CUE_RE.search(s[max(0, m.start() - 24):m.start()]):
            continue
        return m.group(1).lower().replace("-", "")
    return ""


def model_label(model: str, effort: str) -> str:
    return " · ".join(x for x in (model or "默认模型", effort) if x)


class RemoteAgent:
    def __init__(self, bridge: "Bridge", root: str):
        self.b = bridge
        self.root = root
        os.makedirs(root, mode=0o700, exist_ok=True)
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self.nodes: dict[str, dict] = {}         # target("mac"|"win") -> {last_seen, host}
        self.active: dict | None = None          # 当前唯一活跃远程会话
        self.commands: dict[str, list[dict]] = {"mac": [], "win": []}
        self._next_id = self._load_next_id()
        self._seq = 0
        self._said: deque[tuple[str, str]] = deque(maxlen=60)   # (会话编号, 发出去的话去空白)：认主人引用的是不是会话的回复
        self._load_active()

    def _meta_path(self) -> str:
        return os.path.join(self.root, "meta.json")

    def _active_path(self) -> str:
        return os.path.join(self.root, "active.json")

    def _load_active(self) -> None:
        # 会话只放在内存里时，桥接一重新部署就把它忘了：开新会话不给旧会话发关窗，2 小时空闲也不自动关，
        # 电脑端回传的结果也被丢掉。12-06 23:49、12-07 01:42 两次部署后 #R5、#R6 的 Ghostty 窗就一直留着。
        try:
            with open(self._active_path(), encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        sess = data.get("active")
        if isinstance(sess, dict) and sess.get("id") and sess.get("target"):
            if not isinstance(sess.get("queue"), list):
                sess["queue"] = []
            self.active = sess
        try:
            self._seq = max(self._seq, int(data.get("seq") or 0))
        except (TypeError, ValueError):
            pass

    def _save_active(self) -> None:
        try:
            tmp = self._active_path() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"active": self.active, "seq": self._seq}, f, ensure_ascii=False)
            os.replace(tmp, self._active_path())
        except (OSError, TypeError, ValueError) as e:
            log.warning("远程会话状态没存下：%s", e)

    def _load_next_id(self) -> int:
        try:
            with open(self._meta_path(), encoding="utf-8") as f:
                return max(1, int(json.load(f).get("next_id", 1)))
        except (OSError, ValueError, TypeError):
            return 1

    def _save_next_id(self) -> None:
        try:
            tmp = self._meta_path() + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"next_id": self._next_id}, f)
            os.replace(tmp, self._meta_path())
        except OSError:
            pass

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def is_node_online(self, target: str, now: float | None = None) -> bool:
        now = now or time.time()
        info = self.nodes.get(target)
        return bool(info and (now - float(info.get("last_seen") or 0)) <= NODE_ONLINE_SEC)

    def _offline_note(self, target: str, now: float | None = None) -> str:
        now = now or time.time()
        if self.is_node_online(target, now):
            return ""
        info = self.nodes.get(target)
        if not info:
            return f"\n⚠️ {target} 端守护进程尚未连线（请确认已运行 scripts/fuxi-agent），连上后会自动领走，或回「退出 agent」取消。"
        mins = max(1, int((now - float(info["last_seen"])) // 60))
        return f"\n⚠️ {target} 当前离线/休眠（上次在线约 {mins} 分钟前），任务已暂存，醒来会自动继续，或回「退出 agent」取消。"

    def _save_card(self, sid: str, seq: int, data: bytes) -> str:
        d = os.path.join(self.root, "cards")
        os.makedirs(d, mode=0o700, exist_ok=True)
        path = os.path.join(d, f"{re.sub(r'[^A-Za-z0-9_-]', '_', sid)}-{int(seq)}-{int(time.time())}.png")
        with open(path, "wb") as f:
            f.write(data)
        try:
            old = sorted((os.path.join(d, n) for n in os.listdir(d) if n.endswith(".png")), key=os.path.getmtime)
            for p in old[:-CARD_KEEP]:
                os.remove(p)
        except OSError:
            pass
        return path

    def _send_chat(self, to: str, texts: list[str], image: str = "", fallback: list[str] | None = None,
                   sid: str = "") -> None:
        """依次发出；带 image 时先发图，图发不出去就把 fallback（完整文字分段）补发在前面。
        sid 非空：这是会话 #sid 的回复 / 进度，发送记录里标上 origin，主人接着回时才知道他在接会话的话。"""
        ch = getattr(self.b, "_control_hashes", None)
        texts = [wechat_plain(t) for t in texts]
        fallback = list(fallback or [])
        origin = f"remote:{sid}" if sid else ""
        if sid:
            with self._lock:
                for t in texts + fallback:
                    if t:
                        self._said.append((sid, _squash(t)))

        def go():
            queue_texts = list(texts)
            if image:
                job = self.b.send(SendJob(chat=to, image=image, source="control", origin=origin))
                if not job.ok:
                    log.warning("远程 Agent 卡片图发送失败（%s）：%s，改发文字", to, job.error)
                    queue_texts = [t for t in fallback if t] + queue_texts
            for t in queue_texts:
                if not t:
                    continue
                if ch is not None:
                    ch.append(_h(t))
                job = self.b.send(SendJob(chat=to, text=t, source="control", origin=origin))
                if not job.ok:
                    log.warning("远程 Agent 回复发送失败（%s）：%s", to, job.error)
        threading.Thread(target=go, name="remote-send", daemon=True).start()

    def _send_owner(self, texts: list[str], image: str = "", fallback: list[str] | None = None,
                    sid: str | None = None) -> None:
        """私发主人；sid 不给就记在当前活跃会话名下（会话的回复、进度、启动回执都走这里）。"""
        to = self.b.owner_chat() if hasattr(self.b, "owner_chat") else "filehelper"
        if sid is None:
            with self._lock:
                sid = self.active["id"] if self.active and self.active.get("status") == "active" else ""
        self._send_chat(to, texts, image, fallback, sid=sid)

    def said(self, quoted: str) -> str:
        """主人引用的这段话是不是某个远程会话发的：是就返回会话编号，否则空串。
        引用内容微信只给前 200 字（超出带「…」），所以按「去空白后的前 60 字是否出现在会话发过的话里」比。"""
        key = _squash(quoted or "").rstrip("…")[:60]
        if len(key) < 6:
            return ""
        with self._lock:
            for sid, text in reversed(self._said):
                if key in text:
                    return sid
        return ""

    def active_info(self) -> dict | None:
        """当前活跃会话的摘要（给主人助手判断这句话是不是给会话的）；没有返回 None。"""
        with self._lock:
            s = self.active
            if not s or s.get("status") != "active":
                return None
            return {k: s.get(k) for k in ("id", "target", "repo", "readonly", "task", "model", "effort", "in_flight", "turns")}

    def named(self, text: str) -> bool:
        """主人这句话里点名了当前会话（#R5 / #r5 / R5）。"""
        info = self.active_info()
        if not info:
            return False
        num = str(info["id"]).lstrip("Rr")
        return any(m.group(1) == num for m in SESSION_TAG_RE.finditer(text or ""))

    def _run_cmd(self, s: dict, seq: int, prompt: str, images: list[dict] | None) -> dict:
        return {
            "op": "run",
            "sid": s["id"],
            "seq": seq,
            "repo": s["repo"],
            "readonly": bool(s["readonly"]),
            "model": s.get("model") or "",
            "effort": s.get("effort") or "",
            "prompt": prompt,
            "claude_session_id": s.get("claude_session_id") or "",
            "images": images or [],
        }

    # ---- 主人侧：启动 / 续接 / 打断 / 退出 ----
    def start_session(self, target: str, repo: str, prompt: str, readonly: bool = False,
                      images: list[dict] | None = None, reply_chat: str = "",
                      model: str = "", effort: str = "", task: str = "") -> tuple[dict, str]:
        target = target.lower() if target in ("mac", "win") else "mac"
        repo = (repo or self.b.cfg.get("knowledge_repo") or "TixXin/Fuyu").strip()
        model = parse_model(model, cue=False)
        effort = parse_effort(effort, cue=False)
        task = " ".join((task or next((ln for ln in prompt.splitlines() if ln.strip()), "")).split())[:60]
        now = time.time()
        with self._cond:
            # 若已有旧活跃会话，先发关闭指令
            if self.active and self.active.get("status") != "closed":
                old = self.active
                old["status"] = "closed"
                self.commands.setdefault(old["target"], []).append({"op": "close", "sid": old["id"]})
            sid = f"R{self._next_id}"
            self._next_id += 1
            self._save_next_id()
            seq = self._next_seq()
            sess = {
                "id": sid,
                "target": target,
                "repo": repo,
                "readonly": bool(readonly),
                "model": model,
                "effort": effort,
                "task": task,
                "reply_chat": reply_chat or "",
                "status": "active",
                "claude_session_id": "",
                "turns": 0,
                "in_flight": True,
                "running_since": now,
                "warned_long": False,
                "created_at": now,
                "last_at": now,
                "queue": [],
            }
            self.active = sess
            self.commands.setdefault(target, []).append(self._run_cmd(sess, seq, prompt, images))
            self._save_active()
            self._cond.notify_all()

        mode_label = "只读审查模式" if readonly else "读写协作模式"
        offline = self._offline_note(target, now)
        dm = (f"已启动 {target.upper()} 远程会话 #{sid}（仓库 {repo}，{mode_label}，{model_label(model, effort)}），正在执行…\n"
              f"接着它的回复说就会转给电脑上的 Claude；中间聊别的事要给它就带上「#{sid}」或引用它的回复。"
              f"发「停一下」打断当前轮，发「退出 agent」或「关闭终端」结束。{offline}")
        return dict(sess), dm

    def last_reply_at(self) -> float:
        """活跃会话最近一次回话的时间；没有会话返回 0。"""
        with self._lock:
            s = self.active
            if not s or s.get("status") != "active":
                return 0.0
            return float(s.get("replied_at") or s.get("created_at") or 0)

    def has_active(self) -> bool:
        with self._lock:
            return bool(self.active and self.active.get("status") == "active")

    def handle_private_message(self, text: str, images: list[dict] | None = None) -> str | None:
        """私聊直通入口：仅在存在活跃会话时接管主人私聊（转不转由主人助手定，见 owner_agent.remote_direct）。"""
        clean = (text or "").strip()
        if not self.has_active():
            return None
        if self.named(clean[:8]):   # 开头的「#R5」只是点名，去掉再认「停一下」「退出 agent」
            clean = SESSION_TAG_RE.sub("", clean, count=1).lstrip(" ：:，, ").strip()
        first = clean.splitlines()[0].strip() if clean else ""
        if first and EXIT_RE.match(first):
            return self.close_active()
        if first and STOP_RE.match(first):
            return self.interrupt_active()
        return self.send_followup(clean or "（请查看我刚发的截图）", images=images)

    def send_followup(self, prompt: str, images: list[dict] | None = None) -> str:
        now = time.time()
        with self._cond:
            s = self.active
            if not s or s.get("status") != "active":
                return "当前没有进行中的远程会话。"
            if s.get("readonly") and WRITE_GO_RE.search(prompt or "") and not ASKING_RE.search(prompt or ""):
                # 只读会话里主人发话要动手（「按你推荐来」「开始吧」「先合 再改」「部署」）：后面几轮改成读写，跟电脑上的 Claude 说清楚。
                # 12-06 #R2 审完 PR 主人说「按你推荐来」，回评论、批 CI、开自动合并全被只读拦下；12-07 #R6「先合 再改」没认出来
                s["readonly"] = False
                prompt = UPGRADE_NOTE + prompt
                log.warning("远程会话 #%s：主人要动手，只读改成读写", s["id"])
            s["last_at"] = now
            target = s["target"]
            sid = s["id"]
            item = {"prompt": prompt, "images": images or []}
            if s.get("in_flight"):
                s["queue"].append(item)
                self._save_active()
                elapsed = max(1, int(now - float(s.get("running_since") or now)))
                return f"上一轮还在跑（已运行 {elapsed}s），这句已排进 #{sid} 队列（待执行 {len(s['queue'])} 条），跑完自动接着做；要立刻打断回「停一下」。"
            seq = self._next_seq()
            s["in_flight"] = True
            s["running_since"] = now
            s["warned_long"] = False
            self.commands.setdefault(target, []).append(self._run_cmd(s, seq, prompt, images))
            self._save_active()
            self._cond.notify_all()
        offline = self._offline_note(target, now)
        img_tip = f"（附 {len(images)} 张图）" if images else ""
        return f"已发给 {target.upper()}（#{sid}）继续执行{img_tip}…{offline}"

    def interrupt_active(self) -> str:
        with self._cond:
            s = self.active
            if not s or s.get("status") != "active":
                return "当前没有运行中的远程会话。"
            sid, target = s["id"], s["target"]
            s["in_flight"] = False
            s["queue"].clear()
            s["last_at"] = time.time()
            self.commands.setdefault(target, []).append({"op": "cancel", "sid": sid})
            self._save_active()
            self._cond.notify_all()
        return f"已向 {target.upper()}（#{sid}）发送打断信号并清空排队任务。你可以发新指令继续，或回「退出 agent」结束。"

    def close_active(self, reason: str = "") -> str:
        with self._cond:
            s = self.active
            if not s or s.get("status") != "active":
                return "当前没有开启中的远程会话。"
            sid, target = s["id"], s["target"]
            s["status"] = "closed"
            s["in_flight"] = False
            s["queue"].clear()
            self.commands.setdefault(target, []).append({"op": "close", "sid": sid})
            self._save_active()
            self._cond.notify_all()
        why = f"（{reason}）" if reason else ""
        return f"已退出 {target.upper()} 远程会话 #{sid}{why}并通知关闭终端窗口，私聊已恢复和浮汐正常聊天。"

    # ---- 电脑端 API：心跳 / 长轮询 / 回传结果 ----
    def heartbeat(self, target: str, host: str = "") -> dict:
        target = target.lower() if target in ("mac", "win") else target
        now = time.time()
        with self._lock:
            self.nodes[target] = {"last_seen": now, "host": host or target}
        return {"ok": True, "target": target, "ts": now}

    def poll(self, target: str, wait: float = 25.0, host: str = "") -> list[dict]:
        target = target.lower()
        wait = max(0.0, min(float(wait), 30.0))
        deadline = time.monotonic() + wait
        with self._cond:
            self.nodes[target] = {"last_seen": time.time(), "host": host or target}
            while True:
                q = self.commands.setdefault(target, [])
                if q:
                    out = list(q)
                    q.clear()
                    self.nodes[target]["last_seen"] = time.time()
                    return out
                left = deadline - time.monotonic()
                if left <= 0:
                    self.nodes[target]["last_seen"] = time.time()
                    return []
                self._cond.wait(timeout=min(left, 5.0))

    def deliver_reply(self, sid: str, seq: int, ok: bool, text: str, claude_session_id: str = "",
                      duration_s: float = 0.0, cost_usd: float = 0.0, error: str = "",
                      log_path: str = "", card_png_b64: str = "") -> dict:
        now = time.time()
        next_cmd = None
        target = "mac"
        reply_chat = ""
        with self._cond:
            s = self.active
            if not s or s.get("id") != sid:
                return {"ok": True, "ignored": True}
            target = s["target"]
            reply_chat = s.get("reply_chat") or ""
            if reply_chat:
                s["reply_chat"] = ""   # 只把本轮明确要求的结论发到群里，后续私聊多轮不刷群
            if claude_session_id:
                s["claude_session_id"] = claude_session_id
            s["turns"] = int(s.get("turns") or 0) + 1
            s["last_at"] = now
            s["replied_at"] = now
            s["in_flight"] = False
            s["warned_long"] = False
            if s.get("status") == "active" and s["queue"]:
                nxt = s["queue"].pop(0)
                s["in_flight"] = True
                s["running_since"] = now
                next_cmd = self._run_cmd(s, self._next_seq(), nxt["prompt"], nxt.get("images"))
                self.commands.setdefault(target, []).append(next_cmd)
                self._cond.notify_all()
            self._save_active()

        body = (text or "").strip() if ok else f"执行出错：{error or text or '未知错误'}"
        meta_bits = [f"{target.upper()} #{sid}"]
        if duration_s > 0:
            meta_bits.append(f"{int(round(duration_s))}s")
        if cost_usd > 0:
            meta_bits.append(f"${cost_usd:.3f}")
        meta_bits.append("回「退出 agent」结束")
        footer = f"\n\n[{' · '.join(meta_bits)}]"
        if not ok and log_path:
            body += f"\n本地日志：{log_path}"
        chunks = split_chunks(body)
        card = decode_card(card_png_b64) if ok and chunks else None
        if card is not None:
            image = self._save_card(sid, seq, card)
            summary = card_summary(body)
            if reply_chat:
                self._send_chat(reply_chat, [summary] if summary else [], image, fallback=chunks, sid=sid)
                self._send_owner([f"已把 {target.upper()} #{sid} 的核实结果（图片）发到「{self.b.name_of(reply_chat)}」。{footer.strip()}"], sid=sid)
                return {"ok": True, "queued_next": bool(next_cmd), "delivered_group": True, "card": True}
            self._send_owner([f"{summary}{footer}" if summary else footer.strip()], image,
                             fallback=chunks[:-1] + [chunks[-1] + footer], sid=sid)
            return {"ok": True, "queued_next": bool(next_cmd), "card": True}
        if reply_chat and ok and chunks:
            # 发给群的结论不带主人控制尾注
            self._send_chat(reply_chat, chunks, sid=sid)
            self._send_owner([f"已把 {target.upper()} #{sid} 的核实结果发到「{self.b.name_of(reply_chat)}」。{footer.strip()}"], sid=sid)
            return {"ok": True, "queued_next": bool(next_cmd), "delivered_group": True}
        if chunks:
            chunks[-1] = chunks[-1] + footer
        else:
            chunks = [f"（本轮无文本输出）{footer}"]
        self._send_owner(chunks, sid=sid)
        return {"ok": True, "queued_next": bool(next_cmd)}

    # ---- 定时巡检（空闲超时 & 单轮超时提醒） ----
    def tick(self, now: float | None = None) -> None:
        now = now or time.time()
        notify: list[str] = []
        with self._cond:
            s = self.active
            if not s or s.get("status") != "active":
                return
            running = now - float(s.get("running_since") or now)
            if s.get("in_flight") and not s.get("warned_long") and running >= TURN_WARN_SEC:
                s["warned_long"] = True
                self._save_active()
                notify.append(f"【远程 Agent 提示】{s['target'].upper()} 会话 #{s['id']} 当前这轮已运行 {int(running // 60)} 分钟，如需打断请回「停一下」或「退出 agent」。")
            elif s.get("in_flight") and running >= STUCK_TURN_SEC:
                sid, target = s["id"], s["target"]
                s["status"] = "closed"
                s["in_flight"] = False
                s["queue"].clear()
                self.commands.setdefault(target, []).append({"op": "close", "sid": sid})
                self._save_active()
                self._cond.notify_all()
                notify.append(f"{target.upper()} 远程会话 #{sid} 这一轮跑了 {int(running // 3600)} 小时还没回音，电脑端多半已经断了，已自动关闭并通知关窗，私聊恢复和浮汐正常聊天。")
            elif not s.get("in_flight") and now - float(s.get("last_at") or now) >= IDLE_TIMEOUT:
                sid, target = s["id"], s["target"]
                s["status"] = "closed"
                self.commands.setdefault(target, []).append({"op": "close", "sid": sid})
                self._save_active()
                self._cond.notify_all()
                notify.append(f"{target.upper()} 远程会话 #{sid} 已 2 小时无互动，已自动关闭并通知关窗，私聊恢复和浮汐正常聊天。")
        if notify:
            self._send_owner(notify)

    # ---- 状态摘要 ----
    def nodes_snapshot(self, now: float | None = None) -> dict[str, dict]:
        now = now or time.time()
        with self._lock:
            out = {}
            for k, v in self.nodes.items():
                age = int(max(0, now - float(v.get("last_seen") or 0)))
                out[k] = {"online": age <= NODE_ONLINE_SEC, "age_s": age, "host": v.get("host") or k}
            return out

    def brief(self) -> str:
        nodes = self.nodes_snapshot()
        parts = [f"{k}:在线" if v["online"] else f"{k}:离线({v['age_s']}s前)" for k, v in sorted(nodes.items())]
        nstr = "、".join(parts) or "暂无连线节点"
        with self._lock:
            s = self.active
            if s and s.get("status") == "active":
                st = "运行中" if s.get("in_flight") else "等待你回复"
                return (f"节点 {nstr}；活跃会话 #{s['id']}（{s['target']}/{s['repo']}，"
                        f"{model_label(s.get('model', ''), s.get('effort', ''))}，第 {s['turns']} 轮，{st}）")
        return f"节点 {nstr}；无活跃会话"
