"""群反馈收集（F1，见 docs/feedback-loop.md）：把反馈群里的聊天整理成 bug / 建议 / 提问，
中午私聊主人发摘要，晚上在群里发当天小结。

流程：
  收集   桥接读到反馈群的每条消息（不管有没有 @ bot、在不在静默时段）都追加到 inbox.jsonl；
         看图 / 语音识别完成后再补上识别结果。
  整理   每小时（以及发摘要、小结前）把还没整理的消息成批交给内核的模型（/api/fuxi/complete），
         让它找出对浮屿的反馈：归到已有条目，或新建条目。谁提的由消息序号反查，不让模型写人名。
  对照   bug / 建议用 F2 的浮屿仓库缓存按字面相似挑 8 个候选 issue，再让模型判断是不是同一件事，
         对上了就附进度（已修于 vX / 跟进中）。提问不对应 issue。
  摘要   每天 digest_time（默认 12:00）私聊主人：过去 24 小时有动静的条目，带编号。
  小结   每天 group_time（默认 20:00）在反馈群发当天小结：只有标题和处理状态，不带任何人名。
         没有反馈就不发。错过时间 2 小时以上（比如那会儿桥接在重启）当天就不补发了。

存在 /state/feedback/：
  inbox.jsonl  原始消息 {mid, ts, chat, sender, name, text, role}，以及识别补写 {mid, update}
  items.json   条目 [{id, category, title, detail, platform, status, first_seen, last_seen, count,
                       reporters[{wxid, name}], quotes[], refs[{mid, ts, chat, sender}], images[], issue,
                       issue_score, chats[]}]
               images 是附件文件名（名字沿用旧版）：.jpg 截图、.mp4 视频、_vcover.jpg 只拿到封面的视频
  media/       附件文件；<名>.jpg 先存的是缩略图时记进 meta.media_pending，过 1、5、30 分钟等再试原图
  meta.json    classified_until、next_id、digest_day、group_day、last_error、media_pending

附件挂到条目上：模型列出的消息里带的图片 / 视频直接挂；另外每次整理完再按「同一群、同一人、和条目引用的
消息相差不超过 5 分钟」把还没挂的图片 / 视频补挂上（模型常漏掉单独一条图片，切批时图文也会分开）；
原话里明说「上面发的视频 / 截图」的，先把这个人此前 40 分钟内发的同类附件挂上。
状态：new（新）| known（GitHub 上已有 issue）| answered（群里已解答的提问）| in_progress（本地会话认领了在修）
     | fixed（已处理；随正式版发布后记 fixed_in）| reopened（待复核：已处理 / 已修 / 已答过，反馈人又说还有问题）
     | ignored（主人 /忽略）

追问：反馈人在群里问「修好了吗」「还是这样」时（followup_kind），挂到他最近 N 天报过的那条上
（find_followup / note_followup：提及次数、最近时间、原话、引用、附件），说还有问题而条目已处理过的改成 reopened。
桥接在回复前就挂（assist.py 的追问唤醒），整理时再按同样规则补一遍（没唤醒的，比如在冷却里）。
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import threading
import time
from collections import Counter

# 「包含在 v0.3.12（2026-11-23 发布）」：fuyu.status 给出的修复版本和发布日期
_FIXED_RELEASE = re.compile(r"包含在 (v[\w.-]+)（(\d{4}-\d{2}-\d{2}) 发布）")
REGRESS_GRACE_DAYS = 2   # 修复版发布后这么多天内有人报，仍当作「还没更新」

log = logging.getLogger("fuxi.feedback")

CATEGORIES = {"bug": "问题", "suggestion": "建议", "question": "提问"}
MATCH_FLOOR = 0.5      # 没有模型时只靠字面相似度，阈值放高宁可漏配
KNOWN_CAND = 0.3       # 新消息和已有反馈字面相似到这个程度，才交给模型判断是不是同一个问题
KNOWN_FLOOR = 0.6      # 没有模型时只认这么像的
KNOWN_DAYS = 60        # 只和这么多天内还有人提过的反馈比
KNOWN_SYSTEM = ("你判断群友刚发的一条消息，说的是不是下面某条已有反馈里的同一个问题或同一个建议（同一个功能、同一种坏法）。"
                "只是同一个功能但坏法不同、只是提到同一个词、或者消息太含糊看不出是哪个问题，都不算。"
                '只输出 JSON：{"same": 编号或 null}')
CANDIDATES = 8         # 每条反馈交给模型判断的候选 issue 数
BATCH = 150            # 每次交给模型的消息条数
CLASSIFY_EVERY = 3600
ACTIVE_CLASSIFY_EVERY = 900   # 有待整理新消息时缩短至 15 分钟，缩短群反馈进自动驾驶的延迟
SOON_DELAY = 120              # 群友报了问题 / 提了建议：2 分钟后就整理（等他把截图、补充发完），整理出条目自动驾驶就接
SOON_GAP = 180                # 这种提前整理离上次整理至少 3 分钟：一群人接连抱怨时不会每 2 分钟调一次模型
SEARCH_FLOOR = 0.15           # 浮汐回复时查记录：比认已知问题宽一些，只是给模型看的候选
SENDER_BOOST = 0.25           # 认已知问题时，这位群友自己两天内报过的条目加分：他接着补充定位、截图时别认成「没记录」
LATE_LIMIT = 2 * 3600  # 定时任务最多晚多久还补发
MAX_MEDIA = 6          # 每条反馈最多挂几个附件
NEAR_MEDIA = 300       # 同一人前后这么多秒内发的图片 / 视频算同一条反馈的附件
MAX_REFS = 40          # 条目记住的引用消息条数（补挂附件用）
BACKREF_MEDIA = 40 * 60   # 原话说「上面发的视频 / 截图」时，往前找这个人这么久以内发的
_BACKREF = re.compile(r"(上面|上边|前面|刚才|刚刚|之前|以上)[^，。,.!?！？\n]{0,6}?(视频|录屏|截图|图片|图(?![标层表]))")
UPGRADE_AFTER = (60, 300, 1800, 7200, 86400)   # 缩略图 / 视频封面隔多久再看一次有没有原图 / mp4
VIDEO_EXT = (".mp4", ".mov")
FOLLOWUP_DAYS = 14     # 默认：反馈人这么多天内报过的条目，追问才挂上去（设置「反馈追问天数」）
LATE_GRACE = 600       # 晚入库的消息（create_time 早于上次整理到的时间）这么多秒内仍会整理
CONTEXT_BEFORE = 1800  # 整理新批次时附带前文上下文的回看秒数（让「agent通知win系统」这类简短追答能看到上一批的追问）
CONTEXT_MAX = 6        # 前文上下文最多带几条，避免提示词膨胀
RECENT_REPORTER_WINDOW = 2 * 3600   # 群友在这么多秒内刚报过反馈，再发简短补充时给模型挂近期条目提示
# 群友追问自己报过的反馈：说还没好（broken）/ 问进度（ask）。只看本人打的字，最长 FOLLOWUP_MAX_CHARS 字
_FOLLOW_BROKEN = re.compile(
    r"还(?:是|没|没有)(?:有)?(?:修|好|解决|这样|那样|不行|没用|一样|老样子|会|出现|有问题|有这个)|"
    r"(?:又|再次)(?:出现|这样|那样|来了|复现|坏了|不行)|依(?:旧|然)|仍(?:然|旧)|"
    r"没(?:有)?(?:修好|修复|解决)|一直(?:这样|有这个|出现)|(?:经常|老是|总是)这样|并没有(?:修|好|解决)")
_FOLLOW_ASK = re.compile(
    r"修(?:复|好)?了?(?:吗|没|么|嘛|没有)|修没修|有没有修|(?:修复|解决|处理|搞定|改)(?:好)?了?(?:吗|没|么|嘛)|"
    r"什么时候(?:能)?(?:修|好|解决|更新|改)|进度|怎么样了|好了(?:吗|没|么)|有(?:消息|进展)(?:吗|没|了吗)")
FOLLOWUP_MAX_CHARS = 60
# 发版回访后反馈人说「好了」：只认短句，且不带问句语气（「好了吗」是问进度）
_FOLLOW_OK = re.compile(
    r"(?:已经|现在|终于|确实|更新后|更新完|升级后)?(?:好了|可以了|正常了|解决了|修好了|没问题了|没事了|没再出现|不会了|"
    r"ok了|搞定了|好使了?|好用了?)(?![吗没么嘛呢？?])|确认(?:修复|好了|解决)|感谢修复|"
    r"修复了[，,。！!~～]*(?:谢|感谢|👍)|^\s*(?:\[强\]|👍|666|牛[掰逼]?|可以|好使|好用|已解决)\s*[！!~～]*$", re.I)
# 群友明确纠偏（如 12-08 FB-91「不是的，是岛的边缘有动画效果」）：合并 detail 时优先采用纠偏后的描述
_CORRECTION_RE = re.compile(r"不是(?:的|这个|这样|那种)|不对|理解(?:的)?不对|说错了|偏了|其实(?:是|是指)|应该(?:是|指)")
OK_MAX_CHARS = 16
CONFIRM_SILENT_DAYS = 7   # 回访后这么多天没回，算「没回」
COVER_SUFFIX = "_vcover.jpg"


def media_kind(fname: str) -> str:
    """附件类别：image（截图）| video（视频文件）| cover（只拿到封面的视频）。"""
    f = (fname or "").lower()
    if f.endswith(VIDEO_EXT):
        return "video"
    if f.endswith(COVER_SUFFIX):
        return "cover"
    return "image"


def media_summary(fnames: list[str]) -> str:
    """「图×2 视频×1」；没有附件返回空串。"""
    kinds = [media_kind(f) for f in fnames or []]
    img, vid = kinds.count("image"), kinds.count("video") + kinds.count("cover")
    parts = ([f"图×{img}"] if img else []) + ([f"视频×{vid}"] if vid else [])
    return " ".join(parts)

SYSTEM = """你在帮「浮屿」（一款桌面灵动岛软件，支持 Windows 和 macOS）的作者整理用户群聊天。
从聊天里找出用户对浮屿的反馈，分三类：
- bug：浮屿出错、崩溃、显示不对、功能不按说明工作
- suggestion：想要的新功能、改进建议
- question：怎么用、在哪设置、支不支持某功能这类提问
闲聊、表情、与浮屿无关的内容、主人（标了「主人」）或 bot（标了「bot」）自己说的话都不算反馈，
但可以用来判断问题是否已经在群里解答。

已有条目（编号、类别、标题）：
{existing}

只输出 JSON，不要解释、不要代码块围栏：
{{"items":[{{"ref":已有条目编号或null,"category":"bug|suggestion|question","title":"不超过 30 字，客观描述问题本身",
"detail":"不超过 120 字，补充现象、复现条件、系统和版本（聊天里有就写）","platform":"Windows|macOS|都有|未知",
"messages":[支撑这条反馈的消息序号],"answered":true或false}}]}}
规则：
- 同一个问题合并成一条；和已有条目是同一个问题时填 ref，不要重复新建。
- 严禁把新提出的功能建议（suggestion）或故障（bug）合并到已有的纯提问（question）条目里；例如旧条目是「是否计划增加桌面组件功能 [question]」，新提的「开放桌面组件开发接口与市场 [suggestion]」必须新建条目，不要填旧 question 的 ref。
- 群友发出的简短追答或补充（如只回系统/平台、版本、通知类型、链接，或在回答 bot/主人的追问）要结合前文上下文或括号里的近期条目提示，用 ref 归入对应已有条目，并在 platform、detail 里补全信息（detail 合写原问题与新补充），不要因字短而漏掉。
- 当群友明确纠偏（如「不对」「不是的」「理解的不对」）时，必须以群友最新纠偏为准改写 detail，严禁保留或复述之前 bot 的错误猜测。
- title、detail 里不要出现任何人名、昵称、微信号、联系方式；不要编造聊天里没有的信息。
- 脱敏替换人名时必须严格保留原话的动作主体与对象：群里的「主人」（浮屿作者/维护者）统一写作「维护者」或「作者」，不要张冠李戴写成「插件作者」或「用户」；区分清楚维护者、插件开发者与普通用户。
- answered 只对 question 有意义：群里已经有人（主人、bot 或其他用户）给出了答案就填 true。
- 标了（bot）的是浮汐自己的回复，只用来判断 answered 和理解追答上下文：她的猜测、「已记下 / 转交作者 / 转给开发者」都不要写进 title、detail，
  detail 只写群友说的现象。
- 没有反馈就输出 {{"items":[]}}。"""

MATCH_SYSTEM = """判断浮屿用户在群里的反馈，是不是 GitHub 上已有的某个 issue 说的同一件事（同一个故障，或同一个需求）。
每条反馈后面列了几个候选 issue（字面相似挑出来的，大多数可能无关）。
只在确定是同一件事时才对应；只是同一个模块、相关但不是同一个问题的，不要对应。
只输出 JSON，不要解释、不要代码块围栏：{"matches":[{"id":反馈编号,"issue":issue编号或null}]}"""


def _own_words(text: str) -> str:
    """只留本人打的字：去掉桥接拼上的看图 / 语音识别、引用内容和 [图片] 这类占位。"""
    out = []
    for line in (text or "").splitlines():
        if line.startswith("（引用 ") or line.startswith("（注意：") or line.startswith("（提示："):
            continue
        for mark in ("（图片内容：", "（语音内容：", "（视频内容：", "（文件内容："):
            if mark in line:
                line = line.split(mark, 1)[0]
        out.append(re.sub(r"\[[^\]\n]{1,10}\]", "", line).strip())
    return " ".join(x for x in out if x)


def own_words(text: str) -> str:
    """本人打的字（去掉看图 / 语音识别、引用和占位），给反馈人档案认环境用。"""
    return _own_words(text)


def followup_kind(text: str) -> str:
    """像在追问反馈：「还没好 / 还是这样」→ broken，「修好了吗 / 进度」→ ask，
    「好了 / 可以了」这类确认（短句）→ ok，否则空串。ok 只在条目回访过时才算数（见 confirm）。"""
    words = _own_words(text)
    if not words:
        raw = re.sub(r"@\S+", "", text or "").strip()
        return "ok" if re.fullmatch(r"(?:\[强\]|\[赞\]|👍+)[！!~～]*", raw) else ""
    if len(words) > FOLLOWUP_MAX_CHARS:
        return ""
    if _FOLLOW_BROKEN.search(words):
        return "broken"
    if _FOLLOW_ASK.search(words):
        return "ask"
    return "ok" if len(words) <= OK_MAX_CHARS and _FOLLOW_OK.search(words) else ""


def stage(it: dict) -> str:
    """闭环到了哪一步：confirmed（反馈人确认好了）| released（修复随测试版或正式版发出）
    | merged（修复已合并或已处理，还没发版）| 空串（还没修完）。reopened 等未完成状态返回空串。"""
    if it.get("status") != "fixed":
        return ""
    if (it.get("confirm") or {}).get("state") == "confirmed":
        return "confirmed"
    if it.get("released_in") or it.get("fixed_in"):
        return "released"
    return "merged"


STAGE_ZH = {"merged": "已合并", "released": "已发版", "confirmed": "反馈人已确认"}


def _day(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts if ts is not None else time.time()))


def _hm(ts: float) -> str:
    return time.strftime("%H:%M", time.localtime(ts))


def fb_code(iid: int) -> str:
    """反馈展示编号：用 FB-1 避免在 GitHub Issue 里被自动链接到 #1 号老 Issue。"""
    return f"FB-{iid}"


def parse_fb_id(raw: str) -> int | None:
    """解析 1 / #1 / FB-1 / fb1 → 整数编号。"""
    s = (raw or "").strip()
    m = re.fullmatch(r"(?:fb-?|#)?(\d+)", s, re.I)
    return int(m.group(1)) if m else None


def _parse_time(s: str) -> tuple[int, int] | None:
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", (s or "").strip())
    return (int(m.group(1)), int(m.group(2))) if m else None


def _json_block(text: str) -> dict:
    m = re.search(r"\{[\s\S]*\}", text or "")
    if not m:
        raise ValueError("模型没有输出 JSON")
    return json.loads(m.group(0))


class Feedback:
    def __init__(self, root: str, complete=None, fuyu=None):
        """complete(system, text) -> str：大模型调用（桥接传内核的 /api/fuxi/complete）；fuyu：F2 仓库缓存。"""
        self.root = root
        self.complete = complete
        self.fuyu = fuyu
        os.makedirs(root, mode=0o700, exist_ok=True)
        self._lock = threading.RLock()
        self.meta: dict = self._read("meta.json", {})
        self.items: list[dict] = self._read("items.json", [])
        self.followup_days = lambda: FOLLOWUP_DAYS   # 桥接换成读设置「反馈追问天数」
        self.profiles = None   # 桥接挂上 profiles.Profiles：新条目缺平台时用反馈人档案补
        self.owner_names = None   # 桥接挂上 () -> list[str]：主人昵称列表，供脱敏时识别「维护者」主体

    # ---- 文件 ----
    def _path(self, name: str) -> str:
        return os.path.join(self.root, name)

    def _read(self, name: str, default):
        try:
            with open(self._path(name), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return default

    def _write(self, name: str, obj) -> None:
        p = self._path(name)
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        os.replace(p + ".tmp", p)

    def _save(self) -> None:
        self._write("items.json", self.items)
        self._write("meta.json", self.meta)

    # ---- 收集 ----
    def _media_dir(self) -> str:
        d = os.path.join(self.root, "media")
        os.makedirs(d, mode=0o700, exist_ok=True)
        return d

    @staticmethod
    def media_name(key: str, suffix: str = ".jpg") -> str:
        safe = re.sub(r"[^a-zA-Z0-9_-]", "", str(key or ""))[:48] or f"img_{int(time.time() * 1000)}"
        return f"{safe}{suffix}"

    def save_media(self, key: str, data: bytes, suffix: str = ".jpg", overwrite: bool = False) -> str:
        """把解密后的反馈图片存到 /state/feedback/media/<safe><suffix>，返回文件名。
        overwrite：拿到了原图，覆盖之前存的缩略图。"""
        fname = self.media_name(key, suffix)
        p = os.path.join(self._media_dir(), fname)
        if overwrite or not os.path.exists(p):
            tmp = p + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.chmod(tmp, 0o600)
            os.replace(tmp, p)
        return fname

    def save_media_file(self, key: str, src: str, suffix: str = ".mp4") -> str:
        """把微信目录里的视频文件拷进 media/，返回文件名。"""
        fname = self.media_name(key, suffix)
        p = os.path.join(self._media_dir(), fname)
        if not os.path.exists(p) or os.path.getsize(p) != os.path.getsize(src):
            tmp = p + ".tmp"
            shutil.copyfile(src, tmp)
            os.chmod(tmp, 0o600)
            os.replace(tmp, p)
        return fname

    def media_path(self, fname: str) -> str | None:
        if not fname or "/" in fname or "\\" in fname or fname in (".", ".."):
            return None
        p = os.path.join(self.root, "media", fname)
        return p if os.path.isfile(p) else None

    def media_files(self, it: dict) -> list[tuple[str, str, str]]:
        """条目已保存的本地附件 [(filename, abs_path, kind), ...]，kind 见 media_kind。"""
        out: list[tuple[str, str, str]] = []
        for fname in it.get("images") or []:
            p = self.media_path(fname)
            if p:
                out.append((fname, p, media_kind(fname)))
        return out

    def image_paths(self, it: dict) -> list[tuple[str, str]]:
        """条目已保存的截图 [(filename, abs_path), ...]（不含视频和视频封面，开 issue 时只传截图）。"""
        return [(f, p) for f, p, k in self.media_files(it) if k == "image"]

    # ---- 缩略图 / 视频封面以后再换原图 ----
    def pend_media(self, fname: str, mid: str, chat: str, name: str, kind: str, now: float | None = None) -> None:
        """记下「这个附件现在只是缩略图 / 封面」，按 UPGRADE_AFTER 的间隔再去看原图 / mp4 下好没有。"""
        now = now or time.time()
        with self._lock:
            pend = self.meta.setdefault("media_pending", {})
            if fname in pend:
                return
            pend[fname] = {"mid": mid, "chat": chat, "name": name, "kind": kind, "since": now, "tries": 0,
                           "next_at": now + UPGRADE_AFTER[0]}
            self._write("meta.json", self.meta)

    def media_due(self, now: float | None = None) -> list[tuple[str, dict]]:
        now = now or time.time()
        with self._lock:
            return [(f, dict(p)) for f, p in (self.meta.get("media_pending") or {}).items() if p["next_at"] <= now]

    def media_retry(self, fname: str, now: float | None = None) -> None:
        """这次还没有原图：排下一次，排完了就放弃（留着缩略图 / 封面）。"""
        now = now or time.time()
        with self._lock:
            pend = self.meta.get("media_pending") or {}
            p = pend.get(fname)
            if not p:
                return
            p["tries"] += 1
            if p["tries"] >= len(UPGRADE_AFTER):
                del pend[fname]
                log.info("反馈附件 %s 一直没等到原图，保留缩略图", fname)
            else:
                p["next_at"] = p["since"] + UPGRADE_AFTER[p["tries"]]
            self._write("meta.json", self.meta)

    def media_upgraded(self, old: str, new: str) -> None:
        """拿到原图 / mp4 了：不再等；文件名变了（封面 → mp4）就把条目和收件箱里的名字一起换掉。"""
        with self._lock:
            p = (self.meta.get("media_pending") or {}).pop(old, None)
            if new != old:
                for it in self.items:
                    imgs = it.get("images") or []
                    if old in imgs:
                        it["images"] = [new if f == old else f for f in imgs]
                if p:
                    self.annotate_media(p["mid"], new)
            self._save()

    def add(self, mid: str, ts: float, chat: str, sender: str, name: str, text: str, role: str = "",
            media: str = "") -> None:
        """role：owner（主人）/ bot / 空（群友）。"""
        text = (text or "").strip()
        if not text:
            return
        rec = {"mid": mid, "ts": ts, "chat": chat, "sender": sender, "name": name, "text": text[:1500], "role": role}
        if media:
            rec["media"] = media
        with self._lock, open(self._path("inbox.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def annotate(self, mid: str, text: str) -> None:
        """看图 / 语音识别 / 读文件 / 看录屏完成后，用带识别结果的文字替换原来的占位。
        这条消息已经整理进某个条目的话，把条目里对应的原话也换成新的（读文件、看录屏常比整理晚）。"""
        with self._lock, open(self._path("inbox.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"mid": mid, "update": text[:1500]}, ensure_ascii=False) + "\n")
        with self._lock:
            it = next((x for x in self.items if any(r.get("mid") == mid for r in x.get("refs") or [])), None)
            if not it:
                return
            rec = next(iter(self.records([mid])), None)
            if not rec:
                return
            head = f"{_hm(rec['ts'])} {rec.get('name') or ''}："
            new = head + rec["text"][:200]
            quotes = [q for q in it.get("quotes") or [] if not (q.startswith(head) and new.startswith(q[:len(head) + 6]))]
            it["quotes"] = (quotes + [new])[-8:]
            self._save()

    def annotate_media(self, mid: str, media: str) -> None:
        """图片解密落盘后，把文件名补挂到原消息记录上。"""
        if not media:
            return
        with self._lock, open(self._path("inbox.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"mid": mid, "media_update": media}, ensure_ascii=False) + "\n")

    def _inbox(self, since: float) -> list[dict]:
        recs: dict[str, dict] = {}
        updates: dict[str, str] = {}
        media_updates: dict[str, str] = {}
        try:
            with open(self._path("inbox.jsonl"), encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if "update" in r:
                        updates[r["mid"]] = r["update"]
                    elif "media_update" in r:
                        media_updates[r["mid"]] = r["media_update"]
                    elif r.get("ts", 0) > since:
                        recs[r["mid"]] = r
        except OSError:
            return []
        for mid, t in updates.items():
            if mid in recs:
                recs[mid]["text"] = t
        for mid, m in media_updates.items():
            if mid in recs:
                recs[mid]["media"] = m
        return sorted(recs.values(), key=lambda r: r["ts"])

    def _trim_inbox(self, keep_after: float) -> None:
        """整理过的消息只留 7 天（给 /反馈 编号 看原话），防止文件一直长。识别补写、附件补挂跟着原消息走。"""
        p = self._path("inbox.jsonl")
        try:
            if os.path.getsize(p) < 4 << 20:
                return
            with open(p, encoding="utf-8") as f:
                rows = [(ln, json.loads(ln)) for ln in f if ln.strip()]
            keep = {r.get("mid") for _, r in rows if r.get("ts", 0) > keep_after}
            lines = [ln for ln, r in rows if r.get("mid") in keep]
            with open(p + ".tmp", "w", encoding="utf-8") as f:
                f.writelines(lines)
            os.replace(p + ".tmp", p)
        except (OSError, ValueError) as e:
            log.warning("收件箱清理失败：%s", e)

    # ---- 整理 ----
    def has_unclassified(self, now: float | None = None) -> bool:
        """收件箱里是否存在已满 30 秒且尚未整理的用户消息。"""
        now = now or time.time()
        with self._lock:
            since = float(self.meta.get("classified_until") or 0)
            done = self.meta.get("classified_mids")
            grace = LATE_GRACE if isinstance(done, dict) else 0
            done_set = set(done) if grace else set()
            return any(not m.get("role") and m["ts"] <= now - 30 and m["mid"] not in done_set
                       for m in self._inbox(since - grace))

    def classify_interval(self, now: float | None = None) -> int:
        """有待整理新消息时 15 分钟整理一次，平时保持 60 分钟静默。"""
        return ACTIVE_CLASSIFY_EVERY if self.has_unclassified(now) else CLASSIFY_EVERY

    def request_soon(self, now: float | None = None, delay: int = SOON_DELAY) -> None:
        """群里有人报问题 / 提建议：delay 秒后就整理一次，不等 15 分钟。已经约了更早的就不往后推（他接着补充不会一直拖）。"""
        at = (now or time.time()) + delay
        cur = float(getattr(self, "_soon_at", 0) or 0)
        if not cur or at < cur:
            self._soon_at = at

    def soon_due(self, now: float | None = None) -> bool:
        now = now or time.time()
        cur = float(getattr(self, "_soon_at", 0) or 0)
        return bool(cur) and cur <= now and now - float(self.meta.get("classified_at") or 0) >= SOON_GAP

    def classify(self, now: float | None = None) -> str:
        """把还没整理的消息交给模型；返回说明。没有新消息时什么都不做。"""
        if not self.complete:
            return "没有可用的模型"
        now = now or time.time()
        if self.soon_due(now):
            self._soon_at = 0
        if self.fuyu:
            self._unlink_fixed_before()   # 没有新消息也要摘：以前挂错的
        with self._lock:
            since = float(self.meta.get("classified_until") or 0)
            # 同一秒发的图片常比文字晚几秒到几分钟才入库，create_time 却和文字一样：按 mid 记住整理过的，
            # 往前多看 LATE_GRACE 秒，免得这种晚到的消息永远排在「已整理到」之前（旧版 meta 没记就不往前看）
            done = self.meta.get("classified_mids")
            grace = LATE_GRACE if isinstance(done, dict) else 0
            done = dict(done) if grace else {}
            msgs = [m for m in self._inbox(since - grace)
                    if m["ts"] <= now - 30 and m["mid"] not in done]   # 最近 30 秒的可能还在补识别
            if not msgs:
                self.attach_nearby(now)   # 附件可能是上次整理后才解密落盘的
                return "没有新消息"
            follow = self._note_followups(msgs, now)
            made = touched = 0
            fresh: list[dict] = []
            for i in range(0, len(msgs), BATCH):
                part = msgs[i:i + BATCH]
                try:
                    out = self._classify_batch(part, follow, now=now)
                except Exception as e:
                    self.meta["last_error"] = f"{type(e).__name__}: {e}"[:200]
                    self._save()
                    raise
                for it in out:
                    new, cur = self._merge(it, part)
                    made += new
                    touched += not new
                    if not cur.get("issue") and cur not in fresh:
                        fresh.append(cur)
                until = max(since, part[-1]["ts"])
                self.meta["classified_until"] = until
                done.update((m["mid"], m["ts"]) for m in part)
                done = {k: t for k, t in done.items() if t > until - LATE_GRACE}
                self.meta["classified_mids"] = done
                self.meta["last_error"] = ""
                self._save()
            self._match(fresh)
            self._backfill_profiles(now)
            self.meta["classified_at"] = now
            self._save()
            extra = self.attach_nearby(now)
            self._trim_inbox(now - 7 * 86400)
            tail = f"，补挂附件 {extra} 个" if extra else ""
            if follow:
                reopened = sum(1 for _, r in follow.values() if r)
                tail += f"，追问 {len(follow)} 条" + (f"（{reopened} 条改为待复核）" if reopened else "")
            return f"整理了 {len(msgs)} 条消息：新反馈 {made} 条，更新已有 {touched} 条{tail}"

    def _note_followups(self, msgs: list[dict], now: float) -> dict[str, tuple[int, bool]]:
        """整理前先认追问：反馈人问自己报过的那条（规则同 assist 的追问唤醒，已经挂过的不重复记）。
        返回 {mid: (条目编号, 这次是否改成待复核)}，给模型的消息上标出来，免得它另建一条。"""
        out: dict[str, tuple[int, bool]] = {}
        for m in msgs:
            if m.get("role"):
                continue
            kind = followup_kind(m.get("text") or "")
            if not kind:
                continue
            if kind == "ok":
                it = self.confirm_target(m["chat"], m["sender"], m["ts"])
                if it:
                    self.confirm(it, m["sender"], m["ts"], m)
                    out[m["mid"]] = (it["id"], False)
                continue
            it = self.find_followup(m["chat"], m["sender"], m["ts"])
            if it:
                out[m["mid"]] = (it["id"], self.note_followup(it, [m], broken=kind == "broken", now=now))
        return out

    def _prior_context(self, part: list[dict]) -> list[dict]:
        """取本批次之前 CONTEXT_BEFORE 秒内同群的少量已整理消息作只读上下文，帮助模型把简短追答挂回原条目。"""
        if not part:
            return []
        start_ts = float(part[0]["ts"])
        part_mids = {m["mid"] for m in part}
        chats = {m["chat"] for m in part}
        ctx = [m for m in self._inbox(start_ts - CONTEXT_BEFORE)
               if m["mid"] not in part_mids and m["chat"] in chats and float(m["ts"]) < start_ts]
        return ctx[-CONTEXT_MAX:]

    def _recent_sender_items(self, chat: str, sender: str, ts: float) -> list[dict]:
        """此群友在 ts 之前 RECENT_REPORTER_WINDOW 秒内刚报过的非忽略条目（最近的在前，最多 2 条）。"""
        if not sender:
            return []
        cutoff = float(ts) - RECENT_REPORTER_WINDOW
        hits = [
            it for it in self.items
            if it.get("status") != "ignored"
            and chat in (it.get("chats") or [])
            and cutoff <= float(it.get("last_seen") or 0) <= float(ts)
            and any(r.get("wxid") == sender for r in it.get("reporters") or [])
        ]
        hits.sort(key=lambda x: float(x.get("last_seen") or 0), reverse=True)
        return hits[:2]

    def _owner_aliases(self, msgs: list[dict]) -> list[str]:
        names: list[str] = []
        if callable(self.owner_names):
            try:
                names.extend(str(n).strip() for n in (self.owner_names() or []) if str(n).strip())
            except Exception:
                pass
        for m in msgs:
            if m.get("role") == "owner" and (m.get("name") or "").strip():
                names.append(str(m["name"]).strip())
        seen: set[str] = set()
        out: list[str] = []
        for n in names:
            if n not in seen and n not in ("主人", "群友"):
                seen.add(n)
                out.append(n)
        return out[:4]

    def _classify_batch(self, part: list[dict], follow: dict | None = None, now: float | None = None) -> list[dict]:
        now = now or time.time()
        recent = [i for i in self.items if i["status"] != "ignored" and i["last_seen"] > now - 14 * 86400]
        existing_lines = []
        for i in recent[-60:]:
            plat = i.get("platform") or "未知"
            suffix = "（平台待补充）" if plat == "未知" and float(i.get("last_seen") or 0) > now - RECENT_REPORTER_WINDOW else ""
            existing_lines.append(f"#{i['id']} [{i['category']}] {i['title']}{suffix}")
        existing = "\n".join(existing_lines) or "（无）"
        ctx = self._prior_context(part)
        lines = []
        if ctx:
            lines.append("以下为前文上下文（已整理过，仅供理解下文简短追答，不要单独建条、也不要把前文放进 messages）：")
            for m in ctx:
                role = {"owner": "（主人）", "bot": "（bot）"}.get(m.get("role") or "", "")
                lines.append(f"[前文] {_hm(m['ts'])} {m.get('name') or '群友'}{role}：{m['text']}")
            lines.append("以下为本次待整理的新消息（messages 只能填这里的序号）：")
        mounted = self.meta.get("mounted") or {}
        for n, m in enumerate(part, 1):
            role = {"owner": "（主人）", "bot": "（bot）"}.get(m.get("role") or "", "")
            if follow and m["mid"] in follow:
                hint = f"（这条是在追问已有条目 #{follow[m['mid']][0]}）"
            elif m["mid"] in mounted:
                hint = f"（这条报的是已有条目 #{mounted[m['mid']][0]} 同一个问题）"
            elif not m.get("role"):
                mine = self._recent_sender_items(m["chat"], m.get("sender") or "", m["ts"])
                if mine:
                    refs = "、".join(f"#{x['id']}" for x in mine)
                    hint = f"（此人近期刚报过 {refs}，若是在补充细节或回答追问请用 ref 归入并补全 platform/detail）"
                else:
                    hint = ""
            else:
                hint = ""
            lines.append(f"[{n}] {_hm(m['ts'])} {m.get('name') or '群友'}{role}：{m['text']}{hint}")
        prompt_user = "\n".join(lines)
        system = SYSTEM.format(existing=existing)
        aliases = self._owner_aliases(ctx + part)
        if aliases:
            system += f"\n补充说明：群里提到的「{' / '.join(aliases)}」指浮屿维护者（主人），脱敏时请写作「维护者」或「作者」。"
        try:
            raw = self.complete(system, prompt_user)
        except Exception as e:
            if any(k in str(e).lower() for k in ("502", "503", "504", "timeout", "timed out")):
                time.sleep(3)
                raw = self.complete(system, prompt_user)
            else:
                raise
        data = _json_block(raw)
        out = []
        for it in data.get("items") or []:
            if not isinstance(it, dict) or it.get("category") not in CATEGORIES or not str(it.get("title") or "").strip():
                continue
            idx = [int(x) for x in it.get("messages") or [] if str(x).isdigit() and 1 <= int(x) <= len(part)]
            it["_msgs"] = [part[k - 1] for k in idx]
            out.append(it)
        return out

    @staticmethod
    def _merge_platform(cur_plat: str, incoming: str) -> str:
        cur = cur_plat if cur_plat in ("Windows", "macOS", "都有") else "未知"
        inc = incoming if incoming in ("Windows", "macOS", "都有") else "未知"
        if inc == "未知":
            return cur
        if cur == "未知" or inc == "都有":
            return inc
        if cur != inc:
            return "都有"
        return cur

    @staticmethod
    def _merge_detail(cur_detail: str, new_detail: str, correction: bool = False) -> str:
        cur = (cur_detail or "").strip()
        inc = (new_detail or "").strip()[:200]
        if not inc:
            return cur
        if correction:
            return inc
        if not cur or len(inc) > len(cur):
            return inc
        if inc in cur:
            return cur
        from .fuyu import tokens
        cur_tok = set(tokens(cur))
        inc_tok = set(tokens(inc))
        if inc_tok and len(inc_tok - cur_tok) / len(inc_tok) >= 0.4:
            combined = f"{cur}；{inc}"
            if len(combined) <= 200:
                return combined
            # 超出 200 字时不默默丢掉新补充，保留最新补充并截断旧摘要前缀
            keep = max(0, 199 - len(inc))
            return f"{cur[:keep].rstrip('；;，,。')}；{inc}" if keep >= 24 else inc
        return cur

    def _merge(self, it: dict, part: list[dict]) -> tuple[bool, dict]:
        """并入已有条目或新建；返回（是否新建，条目）。"""
        msgs = it.get("_msgs") or []
        users = [m for m in msgs if not m.get("role")]
        ts = max((m["ts"] for m in msgs), default=part[-1]["ts"])
        ref = it.get("ref")
        cur = next((x for x in self.items if str(x["id"]) == str(ref)), None) if ref not in (None, "", "null") else None
        # 禁止把新建议 / 新 bug 错并到旧的纯提问（question）条目上（12-08 FB-69 被群友指正）
        if cur is not None and cur.get("category") == "question" and it.get("category") in ("bug", "suggestion"):
            cur = None
        new = cur is None
        if new:
            nid = int(self.meta.get("next_id") or 1)
            self.meta["next_id"] = nid + 1
            cur = {"id": nid, "category": it["category"], "title": str(it["title"]).strip()[:40],
                   "detail": str(it.get("detail") or "").strip()[:200], "platform": it.get("platform") or "未知",
                   "status": "new", "first_seen": min((m["ts"] for m in msgs), default=ts), "last_seen": ts,
                   "count": 0, "reporters": [], "quotes": [], "issue": None, "issue_score": 0, "chats": []}
            self.items.append(cur)
        else:
            is_corr = any(_CORRECTION_RE.search(str(m.get("text") or "")) for m in users)
            cur["detail"] = self._merge_detail(cur.get("detail") or "", str(it.get("detail") or ""), correction=is_corr)
            merged_plat = self._merge_platform(cur.get("platform") or "未知", str(it.get("platform") or "未知"))
            if merged_plat != (cur.get("platform") or "未知"):
                cur["platform"] = merged_plat
                cur.pop("platform_from", None)
            cur["last_seen"] = max(cur["last_seen"], ts)
        seen = {r["mid"] for r in cur.get("refs") or []}
        cur["count"] += max(1, len(users)) if new else sum(1 for m in users if m["mid"] not in seen)
        known = {r["wxid"] for r in cur["reporters"]}
        for m in users:
            if m["sender"] not in known:
                cur["reporters"].append({"wxid": m["sender"], "name": m.get("name") or ""})
                known.add(m["sender"])
        for m in msgs:
            if m.get("role") == "bot":
                continue    # 浮汐自己的回复不当原话（12-07 #1623 里「转给煜哥看」去掉昵称后像是群友说的）
            q = f"{_hm(m['ts'])} {m.get('name') or ''}：{m['text'][:200]}"
            if q not in cur["quotes"]:
                cur["quotes"].append(q)
        cur["quotes"] = cur["quotes"][-8:]
        refs = cur.setdefault("refs", [])
        seen = {r["mid"] for r in refs}
        for m in msgs:
            if m["chat"] not in cur["chats"]:
                cur["chats"].append(m["chat"])
            if not m.get("role") and m["mid"] not in seen:
                refs.append({"mid": m["mid"], "ts": m["ts"], "chat": m["chat"], "sender": m["sender"]})
                seen.add(m["mid"])
            med = m.get("media")
            if med:
                imgs = cur.setdefault("images", [])
                if med not in imgs:
                    imgs.append(med)
                cur["images"] = imgs[-MAX_MEDIA:]
        cur["refs"] = refs[-MAX_REFS:]
        if cur["category"] == "question" and it.get("answered") and cur["status"] == "new":
            cur["status"] = "answered"
        self._apply_profiles(cur)
        return new, cur

    def _apply_profiles(self, cur: dict) -> None:
        """反馈人档案 ↔ 条目：条目缺平台用档案补；只有一个反馈人、条目平台明确而档案没有时记进档案；
        每个反馈人的环境写进 env（开 issue、自动驾驶分诊时带上）。"""
        prof = self.profiles
        reps = [r for r in cur.get("reporters") or [] if r.get("wxid")]
        if prof is None or not reps:
            return
        plat = cur.get("platform") or "未知"
        if plat in ("Windows", "macOS") and len(reps) == 1 and not prof.platform(reps[0]["wxid"]):
            prof.update(reps[0]["wxid"], reps[0].get("name") or "", {"platform": plat}, "item", cur.get("last_seen"))
        known = {prof.platform(r["wxid"]) for r in reps} - {""}
        if plat == "未知" and known:
            cur["platform"] = known.pop() if len(known) == 1 else "都有"
            cur["platform_from"] = "profile"
        env = {r["wxid"]: prof.env(r["wxid"]) for r in reps}
        env = {k: v for k, v in env.items() if v}
        if env:
            cur["env"] = env

    def _backfill_profiles(self, now: float) -> None:
        """群友在报完反馈后才补充系统/版本信息（已入反馈人档案）时，回填给近 7 天仍缺平台或环境的未结单条目。"""
        if self.profiles is None:
            return
        cutoff = now - 7 * 86400
        for it in self.items:
            if it.get("status") in ("ignored", "fixed") or float(it.get("last_seen") or 0) < cutoff:
                continue
            if (it.get("platform") or "未知") == "未知" or not it.get("env"):
                self._apply_profiles(it)

    def seed_profiles(self) -> int:
        """档案是空的时候（刚上线）：从近 7 天收件箱里群友自己说的话、和只有一个反馈人的条目平台回填。返回补了几人。"""
        prof = self.profiles
        if prof is None or prof.data:
            return 0
        for r in self._inbox(time.time() - 7 * 86400):
            if not r.get("role") and r.get("sender"):
                prof.learn(r["sender"], r.get("name") or "", _own_words(r.get("text") or ""), r.get("ts"))
        for it in self.items:
            reps = [r for r in it.get("reporters") or [] if r.get("wxid")]
            if len(reps) == 1 and it.get("platform") in ("Windows", "macOS") and not prof.platform(reps[0]["wxid"]):
                prof.update(reps[0]["wxid"], reps[0].get("name") or "", {"platform": it["platform"]}, "item",
                            it.get("last_seen"))
        return len(prof.data)

    def env_lines(self, it: dict) -> list[str]:
        """条目里各反馈人的环境（不带人名，开 issue 用）：去重后的「Windows 11 · 浮屿 0.3.15」。"""
        return list(dict.fromkeys(v for v in (it.get("env") or {}).values() if v))

    @staticmethod
    def _refs_from_quotes(it: dict, recs: list[dict]) -> list[dict]:
        """旧条目没记 refs：用原话（「HH:MM 名字：前 200 字」）在收件箱里反查是哪几条消息。"""
        quotes = set(it.get("quotes") or [])
        if not quotes:
            return []
        return [{"mid": r["mid"], "ts": r["ts"], "chat": r["chat"], "sender": r["sender"]} for r in recs
                if not r.get("role") and f"{_hm(r['ts'])} {r.get('name') or ''}：{r['text'][:200]}" in quotes]

    def attach_nearby(self, now: float | None = None) -> int:
        """把还没挂到任何条目上的图片 / 视频，挂到同一群、同一人、前后 NEAR_MEDIA 秒内引用过的那条反馈上
        （同时离好几条都近就挂最近的）；引用的原话说了「上面发的视频 / 截图」的，先挂此前 BACKREF_MEDIA 秒内
        这个人发的同类附件。每条最多 MAX_MEDIA 个，不挤掉已有的。返回补挂了几个。"""
        now = now or time.time()
        with self._lock:
            recs = self._inbox(now - 7 * 86400)
            taken = {f for i in self.items for f in i.get("images") or []}
            media = [r for r in recs if r.get("media") and r["media"] not in taken]
            if not media:
                return 0
            cands = []
            for it in self.items:
                if it["status"] == "ignored" or it["last_seen"] < now - 7 * 86400:
                    continue
                refs = it.get("refs") or self._refs_from_quotes(it, recs)
                if refs:
                    cands.append((it, refs))
            n = 0
            text_of = {r["mid"]: r.get("text") or "" for r in recs}
            for it, refs in cands:   # 先认「上面发的视频」这类明说的
                for ref in refs:
                    hit = _BACKREF.search(text_of.get(ref["mid"], ""))
                    if not hit:
                        continue
                    want = ("video", "cover") if hit.group(2) in ("视频", "录屏") else ("image",)
                    for r in media:
                        if (r["media"] not in taken and media_kind(r["media"]) in want
                                and r["chat"] == ref["chat"] and r["sender"] == ref["sender"]
                                and 0 <= float(ref["ts"]) - float(r["ts"]) <= BACKREF_MEDIA
                                and len(it.get("images") or []) < MAX_MEDIA):
                            it.setdefault("images", []).append(r["media"])
                            taken.add(r["media"])
                            n += 1
            for r in media:
                if r["media"] in taken:
                    continue
                best = None
                for it, refs in cands:
                    if len(it.get("images") or []) >= MAX_MEDIA:
                        continue
                    for ref in refs:
                        if ref["chat"] != r["chat"] or ref["sender"] != r["sender"]:
                            continue
                        d = abs(float(ref["ts"]) - float(r["ts"]))
                        if d <= NEAR_MEDIA and (best is None or d < best[0]):
                            best = (d, it)
                if best:
                    best[1].setdefault("images", []).append(r["media"])
                    taken.add(r["media"])
                    n += 1
            if n:
                self._save()
                log.info("群反馈：按发送人和时间补挂了 %d 个附件", n)
            return n

    def _candidates(self, cur: dict) -> list[tuple[float, dict]]:
        quotes = " ".join(q.split("：", 1)[-1] for q in cur.get("quotes") or [])
        seen: dict[int, tuple[float, dict]] = {}
        for q in (cur["title"], f"{cur['title']} {cur.get('detail') or ''} {quotes}"):
            for score, issue in self.fuyu.find(q, k=CANDIDATES):
                if issue["number"] not in seen or seen[issue["number"]][0] < score:
                    seen[issue["number"]] = (score, issue)
        return sorted(seen.values(), key=lambda x: -x[0])[:CANDIDATES]

    @staticmethod
    def _fixed_before(issue: dict | None, ts: float) -> bool:
        """issue 在这条反馈出现之前就修好关了：修好之后又有人报，是修复没生效或者是另一个问题，不能当「已知」挂上去
        （12-07：「弹窗没跟着收起」「点空白收岛」都挂到了前一天修好关掉的 #1524，自动驾驶就再也不管了）。
        不计划处理（not_planned）关掉的照挂：那是「之前决定不做」，对上了有用。"""
        if not issue or issue.get("state") != "closed" or (issue.get("state_reason") or "completed") != "completed":
            return False
        from .fuyu import _ts
        closed = _ts(issue.get("closed_at"))
        return bool(closed) and closed < float(ts or 0)

    def _unlink_fixed_before(self) -> int:
        """以前查重挂错的：自动对上（不是 /fix、/issue 开的）、还没交给自动驾驶、对上的 issue 在反馈出现前就修好关了 →
        摘掉，回到「新」，让自动驾驶重新分诊。返回摘了几条。"""
        issues = getattr(self.fuyu, "issues", None) or {}
        n = 0
        with self._lock:
            for it in self.items:
                num = it.get("issue")
                if (not num or it.get("status") != "known" or float(it.get("issue_score") or 0) >= 1
                        or it.get("autopilot") or not self._fixed_before(issues.get(num), it.get("first_seen") or 0)):
                    continue
                it["issue"], it["status"], it["unlinked_from"] = None, "new", num
                it.pop("issue_score", None)
                n += 1
            if n:
                self._save()
        if n:
            log.warning("群反馈：%d 条挂在早就修好关掉的 issue 上，已摘掉重新分诊", n)
        return n

    def _match(self, items: list[dict]) -> None:
        """给还没对应 issue 的 bug / 建议找 GitHub 上的同一个 issue：字面相似挑候选，模型判断是不是同一件事。"""
        items = [i for i in items if i["category"] != "question" and i["status"] != "ignored" and not i.get("issue")]
        if not self.fuyu or not items:
            return
        try:
            cands = {i["id"]: [c for c in self._candidates(i) if not self._fixed_before(c[1], i.get("first_seen") or 0)]
                     for i in items}
        except Exception as e:
            log.warning("反馈查重失败：%s", e)
            return
        picks: dict[int, int] = {}
        if self.complete:
            blocks = []
            for i in items:
                lines = [f"反馈 #{i['id']} [{i['category']}] {i['title']}。{i.get('detail') or ''}"]
                lines += [f"  候选 #{c['number']}（{'未关闭' if c['state'] == 'open' else '已关闭'}）{c['title']}"
                          for _, c in cands[i["id"]]]
                blocks.append("\n".join(lines))
            try:
                data = _json_block(self.complete(MATCH_SYSTEM, "\n\n".join(blocks)))
                valid = {iid: {c["number"] for _, c in cs} for iid, cs in cands.items()}
                for m in data.get("matches") or []:
                    iid, num = m.get("id"), m.get("issue")
                    if isinstance(iid, int) and isinstance(num, int) and num in valid.get(iid, ()):
                        picks[iid] = num
            except Exception as e:   # 模型判断失败：退回只认字面相似度很高的
                log.warning("反馈查重（模型）失败：%s", e)
                picks = {iid: cs[0][1]["number"] for iid, cs in cands.items() if cs and cs[0][0] >= MATCH_FLOOR}
        else:
            picks = {iid: cs[0][1]["number"] for iid, cs in cands.items() if cs and cs[0][0] >= MATCH_FLOOR}
        for i in items:
            if i["id"] in picks:
                i["issue"] = picks[i["id"]]
                i["issue_score"] = next((s for s, c in cands[i["id"]] if c["number"] == i["issue"]), 0)
                if i["status"] == "new":
                    i["status"] = "known"

    # ---- 当场认出已知问题 ----
    def _reported_by(self, it: dict, sender: str, now: float, days: float = 2) -> bool:
        return bool(sender) and float(it.get("last_seen") or 0) > now - days * 86400 \
            and any(r.get("wxid") == sender for r in it.get("reporters") or [])

    def find_known(self, text: str, k: int = 3, now: float | None = None, sender: str = "",
                   cats: tuple = ("bug", "suggestion")) -> list[tuple[float, dict]]:
        """新消息像哪几条已有的问题 / 建议：idf 加权的字面相似度，取「消息里的词被条目覆盖多少」和「条目标题被消息
        覆盖多少」的平均，0~1。只比 KNOWN_DAYS 天内还有人提过、没忽略的。
        sender 是发消息的群友：他自己两天内报过的条目加 SENDER_BOOST（12-07 20:32 小李接着补充「顶部滚动切换」的
        原因，跟他报的 FB-70「页头滚动切页」字面对不上，浮汐说成「没查到记录」）。"""
        from .fuyu import tokens
        now = now or time.time()
        q = Counter(tokens(own_words(text)))
        if len(q) < 3:
            return []
        items = [i for i in self.items if i.get("category") in cats and i.get("status") != "ignored"
                 and float(i.get("last_seen") or 0) > now - KNOWN_DAYS * 86400]
        if not items:
            return []
        docs, df = [], Counter()
        for it in items:
            tt = set(tokens(it.get("title") or ""))
            dt = set(tokens(it.get("detail") or ""))
            qt = set(tokens(" ".join(own_words(x.split("：", 1)[-1]) for x in it.get("quotes") or [])))
            docs.append((it, tt, dt, qt))
            df.update(tt | dt | qt)
        n = len(items)
        idf = lambda t: math.log(1 + n / (1 + df[t]))   # noqa: E731
        qw = {t: idf(t) for t in q}
        total = sum(qw.values()) or 1
        scored = []
        for it, tt, dt, qt in docs:
            qcov = sum(w * (1.0 if t in tt else 0.7 if t in dt else 0.4 if t in qt else 0) for t, w in qw.items()) / total
            tw = sum(idf(t) for t in tt) or 1
            tcov = sum(idf(t) for t in tt if t in q) / tw
            s = (qcov + tcov) / 2
            if self._reported_by(it, sender, now):
                s += SENDER_BOOST
            if s > 0:
                scored.append((round(s, 3), it))
        scored.sort(key=lambda x: (-x[0], -x[1]["id"]))
        return scored[:k]

    def search(self, query: str, sender: str = "", k: int = 6, now: float | None = None) -> list[dict]:
        """浮汐回复时查「群里记过没有」：和认已知问题同一套相似度（不再要求字面包含），问题、建议、提问都查；
        这位群友自己两天内报过的排在前面。"""
        now = now or time.time()
        hits = [it for s, it in self.find_known(query, k=k, now=now, sender=sender,
                                                 cats=("bug", "suggestion", "question")) if s >= SEARCH_FLOOR]
        mine = [it for it in sorted(self.items, key=lambda i: -float(i.get("last_seen") or 0))
                if it.get("status") != "ignored" and self._reported_by(it, sender, now, days=1)]
        out: list[dict] = []
        for it in mine[:2] + hits:
            if it not in out:
                out.append(it)
        return out[:k]

    def recent_reporter(self, sender: str, now: float | None = None, hours: float = 24) -> bool:
        """这位群友最近 hours 小时内报过还没处理完的问题 / 建议（他接着补充时要先对上那条）。"""
        now = now or time.time()
        return any(it.get("status") not in ("ignored", "fixed", "answered") and it.get("category") in ("bug", "suggestion")
                   and self._reported_by(it, sender, now, days=hours / 24) for it in self.items)

    def known_issue(self, text: str, now: float | None = None, sender: str = "") -> dict | None:
        """这条消息说的是不是已有的某条反馈：字面相似挑候选，模型判断是不是同一个问题（没模型只认很像的）。"""
        cands = [(s, it) for s, it in self.find_known(text, now=now, sender=sender) if s >= KNOWN_CAND]
        if not cands:
            return None
        loose = cands[0][1] if cands[0][0] >= KNOWN_FLOOR else None
        if not self.complete:
            return loose
        lines = [f"#{it['id']} [{CATEGORIES.get(it['category'], it['category'])}] {it['title']}。{it.get('detail') or ''}"
                 for _, it in cands]
        try:
            data = _json_block(self.complete(KNOWN_SYSTEM, f"群友的消息：{own_words(text)[:300]}\n\n已有反馈：\n" + "\n".join(lines)))
        except Exception as e:
            log.warning("认已知问题（模型）失败：%s", e)
            return loose
        iid = data.get("same")
        return next((it for _, it in cands if it["id"] == iid), None)

    def mount(self, it: dict, rec: dict, now: float | None = None) -> bool:
        """把一条消息当场挂到已有反馈上（加反馈人、原话、群），修好发版时一起 @；整理时模型会看到「这条报的是 #N」。
        已经挂过返回 False。"""
        with self._lock:
            if any(r.get("mid") == rec["mid"] for r in it.get("refs") or []):
                return False
            self._merge({"ref": it["id"], "category": it["category"], "title": it["title"], "_msgs": [rec]}, [rec])
            cut = (now or time.time()) - 3 * 86400
            mounted = {k: v for k, v in (self.meta.get("mounted") or {}).items() if float(v[1]) > cut}
            mounted[rec["mid"]] = [it["id"], rec["ts"]]
            self.meta["mounted"] = mounted
            it["mounted"] = int(it.get("mounted") or 0) + 1
            self._save()
        log.info("当场把 %s 的消息挂到 #%s「%s」", rec.get("name") or rec.get("sender"), it["id"], it["title"])
        return True

    # ---- 查询与操作 ----
    def get(self, iid: int) -> dict | None:
        return next((x for x in self.items if x["id"] == iid), None)

    def records(self, mids: list[str], now: float | None = None) -> list[dict]:
        """收件箱里这几条消息（带上看图 / 语音识别和附件补写），按时间排。"""
        want = set(mids or [])
        if not want:
            return []
        return [r for r in self._inbox((now or time.time()) - 7 * 86400) if r["mid"] in want]

    # ---- 追问 ----
    def find_followup(self, chat: str, sender: str, ts: float | None = None, days: float | None = None) -> dict | None:
        """sender 在最近 days 天里报过（是反馈人）的条目里，他最近一次说到的那条；同一个群的才算。没有返回 None。"""
        ts = ts or time.time()
        days = self.followup_days() if days is None else days
        if not sender or not days or days <= 0:
            return None
        best = None
        for it in self.items:
            if it["status"] == "ignored" or (it.get("chats") and chat not in it["chats"]):
                continue
            if not any(r.get("wxid") == sender for r in it.get("reporters") or []):
                continue
            mine = [float(r["ts"]) for r in it.get("refs") or [] if r.get("sender") == sender]
            last = max(mine, default=float(it.get("last_seen") or 0))
            if last < ts - days * 86400 or last > ts + 60:
                continue
            if best is None or last > best[0]:
                best = (last, it)
        return best[1] if best else None

    def note_followup(self, it: dict, recs: list[dict], broken: bool, now: float | None = None) -> bool:
        """把追问挂到条目上：提及次数 +1、最近时间、原话、引用、附件。同一条消息只记一次。
        反馈人说还有问题、而条目已经处理过（已处理 / 已修 / 群里答过 / 对应 issue 已修好或关闭）时改成
        reopened（待复核），fuxi-fb list 看得到。返回这次是否改成了待复核。"""
        now = now or time.time()
        with self._lock:
            refs = it.setdefault("refs", [])
            seen = {r["mid"] for r in refs}
            fresh = [r for r in recs if r.get("mid") and r["mid"] not in seen and not r.get("role")]
            if not fresh:
                return False
            quotes = it.setdefault("quotes", [])
            chats = it.setdefault("chats", [])
            for r in fresh:
                refs.append({"mid": r["mid"], "ts": r["ts"], "chat": r["chat"], "sender": r["sender"]})
                q = f"{_hm(r['ts'])} {r.get('name') or ''}：{(r.get('text') or '')[:200]}"
                if q not in quotes:
                    quotes.append(q)
                if r["chat"] not in chats:
                    chats.append(r["chat"])
                med = r.get("media")
                if med:
                    imgs = it.setdefault("images", [])
                    if med not in imgs:
                        imgs.append(med)
                    it["images"] = imgs[-MAX_MEDIA:]
            it["quotes"] = quotes[-8:]
            it["refs"] = refs[-MAX_REFS:]
            ts = max(float(r["ts"]) for r in fresh)
            it["count"] = int(it.get("count") or 0) + 1
            it["last_seen"] = max(float(it.get("last_seen") or 0), ts)
            it["followups"] = int(it.get("followups") or 0) + 1
            it["followup_at"] = ts
            reopened = bool(broken) and self._resolved(it)
            if reopened:
                it["reopened_from"] = it["status"]
                it["reopened_at"] = now
                it["status"] = "reopened"
            conf = it.get("confirm") or {}
            if broken and conf.get("state") in ("asked", "silent", "confirmed"):
                conf.update(state="broken", at=ts)
                it["confirm"] = conf
            self._save()
            return reopened

    # ---- 发版回访 ----
    def ask_confirm(self, items: list[dict], tag: str, now: float | None = None) -> None:
        """修复随 tag 发出、群里已 @ 反馈人请他更新后回一句：记下回访，等「好了 / 还不行」。"""
        now = now or time.time()
        with self._lock:
            for it in items:
                it["released_in"] = tag
                conf = it.get("confirm") or {}
                if conf.get("state") == "confirmed":
                    continue
                it["confirm"] = {"state": "asked", "tag": tag, "asked_at": now}
            self._save()

    def confirm_target(self, chat: str, sender: str, ts: float | None = None) -> dict | None:
        """sender 报过、已回访（还没确认）的条目里最近回访的那条；同一个群的才算，回访后 FOLLOWUP_DAYS 内有效。"""
        ts = ts or time.time()
        best = None
        for it in self.items:
            conf = it.get("confirm") or {}
            if it["status"] != "fixed" or conf.get("state") not in ("asked", "silent"):
                continue
            if it.get("chats") and chat not in it["chats"]:
                continue
            if not any(r.get("wxid") == sender for r in it.get("reporters") or []):
                continue
            asked = float(conf.get("asked_at") or 0)
            if asked > ts + 60 or ts - asked > self.followup_days() * 86400:
                continue
            if best is None or asked > best[0]:
                best = (asked, it)
        return best[1] if best else None

    def confirm(self, it: dict, sender: str, ts: float | None = None, rec: dict | None = None) -> bool:
        """反馈人回访后说好了：记成反馈人确认。同一条消息只记一次；返回这次是否新记。"""
        ts = ts or time.time()
        with self._lock:
            conf = it.get("confirm") or {}
            mid = (rec or {}).get("mid") or ""
            if mid and mid in (conf.get("mids") or []):
                return False
            by = conf.setdefault("by", [])
            if sender and sender not in by:
                by.append(sender)
            if mid:
                conf["mids"] = ((conf.get("mids") or []) + [mid])[-10:]
            fresh = conf.get("state") != "confirmed"
            conf.update(state="confirmed", at=ts)
            it["confirm"] = conf
            if rec and rec.get("text"):
                q = f"{_hm(ts)} {rec.get('name') or ''}：{rec['text'][:200]}"
                if q not in it.setdefault("quotes", []):
                    it["quotes"] = (it["quotes"] + [q])[-8:]
            self._save()
            return fresh

    def confirm_stats(self, days: int = 30, now: float | None = None) -> dict:
        """最近 days 天回访过的条目：确认好了 / 说还不行 / 没回（超过 CONFIRM_SILENT_DAYS 天）/ 等回复。"""
        now = now or time.time()
        out = {"asked": 0, "confirmed": 0, "broken": 0, "silent": 0, "waiting": 0}
        for it in self.items:
            conf = it.get("confirm") or {}
            asked = float(conf.get("asked_at") or 0)
            if not asked or now - asked > days * 86400:
                continue
            out["asked"] += 1
            st = conf.get("state")
            if st in ("confirmed", "broken"):
                out[st] += 1
            elif now - asked > CONFIRM_SILENT_DAYS * 86400:
                out["silent"] += 1
            else:
                out["waiting"] += 1
        replied = out["confirmed"] + out["broken"]
        out["rate"] = round(out["confirmed"] / replied, 2) if replied else None
        return out

    def stage_counts(self) -> dict:
        out = {"merged": 0, "released": 0, "confirmed": 0}
        for it in self.items:
            s = stage(it)
            if s:
                out[s] += 1
        return out

    def _fix_status(self, it: dict) -> str:
        """仓库缓存里这条的进度原句（优先看结单时记的 PR，其次 issue）；没有返回空串。"""
        if not self.fuyu:
            return ""
        for num in (it.get("agent_pr"), it.get("issue")):
            if num:
                try:
                    s = self.fuyu.status(int(num))
                except Exception:
                    continue
                if s and "不在缓存里" not in s:
                    return s
        return ""

    def _resolved(self, it: dict) -> bool:
        """已经算处理过了：已处理 / 已修 / 群里答过，或对应的 issue、PR 已修好、已关闭。"""
        if it["status"] in ("fixed", "answered"):
            return True
        if it["status"] != "known":
            return False
        s = self._fix_status(it)
        return bool(re.search(r"已修复|已合并|已解决|已关闭|关闭（", s))

    def followup_facts(self, it: dict) -> str:
        """群友追问时交给 bot 的事实：这条反馈现在到底是什么状态（在修 / 修好了还没发版 / 已发版在哪个版本 /
        之前修过又报了在复核）。只用条目记录和仓库缓存，不推测。"""
        st = it["status"]
        fix = self._fix_status(it)
        rel = _FIXED_RELEASE.search(fix)
        beta = re.search(r"测试版 (v[\w.-]+) 已包含", fix)
        merged = bool(re.search(r"已修复|已合并", fix))
        if st == "fixed" and it.get("fixed_in"):
            shipped = f"修复已随正式版 {it['fixed_in']} 发布"
        elif rel:
            shipped = f"修复已随正式版 {rel.group(1)}（{rel.group(2)} 发布）发出"
        elif beta:
            shipped = f"修复已进测试版 {beta.group(1)}，正式版还没发"
        elif merged or st == "fixed":
            shipped = "修复已经做完，但还没发版，会在下个版本发布"
        else:
            shipped = ""
        head = (f"这条反馈：{CATEGORIES.get(it['category'], '')}「{it['title']}」，"
                f"{time.strftime('%m-%d', time.localtime(it['first_seen']))} 第一次提，算上这次提到 {it['count']} 次。")
        if st == "reopened":
            before = shipped or {"answered": "之前在群里解答过", "known": "对应的问题单之前已关闭"}.get(
                it.get("reopened_from") or "", "之前已经处理过")
            now = (f"{before}；但对方说还有问题，所以已经重新标记为「待复核」交给开发者再看。现在还没有新的修复，"
                   "不能说已经修好" + ("；如果对方还没更新到上面说的版本，可以提醒先更新试试"
                                    if re.search(r"v\d", shipped) else ""))
        elif st == "in_progress":
            now = "正在修，还没修好，也还没发版"
        elif shipped:
            now = shipped
        elif st == "known":
            now = "已经记下并建了问题单，还没修好" + ("（不计划处理）" if "不计划处理" in fix else "")
        elif st == "answered":
            now = "之前在群里解答过"
        else:
            now = "已经记下，会自动排进处理，还没开始修"
        return f"{head}\n现在的状态：{now}。"

    def ignore(self, iid: int) -> str:
        with self._lock:
            it = self.get(iid)
            if not it:
                return f"没有 {fb_code(iid)}"
            it["status"] = "ignored"
            self._save()
            return f"{fb_code(iid)}「{it['title']}」已忽略，不再出现在摘要和群小结里"

    def fixed_in(self, tag: str) -> list[dict]:
        """对应 issue 已包含在正式版 tag 里、还没通知过的条目（修复通知用）。"""
        out = []
        for it in self.items:
            if it["status"] == "ignored" or not it.get("issue") or it.get("fixed_in") or not self.fuyu:
                continue
            try:
                s = self.fuyu.status(it["issue"])
            except Exception:
                continue
            if f"包含在 {tag}（" in s:
                out.append(it)
        return out

    def mark_fixed(self, items: list[dict], tag: str) -> None:
        with self._lock:
            for it in items:
                it["fixed_in"], it["status"] = tag, "fixed"
                it["released_in"] = tag
            self._save()

    def mark_issue(self, it: dict, number: int, agent: bool = False, local: bool = False,
                   target: str = "", mode: str = "bg") -> None:
        """/fix、/issue 开出（或对上）issue 后记下；agent=True 表示已派给修复代理。"""
        with self._lock:
            it["issue"], it["issue_score"] = number, 1
            if it["status"] in ("new", "answered"):
                it["status"] = "known"
            if agent:   # 重新派（比如补充线索后再 /fix）：清掉上一次的结果
                where = target or ("mac" if local else "cloud")
                it["agent_at"] = time.time()
                it["agent_where"] = where
                it["agent_mode"] = mode if where in ("mac", "win", "local") else "bg"
                for k in ("agent_pr", "agent_stuck", "agent_late", "agent_done"):
                    it.pop(k, None)
            self._save()

    def agent_items(self, refs: list[int]) -> list[dict]:
        """派给代理、对应 issue 在 refs 里的条目（代理出 draft PR / 没修成时通知主人用）。"""
        return [i for i in self.items if i.get("agent_at") and i.get("issue") in set(refs)]

    def agent_waiting(self) -> list[dict]:
        """派给代理、还没有结果（没出 PR、没说修不了、对应 issue 也未关闭）的条目。"""
        return [i for i in self.items if i.get("agent_at") and not i.get("agent_pr")
                and not i.get("agent_stuck") and not i.get("agent_done")
                and i["status"] != "ignored"]

    def set_fields(self, it: dict, **kw) -> None:
        with self._lock:
            it.update(kw)
            self._save()

    def claim(self, iid: int, by: str = "", branch: str = "", note: str = "") -> dict | None:
        with self._lock:
            it = self.get(iid)
            if not it:
                return None
            it["status"] = "in_progress"
            it["claimed_by"] = (by or "local-agent").strip()[:60]
            it["claimed_at"] = time.time()
            if branch:
                it["claimed_branch"] = branch.strip()[:120]
            if note:
                it["claimed_note"] = note.strip()[:300]
            self._save()
            return it

    def release(self, iid: int) -> dict | None:
        with self._lock:
            it = self.get(iid)
            if not it:
                return None
            if it.get("status") == "in_progress":
                it["status"] = "known" if it.get("issue") else "new"
            for k in ("claimed_by", "claimed_at", "claimed_branch", "claimed_note"):
                it.pop(k, None)
            self._save()
            return it

    def done(self, iid: int, pr: int | None = None, issue: int | None = None, note: str = "") -> dict | None:
        with self._lock:
            it = self.get(iid)
            if not it:
                return None
            it["status"] = "fixed"
            it["done_at"] = time.time()
            if pr:
                it["agent_pr"] = int(pr)
                it["agent_done"] = True
            if issue:
                it["issue"] = int(issue)
            if note:
                it["done_note"] = note.strip()[:300]
            self._save()
            return it

    @staticmethod
    def _regressed(it: dict, status: str) -> str:
        """关联的 issue 已在某个正式版修过，但那个版本发布两天后还有人报：返回版本号，否则空。
        多半是复发或没修全；这时不能再跟群友说「更新到最新版即可」（2026-11-26 当天报的两条被说成早已修复）。"""
        m = _FIXED_RELEASE.search(status or "")
        if not m:
            return ""
        try:
            day = time.mktime(time.strptime(m.group(2), "%Y-%m-%d"))
        except ValueError:
            return ""
        return m.group(1) if float(it.get("last_seen") or 0) >= day + REGRESS_GRACE_DAYS * 86400 else ""

    def progress(self, it: dict) -> str:
        """给主人看的进度（带 issue 编号）。"""
        if it["status"] == "reopened":
            before = self._fix_status(it) or {"fixed": f"已处理（PR #{it['agent_pr']}）" if it.get("agent_pr") else "已处理",
                                              "answered": "群里已解答"}.get(it.get("reopened_from") or "", "已处理")
            when = time.strftime("%m-%d %H:%M", time.localtime(it.get("reopened_at") or it["last_seen"]))
            return f"待复核：{when} 反馈人说还有问题（之前：{before}）"
        if it.get("issue") and self.fuyu:
            try:
                s = self.fuyu.status(it["issue"])
                again = self._regressed(it, s)
                return f"{s}；但 {again} 发布后还有人报，可能复发" if again else s
            except Exception:
                pass
        if it["status"] == "in_progress":
            who = f"（{it['claimed_by']}）" if it.get("claimed_by") else ""
            return f"正在处理中{who}"
        if it["status"] == "fixed":
            if it.get("fixed_in"):
                return f"已在 {it['fixed_in']} 修复"
            if it.get("agent_pr"):
                return f"已处理（PR #{it['agent_pr']}）"
            return "已处理，等待发版"
        return {"new": "新问题，GitHub 上还没有对应 issue", "known": "已记下", "answered": "群里已解答",
                "ignored": "已忽略"}.get(it["status"], it["status"])

    def public_state(self, it: dict) -> str:
        """给群里看的处理状态：不带 issue 编号和人名。"""
        if it["status"] == "answered":
            return "已在群里解答"
        if it["status"] == "in_progress":
            return "正在处理中"
        if it["status"] == "reopened":
            return "之前修过，这次又有人遇到，已在跟进"
        if it["status"] == "fixed":
            return f"已在 {it['fixed_in']} 修复，更新到最新版即可" if it.get("fixed_in") else "已修好，会在下个版本发布"
        if it.get("issue") and self.fuyu:
            try:
                s = self.fuyu.status(it["issue"])
            except Exception:
                s = ""
            if self._regressed(it, s):
                return "之前修过，这次又有人遇到，已在跟进"
            m = re.search(r"包含在 (v[\w.-]+)", s)
            if m:
                return f"已在 {m.group(1)} 修复，更新到最新版即可"
            if "测试版" in s and "已包含" in s:
                b = re.search(r"测试版 (v[\w.-]+)", s)
                return f"已修复，测试版 {b.group(1)} 可用，正式版即将发布" if b else "已修复，等待正式版发布"
            if "还没发版" in s:
                return "已修好，会在下个版本发布"
            if "不计划处理" in s:
                return "已记录（暂不计划处理）"
            return "已在跟进"
        return "已记录"

    def detail(self, iid: int) -> str:
        it = self.get(iid)
        if not it:
            return f"没有 {fb_code(iid)}"
        who = "、".join(r["name"] or r["wxid"] for r in it["reporters"]) or "（只有主人或 bot 提到）"
        img_cnt = len(self.image_paths(it))
        lines = [f"{fb_code(it['id'])} [{CATEGORIES[it['category']]}] {it['title']}",
                 it.get("detail") or "",
                 f"平台：{it.get('platform') or '未知'}；提到 {it['count']} 次；反馈人：{who}"
                 + (f"；附图 {img_cnt} 张" if img_cnt else ""),
                 ("环境：" + "；".join(self.env_lines(it))) if it.get("env") else "",
                 self._confirm_line(it),
                 f"首次 {time.strftime('%m-%d %H:%M', time.localtime(it['first_seen']))}，"
                 f"最近 {time.strftime('%m-%d %H:%M', time.localtime(it['last_seen']))}",
                 f"认领：{it['claimed_by']}" + (f"（分支 {it['claimed_branch']}）" if it.get("claimed_branch") else "")
                 if it.get("status") == "in_progress" and it.get("claimed_by") else "",
                 f"结单备注：{it['done_note']}" if it.get("done_note") else "",
                 "进度：" + self.progress(it),
                 self._agent_line(it)]
        if it["quotes"]:
            lines.append("原话：\n" + "\n".join("  " + q for q in it["quotes"][-5:]))
        tri = (it.get("autopilot") or {}).get("triage") or {}
        if tri:
            lines.append(f"自动驾驶分诊：{it['autopilot'].get('gate', '')}；{tri.get('root_cause') or tri.get('reason') or ''}")
            lines += [f"  {i}. {p}" for i, p in enumerate(tri.get("plan") or [], 1)]
        return "\n".join(x for x in lines if x)

    @staticmethod
    def _confirm_line(it: dict) -> str:
        st = stage(it)
        conf = it.get("confirm") or {}
        if not st and conf.get("state") != "broken":
            return ""
        rel = it.get("released_in") or it.get("fixed_in") or ""
        line = f"闭环：{STAGE_ZH.get(st, '待复核')}" + (f"（{rel}）" if rel and st != "merged" else "")
        when = lambda k: time.strftime("%m-%d %H:%M", time.localtime(float(conf[k])))  # noqa: E731
        if conf.get("state") == "asked":
            line += f"；{when('asked_at')} 已 @ 反馈人回访，等回话"
        elif conf.get("state") == "confirmed" and conf.get("at"):
            line += f"；{when('at')} 反馈人说好了"
        elif conf.get("state") == "broken" and conf.get("at"):
            line += f"；{when('at')} 回访时反馈人说还不行"
        return line

    def _agent_line(self, it: dict) -> str:
        if not it.get("agent_at"):
            return ""
        w = it.get("agent_where") or "cloud"
        fg = it.get("agent_mode") == "fg"
        where = {
            "mac": "Mac 前台修复" if fg else "Mac 本机修复",
            "local": "Mac 前台修复" if fg else "Mac 本机修复",
            "win": "Win 前台修复" if fg else "Win 本机修复",
            "cloud": "云端代理",
        }.get(w, "云端代理")
        head = f"{where}：{time.strftime('%m-%d %H:%M', time.localtime(it['agent_at']))} 派出，"
        if it.get("agent_pr"):
            pr = it["agent_pr"]
            try:
                return head + (self.fuyu.status(pr) if self.fuyu else f"PR #{pr}")
            except Exception:
                return head + f"PR #{pr}"
        if it.get("agent_stuck"):
            return head + f"没修成，查到的情况在 issue #{it['issue']} 的评论里"
        if it.get("agent_done"):
            return head + f"已完成（issue #{it['issue']} 已关闭）"
        issue_num = it.get("issue")
        if self.fuyu and issue_num:
            try:
                prs = [p for p in self.fuyu.fixes_for(issue_num) if p.get("created_at") and p.get("number")]
                if prs:
                    return head + self.fuyu.status(prs[-1]["number"])
            except Exception:
                pass
            issues_map = getattr(self.fuyu, "issues", None) or {}
            cached = issues_map.get(issue_num) or issues_map.get(str(issue_num))
            if cached and cached.get("state") == "closed":
                return head + f"已完成（issue #{issue_num} 已关闭）"
        return head + "还在修" + ("（超过 2 小时没结果，已提醒过）" if it.get("agent_late") else "")

    def listing(self, days: int = 7) -> str:
        cut = time.time() - days * 86400
        items = [i for i in self.items if i["last_seen"] >= cut and i["status"] != "ignored"]
        if not items:
            return f"最近 {days} 天没有整理出反馈。"
        items.sort(key=lambda i: -i["last_seen"])
        return f"最近 {days} 天的反馈（/fb 编号 看详情，/fix 编号 [mac|win] [fg] 修复，/ignore 编号）：\n" + "\n".join(self._line(i) for i in items[:30])

    def _line(self, it: dict) -> str:
        n = len(it["reporters"])
        heat = f"（{n} 人）" if n > 1 else ""
        if it.get("status") == "in_progress":
            who = f"({it['claimed_by']})" if it.get("claimed_by") else ""
            tag = f" → 处理中{who}" + (f" / issue #{it['issue']}" if it.get("issue") else "")
        elif it.get("status") in ("fixed", "reopened"):
            extra = f"PR #{it['agent_pr']}" if it.get("agent_pr") else (f"issue #{it['issue']}" if it.get("issue") else "")
            if it["status"] == "fixed":
                st = stage(it)
                rel = it.get("released_in") or it.get("fixed_in") or ""
                tag = (f" → {STAGE_ZH[st]}" + (f" {rel}" if st != "merged" and rel else "")
                       + (f"（{extra}）" if extra else ""))
                if (it.get("confirm") or {}).get("state") == "asked":
                    tag += "，等反馈人回话"
            else:
                tag = " → 待复核：反馈人说还有问题" + (f"（之前 {extra}）" if extra else "")
        elif it.get("issue"):
            tag = f" → issue #{it['issue']}"
        elif it["status"] == "answered":
            tag = " → 群里已解答"
        else:
            tag = " → 新"
        return f"{fb_code(it['id'])} [{CATEGORIES[it['category']]}] {it['title']}{heat}{tag}"

    # ---- 摘要与小结 ----
    def digest(self, since: float, open_only: bool = False) -> str:
        """给主人的摘要：since 之后有动静的条目。open_only：已修好、已解答的只记个数，不逐条列（设置「摘要只列没处理完的」）。"""
        items = [i for i in self.items if i["last_seen"] >= since and i["status"] != "ignored"]
        head = f"【浮屿群反馈摘要】{time.strftime('%m-%d %H:%M', time.localtime(since))} 以来"
        if not items:
            return head + "没有新的反馈。"
        done = [i for i in items if i["status"] in ("fixed", "answered")] if open_only else []
        if open_only:
            items = [i for i in items if i not in done]
            if not items:
                return head + f"有动静的 {len(done)} 条都已修好或解答，没有要你处理的。"
        tail = f"；另有 {len(done)} 条已修好或已解答，不列了" if done else ""
        out = [head + f"共 {len(items)} 条要看（/fb 编号 看原话，/ignore 编号 不再提醒{tail}）："]
        for cat, zh in CATEGORIES.items():
            group = sorted((i for i in items if i["category"] == cat), key=lambda i: -len(i["reporters"]))
            if not group:
                continue
            out.append(f"\n{zh}：")
            for i in group:
                out.append(self._line(i))
                if i.get("issue"):
                    out.append("    " + self.progress(i))
        if self.meta.get("last_error"):
            out.append(f"\n（上次整理出错：{self.meta['last_error']}）")
        return "\n".join(out)

    SUMMARY_THANKS = "有问题或想法随时在群里说，@我也行，我 24 小时在线，都会整理给作者。"

    def _summary_rows(self, day: str) -> list[tuple[str, list[tuple[str, str]]]]:
        """当天小结的内容：[(分类, [(标题, 给群里看的进度), …]), …]，空列表 = 当天没有反馈。"""
        items = [i for i in self.items if i["status"] != "ignored"
                 and (_day(i["first_seen"]) == day or _day(i["last_seen"]) == day)]
        rows = []
        for cat, zh in CATEGORIES.items():
            group = [i for i in items if i["category"] == cat]
            if group:
                rows.append((zh, [(i["title"], self.public_state(i)) for i in group]))
        return rows

    @staticmethod
    def _md_day(day: str) -> str:
        return f"{day[5:7].lstrip('0')}月{day[8:10].lstrip('0')}日"

    def group_summary(self, day: str | None = None) -> str:
        """给群里的当天小结（文字版）；没有反馈返回空串（不发）。"""
        day = day or _day()
        rows = self._summary_rows(day)
        if not rows:
            return ""
        total = sum(len(g) for _, g in rows)
        out = [f"【今日反馈小结】{self._md_day(day)}", f"今天大家提了 {total} 条反馈，都已经记下来了："]
        n = 0
        for zh, group in rows:
            out.append(f"\n{zh}")
            for t, state in group:
                n += 1
                out.append(f"{n}. {t} —— {state}")
        out.append("\n谢谢大家！" + self.SUMMARY_THANKS)
        return "\n".join(out)

    @staticmethod
    def _state_bucket(state: str) -> str:
        if state == "已在群里解答":
            return "已解答"
        if state == "正在处理中":
            return "处理中"
        if "跟进" in state:
            return "跟进中"
        if state.startswith(("已修", "已在 v")):
            return "已修好"
        return "已记录"

    def group_summary_card(self, day: str | None = None) -> tuple[str, str, int]:
        """群小结画成分享图用：(卡片 Markdown, 配图的一句话, 条数)；没有反馈返回 ("", "", 0)。
        每条标题一行、进度缩进一行；开头一行按进度归类计数。编号和文字版一致，群友说「第 5 条」能对上。"""
        day = day or _day()
        rows = self._summary_rows(day)
        if not rows:
            return "", "", 0
        total = sum(len(g) for _, g in rows)
        counts: dict[str, int] = {}
        for _, group in rows:
            for _, state in group:
                b = self._state_bucket(state)
                counts[b] = counts.get(b, 0) + 1
        tally = " · ".join(f"{k} {counts[k]}" for k in ("已修好", "处理中", "跟进中", "已解答", "已记录") if counts.get(k))
        lines = [f"今天大家提了 {total} 条反馈，都已经记下来了。", f"**{tally}**"]
        n = 0
        for zh, group in rows:
            lines += ["", f"## {zh} · {len(group)} 条"]
            for t, state in group:
                n += 1
                lines += [f"{n}. {t}", f"  - {state}"]
        lines += ["", "## 谢谢大家", self.SUMMARY_THANKS]
        caption = (f"【今日反馈小结】{self._md_day(day)}：今天 {total} 条反馈都记下了，各条进度见上图。"
                   "有问题或想法随时在群里说，@我也行。")
        return "\n".join(lines), caption, total

    def due(self, kind: str, at: str, now: float | None = None) -> bool:
        """kind = digest / group：今天到点了、还没发过、也没晚太久。"""
        hm = _parse_time(at)
        if not hm:
            return False
        now = now or time.time()
        lt = time.localtime(now)
        target = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hm[0], hm[1], 0, 0, 0, -1))
        return target <= now < target + LATE_LIMIT and self.meta.get(f"{kind}_day") != _day(now)

    def mark(self, kind: str, now: float | None = None) -> None:
        with self._lock:
            self.meta[f"{kind}_day"] = _day(now)
            self.meta[f"{kind}_at"] = now or time.time()
            self._save()

    def brief(self) -> str:
        open_ = sum(1 for i in self.items if i["status"] in ("new", "known", "reopened"))
        at = self.meta.get("classified_at")
        when = time.strftime("%m-%d %H:%M", time.localtime(at)) if at else "从未"
        err = f"；上次出错：{self.meta['last_error']}" if self.meta.get("last_error") else ""
        sc = self.stage_counts()
        cs = self.confirm_stats()
        loop = f"；已修 {sc['merged']} 合并 / {sc['released']} 发版 / {sc['confirmed']} 确认"
        if cs["asked"]:
            loop += (f"；30 天回访 {cs['asked']}：好了 {cs['confirmed']}、还不行 {cs['broken']}、"
                     f"没回 {cs['silent']}、等回复 {cs['waiting']}")
        mounted = sum(int(i.get("mounted") or 0) for i in self.items)
        if mounted:
            loop += f"；当场认出已知问题 {mounted} 次"
        return f"{len(self.items)} 条（待处理 {open_}），整理于 {when}{loop}{err}"
