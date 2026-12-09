"""用户群里什么时候开口、说什么（2026-12-07 浮屿用户交流群下午复盘）。

- 主人让浮汐答（「问问 ai」「让浮汐看看」、只 @ 浮汐，可引用那条）：马上去答那位群友；群友报问题时主人在群里，
  浮汐先让开，主人「主人没回就接」分钟没回这位群友，浮汐接着答。12-07 小云 15:28 说本地插件不能运行，
  主人 15:36 回「问问 ai」，浮汐一直让贤，到 15:55 小云 再说一句才答。
- 不是对浮汐说的话：内核自己起意的接话（随机插话、看到「你」字就接）不发；浮汐主动答疑、反馈回执里没把握的句子删掉，
  删完只剩反问的整条不发。12-07 15:01（内核 followup：主人指挥刚回过一句，小路 对小李说「你说的是哪个时钟」）、
  15:15（内核 free_chat 随机插话：「这张图我只收到缩略图」）、15:17（桥接主动答疑：分诊把 Pulse 的问题当成浮屿问题，
  没查到还是开口「手头没资料，不敢乱说」）、15:19（15:17 那句让内核开了接话窗口，小李「我试试看」又接一句猜测）。
- 群里有人问版本几点发的：附上最近几个版本的北京时间发布时刻（12-07 16:17 小俊问 beta.7 是不是凌晨 1 点发的）。
- 不说重复话：同一个群 repeat_window_s 秒内跟自己刚说过的话按字的相似度比，重复的句子删掉，整条重复就不发
  （12-07 16:17:39、16:17:47、16:17:56 三条都在说「查不到几点发的」）。
"""

from __future__ import annotations

import collections
import logging
import re
import threading
import time
from collections import Counter

from . import knowledge, messages
from .assist import BUG_Q, FEEDBACK_RE, FUYU_EXPLICIT_RE, FUYU_TOPIC_RE, append_context, strip_self_mentions

log = logging.getLogger("fuxi")

# ---------- 主人让浮汐答 ----------
_BOT = r"(?:ai|浮汐|fuxi|机器人|小助手|助手)"
_VERB = r"(?:看看|看下|看一下|瞧瞧|回答|答一下|答下|答|解答|回复|回一下|回下|回他|回她|回|说说|讲讲|处理|接一下|接下|接|查一下|查下|查)"
DELEGATE_RE = re.compile(
    rf"问一?问{_BOT}|问(?:一下|下){_BOT}|^问{_BOT}|"
    rf"(?:让|叫|请|找|交给){_BOT}(?:来|去|帮忙|帮他|帮她)?{_VERB}|"
    # 整句就是叫她干活（「浮汐看看」「浮汐你来答一下」），不认「小助手回复得还挺快」
    rf"^(?:这个|这条)?{_BOT}(?:你)?(?:来|帮忙|帮他|帮她)?{_VERB}(?:一下|下|他|她|这个|这条|吧|呗)*$",
    re.I,
)
# 只 @ 了浮汐、后面最多跟一句「看看 / 回答一下 / 你来答」
AT_ONLY_RE = re.compile(rf"(?:你)?(?:来|帮(?:他|她|忙)?)?{_VERB}?(?:他|她|这个|这条|一下)?(?:的)?(?:问题)?(?:吧|呗|啊|呀)?", re.I)
# 主人 @ 浮汐交代的正事（派 Mac、看 PR、调研……）交给主人助手，不当成「让浮汐答群友」
OWNER_CMD_RE = re.compile(r"#\d|(?<![a-z])(?:pr|mac|win|issue|fb-?\d|beta|claude|gemini|agent)(?![a-z])|"
                          r"调研|开发|部署|合并|派|发版|私发|私聊|总结|整理", re.I)
DELEGATE_LOOKBACK = 1800      # 主人说「问问 ai」时往回找半小时内群友的提问
TAKEOVER_TTL = 900
ENGAGED_SEC = 180             # 和内核 engagedMinutes=3 对齐：浮汐刚答过的人 3 分钟内接着说，算在跟她聊
ENGAGED_KINDS = ("addressed", "takeover", "continue")
_QUOTE_TAIL = re.compile(r"\n?（引用 [^\n]*? 的消息：[\s\S]*）\s*$")

# ---------- 没把握的话 ----------
HEDGE_RE = re.compile(
    r"没(?:有)?(?:相关)?资料|资料里(?:没|也没)|手头(?:确实|也)?没|不敢(?:乱说|瞎说|瞎猜|乱猜|打包票|下结论|拍板|保证|替)|"
    r"不确定|说不好|说不准|吃不准|拿不准|没把握|查不到|没查到|没找到|没翻到|找不到|看不清|没看清|看不到|不清楚|"
    r"(?:没法|无法)(?:确认|核实|确定)|不知道|没下下来|还没下"
)
GUESS_RE = re.compile(r"可能是|可能被|可能会|大概是|大概率|估计|也许|应该是|我猜|猜测|八成")
REMIND_RE = re.compile(r"提醒|闹钟|叫我")
ASK_RE = re.compile(r"[?？]\s*$|你再说|再说[下说一]|说下|说一下|发一下|贴一下|贴过来|截个图|重发|补充一下|补一下|告诉我")
_SENT_RE = re.compile(r"(?<=[。！？!?；;\n])")

# ---------- 发布时刻 ----------
RELEASE_TIME_Q = re.compile(r"几点|什么时候|啥时候|何时|哪天|几号|多久|\d+\s*(?:点|小时前|分钟前|天前)|小时前|凌晨|半夜|昨晚|"
                            r"发布时间|发版时间|发的|发布的|几时")
RELEASE_WORD_Q = re.compile(r"beta|测试版|正式版|新版|版本|发版|发布|release|\d+\.\d+\.\d+", re.I)

# ---------- 重复 ----------
_FILLER = re.compile(r"我这边|这边|我这里|这个|那个|确实|其实|就是|一下|的|了|吗|呢|吧|啊|呀|哈|嘛|你|我|他|她|它|们|是|在|也|都|还|就|这")


def _norm(s: str) -> str:
    return re.sub(r"[^0-9a-z一-鿿]", "", _FILLER.sub("", str(s or "").lower()))


def _dice(a: Counter, b: Counter) -> float:
    if not a or not b:
        return 0.0
    return 2 * sum((a & b).values()) / (sum(a.values()) + sum(b.values()))


def similarity(a: str, b: str) -> tuple[float, float]:
    """按字算的相似度（dice 系数）：(二元组, 单字)。先去掉「我这边 / 确实 / 的 / 了」这类口头词，
    换个说法的同一句话（「具体几点发的我这边查不到」「几点发的我确实查不到」）单字分也能到 0.7。"""
    na, nb = _norm(a), _norm(b)
    bi = _dice(Counter(na[i:i + 2] for i in range(len(na) - 1)), Counter(nb[i:i + 2] for i in range(len(nb) - 1)))
    return bi, _dice(Counter(na), Counter(nb))


def _sentences(text: str) -> list[str]:
    return [s for s in _SENT_RE.split(text or "") if s.strip()]


def _same(a: str, b: str) -> bool:
    bi, uni = similarity(a, b)
    return bi >= 0.6 or (bi >= 0.5 and uni >= 0.6)


def drop_repeats(bubbles: list[str], recent: list[str]) -> list[str]:
    """去掉和 recent（浮汐刚说过的话）基本重复的气泡和句子。整条像就整条不要；
    句子（10 个字以上才比，太短的「好的」「是的」不算）像就删掉这一句；删完剩不到 6 个字也整条不要。"""
    said = [r for r in recent if r and r.strip()]
    pieces = [p for r in said for p in [r] + _sentences(r)]
    out: list[str] = []
    for b in bubbles:
        if any(similarity(b, r)[0] >= 0.6 for r in said):
            continue
        sents = _sentences(b)
        keep = [s for s in sents if len(_norm(s)) < 10 or not any(_same(s, p) for p in pieces)]
        if len(keep) == len(sents):
            text = b
        else:
            text = "".join(keep).strip()
            if len(_norm(text)) < 6:
                continue
        out.append(text)
        said.append(text)
        pieces += [text] + _sentences(text)
    return out


def strip_unsure(bubbles: list[str]) -> list[str]:
    """浮汐主动开口（不是对她说的话）时：删掉「没资料 / 不确定 / 看不清」和猜测的句子；
    剩下的只是反问、让对方补充（「你再说说」「重发一下」），或者剩不到 8 个字，就整条都不说。"""
    out: list[str] = []
    for b in bubbles:
        keep = [s for s in _sentences(b) if not (HEDGE_RE.search(s) or GUESS_RE.search(s))]
        text = "".join(keep).strip()
        if text:
            out.append(text)
    useful = [s for b in out for s in _sentences(b) if not ASK_RE.search(s.strip())]
    if sum(len(_norm(s)) for s in useful) < 8:
        return []
    return out


# 群里把问题推给开发者的说法（12-07 21:30 李斯文报 GetWindowSubclass，浮汐回「记下了，转给煜哥看」「得煜哥对着代码和
# 打包清单看」「等他那边有结论再说」；那条消息没碰上带「别推给煜哥」规则的关键词，内核记忆里又有以前的说法）
_C = r"[^，,。；;！!？?\n]*"
DEFER_RE = re.compile(
    r"(?:转给|转交|转告|交给|报给|反馈给|等|得|要|让|请|由)\s*(?:一下)?\s*(?:煜哥|开发者)" + _C
    + r"|不替(?:煜哥|开发者)答应" + _C
    + r"|(?:得|要|等)(?:他|煜哥|开发者)(?:那边|来|自己)" + _C
    + r"|等(?:他|煜哥|开发者)" + _C + r"(?:结论|回复|消息|确认|看完|拍板)" + _C
)
# 这些事确实要开发者本人回，照说不删
DEFER_KEEP_RE = re.compile(r"账号|合作|商务|投诉|退款|赞助")
_CLAUSE_RE = re.compile(r"([，,。；;！!？?\n])")
_STRONG = "。；;！!？?\n"
_TAIL_JUNK = " \t，,、—-–:：但而且并然后所以"
_QUEUED_RE = re.compile(r"排进处理|自动排|自动处理|自动整理")
_LOGGED_RE = re.compile(r"记下|记上|记进|记录|记着")


def _merge_delim(prev: str, d: str) -> str:
    """删掉一句后把它的标点并给前一句：句号、问号压过逗号，换行保留。"""
    newline = "\n" in prev or d == "\n"
    punct = next((c for c in prev + d if c in _STRONG and c != "\n"), "")
    if not punct and not newline:
        return prev or d
    return punct + ("\n" if newline else "")


def strip_defer(bubbles: list[str]) -> tuple[list[str], bool]:
    """去掉群里回复中「转给煜哥 / 得煜哥看 / 等他那边有结论」这种从句（只砍从这几个字到这一小句末尾，前面
    「我记下了」这种留着）；删过的话补一句「会自动排进处理」，补在第一个被砍、前面说了「记下」的地方。
    账号、合作、商务这类照旧可以说转告开发者。"""
    out: list[str] = []
    changed, noted = False, any(_QUEUED_RE.search(b) for b in bubbles)
    for b in bubbles:
        if DEFER_KEEP_RE.search(b) or not DEFER_RE.search(b):
            out.append(b)
            continue
        parts = _CLAUSE_RE.split(b)
        items = [[parts[i], parts[i + 1] if i + 1 < len(parts) else ""] for i in range(0, len(parts), 2)]
        kept: list[list[str]] = []
        for clause, delim in items:
            m = DEFER_RE.search(clause)
            if m:
                clause = clause[:m.start()].rstrip(_TAIL_JUNK)
                if len(re.sub(r"\W", "", clause)) < 3:    # 只剩「我也」「那」这种半截
                    clause = ""
                changed = True
                if clause.strip() and not noted and _LOGGED_RE.search(clause):
                    clause += "，会自动排进处理"
                    noted = True
            if clause.strip():
                kept.append([clause, delim])
            elif kept and delim:
                kept[-1][1] = _merge_delim(kept[-1][1], delim)
        text = "".join(c + d for c, d in kept).strip().rstrip("，,、")
        if text:
            out.append(text)
    if changed and not noted and not any(_QUEUED_RE.search(b) for b in out):
        if out:
            first = out[0].rstrip("。.！!～~ ")
            out[0] = first + ("，会自动排进处理" if _LOGGED_RE.search(first) else "，已经记下，会自动排进处理")
        else:
            out = ["已经记下了，会自动排进处理"]
    return out, changed


class GroupTalkMixin:
    # ---------- 这一轮是怎么开口的 ----------
    def _note_turn(self, payload: dict, kind: str) -> None:
        """记下这条消息是 addressed（@ / 引用浮汐）、takeover（主人让答 / 主人没回接手）、continue（接着跟浮汐聊）、
        proactive（桥接主动接话）还是 quiet（桥接没叫她）。发完回复按它记「正在和谁聊」，回复前按它把关。"""
        mid = payload.get("msg_id")
        if not mid:
            return
        table = getattr(self, "_turn_kinds", None)
        if table is None:
            table = self._turn_kinds = {}
        now = time.time()
        for k in [k for k, (_, t) in list(table.items()) if now - t > 900]:
            table.pop(k, None)
        table[mid] = (kind, now)

    def _turn_kind(self, payload: dict) -> str:
        hit = (getattr(self, "_turn_kinds", None) or {}).get(payload.get("msg_id"))
        return hit[0] if hit else ""

    def _mark_replied(self, chat: str, sender: str, payload: dict) -> None:
        """浮汐在群里回了 sender：记下时间。被 @、主人让答、接着聊的才算「正在和他聊」（内核接话窗口放行看这个）。"""
        if not sender:
            return
        hit = (getattr(self, "_turn_kinds", None) or {}).pop(payload.get("msg_id"), None)
        kind = hit[0] if hit else ""
        table = getattr(self, "_bot_replied", None)
        if table is None:
            table = self._bot_replied = {}
        now = time.time()
        ent = table.setdefault((chat, sender), {"any": 0.0, "engaged": 0.0})
        ent["any"] = now
        if kind in ENGAGED_KINDS:
            ent["engaged"] = now

    def _replied_at(self, chat: str, sender: str, key: str = "any") -> float:
        return float(((getattr(self, "_bot_replied", None) or {}).get((chat, sender)) or {}).get(key) or 0.0)

    # ---------- 不是对她说的，没料别插话 ----------
    def _guard_unsolicited(self, chat: str, payload: dict, resp: dict) -> dict:
        """内核回复发出去之前把关（只管用户群）。被 @ / 引用、主人让答的照常；桥接没叫她、内核自己起意的
        （随机插话、看到「你」字接话、接话窗口）只放行「浮汐刚答过、他接着说」和直接叫她名字的；
        桥接主动接的去掉没把握的句子。"""
        if resp.get("action") != "reply" or payload.get("chat_type") != "group":
            return resp
        try:
            if not self.is_assistant_group(chat) or not self.cfg.get("unprompted_guard"):
                return resp
        except (AttributeError, KeyError):
            return resp
        kind = self._turn_kind(payload)
        if kind in ("", "addressed", "takeover", "continue", "fuyu_topic") or resp.get("commandType") \
                or REMIND_RE.search(str(payload.get("text") or "")):
            return resp   # 内核的指令回执、设提醒的确认、明确提及浮屿/浮汐的回应不拦
        who = payload.get("senderName") or "群友"
        if kind == "quiet":
            sender = payload.get("sender_id") or payload.get("user_id") or ""
            engaged = time.time() - self._replied_at(chat, sender, "engaged") <= ENGAGED_SEC
            if (engaged and not self._talking_to_other(payload)) or self._names_bot(payload):
                self._note_turn(payload, "continue")
                return resp
            log.info("产品助手 %s：%s 这条不是对浮汐说的，内核自己接的话不发：%s", self.name_of(chat), who,
                     str(resp.get("reply") or "")[:60])
            return {"action": "ignore", "reason": "不是对浮汐说的，内核自己起意的插话不发"}
        bubbles = [b for b in (resp.get("bubbles") or [resp.get("reply") or ""]) if b and b.strip()]
        kept = strip_unsure(bubbles)
        if not kept:
            log.info("产品助手 %s：主动接 %s 的话里没有确定有用的内容，不发：%s", self.name_of(chat), who,
                     " / ".join(bubbles)[:80])
            return {"action": "ignore", "reason": "主动接话没有确定有用的内容，不发"}
        if kept != bubbles:
            log.info("产品助手 %s：主动接话去掉没把握的句子：%s → %s", self.name_of(chat), " / ".join(bubbles)[:80],
                     " / ".join(kept)[:80])
            return {**resp, "bubbles": kept, "reply": "\n".join(kept)}
        return resp

    def _guard_defer(self, chat: str, payload: dict, resp: dict) -> dict:
        """用户群里的回复（被 @ 的也算）不把问题推给开发者：去掉「转给煜哥 / 等煜哥看」，补「会自动排进处理」。"""
        if resp.get("action") != "reply" or payload.get("chat_type") != "group" or resp.get("commandType"):
            return resp
        try:
            if not self.is_assistant_group(chat) or not self.cfg.get("no_defer_guard"):
                return resp
        except (AttributeError, KeyError):
            return resp
        bubbles = [b for b in (resp.get("bubbles") or [resp.get("reply") or ""]) if b and b.strip()]
        kept, changed = strip_defer(bubbles)
        if not changed:
            return resp
        log.info("产品助手 %s：回复里去掉推给开发者的话：%s → %s", self.name_of(chat), " / ".join(bubbles)[:80],
                 " / ".join(kept)[:80])
        return {**resp, "bubbles": kept, "reply": "\n".join(kept)}

    @staticmethod
    def _names_bot(payload: dict) -> bool:
        """没 @，但这句话里直接叫了浮汐的名字（「浮汐你说呢」）。引用的原话里出现的不算。"""
        text = _QUOTE_TAIL.sub("", str(payload.get("text") or ""))
        names = [n for n in (payload.get("self_names") or []) if n and len(n) >= 2] + ["浮汐", "fuxi"]
        return any(re.search(re.escape(n.split(" - ")[0]), text, re.I) for n in names)

    # ---------- 版本发布时刻 ----------
    def _release_time_facts(self, payload: dict) -> str:
        """群里在问某个版本几点 / 哪天发的（引用的公告也算）：附上最近几个版本的北京时间发布时刻。"""
        text = str(payload.get("text") or "")
        if not (RELEASE_TIME_Q.search(text) and RELEASE_WORD_Q.search(text)):
            return ""
        fy = getattr(self, "fuyu", None)
        try:
            rows = fy.release_times(6) if fy is not None and callable(getattr(fy, "release_times", None)) else ""
        except Exception as e:
            log.debug("取版本发布时刻失败：%s", e)
            rows = ""
        if not isinstance(rows, str) or not rows.strip():
            return ""
        return ("【浮屿最近几个版本的发布时刻（GitHub Release 记录，已换成北京时间；这是本轮刚查到的，可以直接说）】\n" + rows
                + "\n有人问几点、哪天发的就照这个说；这里没有的版本直说查不到，别编「我查了一下」「仓库记录显示」这类出处。")

    # ---------- 主人让浮汐答 ----------
    def _owner_delegates(self, chat: str, payload: dict, batch: list) -> bool:
        """主人在用户群里让浮汐去答群友（「问问 ai」「让浮汐看看」、只 @ 浮汐，可引用那条）：把那位群友最近的话
        当成 @ 了浮汐重新处理一遍，返回 True（主人这句不再交给主人助手和内核）。找不到要答的群友返回 False。"""
        if payload.get("chat_type") != "group" or not batch:
            return False
        try:
            if not self.is_assistant_group(chat):
                return False
        except (AttributeError, KeyError):
            return False
        masters = set(getattr(self, "masters", None) or [])
        last = batch[-1]
        if last.sender not in masters:
            return False
        bare = "\n".join(m.text for m in batch if m.sender == last.sender)
        clean = re.sub(r"[\s，,。.!！~～?？、…]+", "", strip_self_mentions(bare, payload.get("self_names")))
        if len(clean) > 24 or OWNER_CMD_RE.search(clean):
            return False
        if not (DELEGATE_RE.search(clean) or (payload.get("at_me") and AT_ONLY_RE.fullmatch(clean))):
            return False
        msgs = self._delegate_target(chat, batch)
        if not msgs:
            return False
        memo_ = getattr(self, "memo", None)
        if memo_ is not None:   # 主人这句没交给内核：补记，内核答群友时知道是主人让它答的
            memo_.user_said(chat, payload.get("text") or bare, uid=last.sender, name=payload.get("senderName") or "")
        who = msgs[-1].sender
        name = self.name_of(who)
        if self._on_it(chat, who, msgs[-1].create_time):
            log.info("产品助手 %s：主人让浮汐答 %s，这条已经在答 / 答过了", self.name_of(chat), name)
            return True
        log.info("产品助手 %s：主人让浮汐答 %s 的问题（%d 条）", self.name_of(chat), name, len(msgs))
        self._takeover(chat, msgs, "owner_asked")
        return True

    def _delegate_target(self, chat: str, batch: list) -> list:
        """主人让答的是谁的哪几条：引用了谁就是谁（从被引用的那条起）；没引用就找半小时内最后一位说过话的群友，
        他最近几条里得有提问或报问题。"""
        masters = set(getattr(self, "masters", None) or [])
        last = batch[-1]
        quote = next((m.quote for m in reversed(batch) if getattr(m, "quote", None)), {}) or {}
        qs = quote.get("sender") or ""
        if qs and (qs == getattr(self, "self_wxid", "") or qs in masters):
            return []
        reader = getattr(self, "reader", None)
        if reader is None:
            return []
        try:
            hist = reader.history(chat, int(last.create_time) - DELEGATE_LOOKBACK)
        except Exception as e:
            log.debug("读群记录失败：%s", e)
            return []
        if not isinstance(hist, (list, tuple)):
            return []
        mine_ids = {m.msg_id for m in batch}
        before = [m for m in hist if m.msg_id not in mine_ids and m.create_time <= last.create_time
                  and not m.is_self and m.sender and m.type not in ("system", "pat")]
        if qs:
            who = qs
            msgs = [m for m in before if m.sender == who]
            qt = str(quote.get("text") or "").strip()
            at = next((i for i in range(len(msgs) - 1, -1, -1)
                       if qt and (msgs[i].text.strip() == qt or (len(qt) >= 6 and qt[:20] in msgs[i].text))), None)
            if at is not None:
                msgs = msgs[at:]
            return msgs[-4:]
        # 没引用：最近一位在提问 / 报问题的群友（后面别人插的「哈哈」不算），取他那一阵说的几条
        ask = next((m for m in reversed(before) if m.sender not in masters and _asks(m)), None)
        if ask is None:
            return []
        msgs = [m for m in before if m.sender == ask.sender and m.create_time >= ask.create_time - 600]
        return msgs[-4:]

    def _on_it(self, chat: str, who: str, since: float) -> bool:
        took = float((getattr(self, "_takeover_at", None) or {}).get((chat, who)) or 0.0)
        return self._replied_at(chat, who) >= since or (took >= since and time.time() - took < TAKEOVER_TTL)

    def _takeover(self, chat: str, msgs: list, reason: str) -> None:
        """把群友的几条消息当成 @ 了浮汐重新处理一遍（按重启补回的方式走 _dispatch，内核不会当成重复消息丢掉）。"""
        now = time.time()
        table = getattr(self, "_takeovers", None)
        if table is None:
            table = self._takeovers = {}
        for k in [k for k, (_, t) in list(table.items()) if now - t > TAKEOVER_TTL]:
            table.pop(k, None)
        for m in msgs:
            table[m.msg_id] = (reason, now)
        who = msgs[-1].sender
        took = getattr(self, "_takeover_at", None)
        if took is None:
            took = self._takeover_at = {}
        took[(chat, who)] = now
        (getattr(self, "_owner_waits", None) or {}).pop((chat, who), None)
        pool = getattr(self, "pool", None)
        if pool is not None:
            pool.submit(self._dispatch, chat, list(msgs), None, None, True)

    def _take_takeover(self, payload: dict) -> str:
        table = getattr(self, "_takeovers", None) or {}
        hits = [table.pop(mid, None) for mid in (payload.get("_mids") or [])]
        hits = [h for h in hits if h]
        return hits[0][0] if hits else ""

    def _assist_takeover(self, chat: str, payload: dict, q: str, reason: str) -> None:
        """主人让答 / 主人没顾上：按群友 @ 了浮汐处理（查资料、答不上就直说），附上为什么是她来答。"""
        payload["at_me"] = True
        owner = self._owner_label()
        name = payload.get("senderName") or "这位群友"
        if reason == "owner_asked":
            note = (f"{owner}在群里让你来回答{name}刚才的问题（就是这条）。直接回答{name}，按下面查到的资料说；"
                    f"资料里没有的就直说没查到，请他补充用的是 Windows 还是 Mac 和诊断信息，别编原因，"
                    f"也别说「转给{owner}」（是{owner}让你来答的）。")
        else:
            mins = int(self.cfg.get("owner_wait_min") or 0)
            note = (f"{name}在群里报了个问题，{owner}在群里但 {mins} 分钟没顾上回他，你来接：按下面查到的资料答；"
                    "资料里没有就直说没查到，请他补充用的是 Windows 还是 Mac 和诊断信息，别编原因。")
        append_context(payload, note)
        payload["_takeover"] = reason   # 给 _handoff / _unknown_note 看，答完就删，不进内核
        try:
            self._assist_addressed(chat, payload, q)
        finally:
            payload.pop("_takeover", None)
        payload["fuxi_thinking"] = True
        log.info("产品助手 %s：%s，接 %s 的问题", self.name_of(chat),
                 "主人让浮汐答" if reason == "owner_asked" else "主人没顾上", name)

    def _owner_label(self) -> str:
        masters = getattr(self, "masters", None) or []
        try:
            owner = self.name_of(masters[0]).split(" - ")[0].strip() if masters else ""
        except Exception:
            owner = ""
        return owner if owner and not owner.startswith("wxid_") else "开发者"

    # ---------- 主人在群里但没顾上回 ----------
    def _wait_owner(self, chat: str, payload: dict, q: str, msg_ts: float | None) -> None:
        """主人在群里时群友报问题（没 @ 谁）：浮汐先让开，owner_wait_min 分钟后主人还没回这位群友就接。"""
        try:
            mins = int(self.cfg.get("owner_wait_min") or 0)
        except (AttributeError, KeyError, TypeError, ValueError):
            return
        sender = payload.get("sender_id") or payload.get("user_id") or ""
        if mins <= 0 or not sender or sender in set(getattr(self, "masters", None) or []):
            return
        if self._talking_to_other(payload):
            return
        text = str(payload.get("text") or "")
        # 像在报问题或明确问浮屿：带图在问，或者说坏了 / 提建议 / 提到浮屿并带着问句或图（「我没遇到过卡顿」这种聊天不算）
        reported = bool(FEEDBACK_RE.search(q) or BUG_Q.search(q) or FUYU_EXPLICIT_RE.search(q))
        if not ("[图片]" in text or knowledge.is_question(q)) or not (reported or "[图片]" in text):
            return
        waits = getattr(self, "_owner_waits", None)
        if waits is None:
            waits = self._owner_waits = {}
        key = (chat, sender)
        if key in waits:
            return   # 已经在等了，按第一条算
        since = float(msg_ts or time.time())
        waits[key] = {"since": since, "name": payload.get("senderName") or ""}
        t = threading.Timer(max(1.0, since + mins * 60 - time.time()), self._owner_wait_fire, (chat, sender))
        t.daemon = True
        t.start()
        log.info("产品助手 %s：%s 报的问题先等主人回，%d 分钟没回浮汐就接", self.name_of(chat),
                 payload.get("senderName") or sender, mins)

    def _owner_wait_fire(self, chat: str, sender: str) -> bool:
        """等到点了：主人回过这位群友、浮汐已经答过、暂停或静默中就算了；否则接他从报问题起说的几条。返回是否接了。"""
        ent = (getattr(self, "_owner_waits", None) or {}).pop((chat, sender), None)
        if not ent or getattr(self, "paused", False) or self._is_group_silenced(chat):
            return False
        since = float(ent["since"])
        name = ent.get("name") or self.name_of(sender)
        if self._on_it(chat, sender, since):
            log.info("产品助手 %s：%s 的问题浮汐已经接了，不再等主人", self.name_of(chat), name)
            return False
        try:
            hist = self.reader.history(chat, int(since) - 60)
        except Exception as e:
            log.debug("读群记录失败：%s", e)
            return False
        if not isinstance(hist, (list, tuple)):
            return False
        if self._owner_answered(chat, hist, sender, since):
            log.info("产品助手 %s：主人回过 %s 了，浮汐不接", self.name_of(chat), name)
            return False
        msgs = [m for m in hist if m.sender == sender and not m.is_self and m.create_time >= since - 60
                and m.type not in ("system", "pat")][-4:]
        if not msgs or not self._worth_taking(chat, name, msgs):
            return False
        log.info("产品助手 %s：%s 的问题主人 %s 分钟没回，浮汐接", self.name_of(chat), name,
                 self.cfg.get("owner_wait_min"))
        self._takeover(chat, msgs, "owner_late")
        return True

    def _worth_taking(self, chat: str, name: str, msgs: list) -> bool:
        """接之前让分诊看一眼是不是浮屿的问题（让开时没分诊过）：别把群友聊别的软件也接过来。
        分诊不可用时，带图、提到浮屿或像在报 bug 才接。"""
        cache = getattr(self, "media_cache", None) or {}
        parts = []
        for m in msgs:
            seen = cache.get(f"image:{chat}:{m.media}") if m.type == "image" and m.media else ""
            parts.append(f"{m.text}（图片内容：{seen}）" if seen else m.text)
        q = "\n".join(parts)
        plan = self._triage_proactive(chat, {"senderName": name}, q)
        if plan is not None:
            if plan["action"] in ("answer", "ack_feedback") or (plan["action"] == "chat" and FUYU_EXPLICIT_RE.search(q)):
                return True
            if FUYU_EXPLICIT_RE.search(q) and knowledge.is_question(q):
                return True
            log.info("产品助手 %s：%s 那条分诊判 %s，主人没回也不接", self.name_of(chat), name, plan["action"])
            return False
        return any(m.type == "image" for m in msgs) or bool(FUYU_TOPIC_RE.search(q) or FEEDBACK_RE.search(q))

    def _owner_answered(self, chat: str, hist: list, user: str, since: float) -> bool:
        """since 之后主人回过 user 吗：引用了他、@ 了他，或者紧接着他说的一句没 @ 别人的话（「问问 ai」这种不算）。"""
        masters = set(getattr(self, "masters", None) or [])
        names = {self.name_of(user)}
        try:
            names.add(self.reader.member_name(chat, user) or "")
        except Exception:
            pass
        names = {n for n in names if n and not n.startswith("wxid_")}
        prev = ""
        for m in hist:
            if m.is_self or not m.sender or m.type in ("system", "pat"):
                continue
            if m.create_time >= since and m.sender in masters:
                ats = messages.at_users(m.source)
                quoted = (m.quote or {}).get("sender") or ""
                if quoted == user or user in ats or any(f"@{n}" in (m.text or "") for n in names):
                    return True
                if not quoted and not ats and "@" not in (m.text or "") and prev == user \
                        and not DELEGATE_RE.search(re.sub(r"\s+", "", m.text or "")):
                    return True
            prev = m.sender
        return False


def _asks(m) -> bool:
    text = getattr(m, "text", "") or ""
    return (getattr(m, "type", "") == "image" or knowledge.is_question(text)
            or bool(BUG_Q.search(text)) or bool(FEEDBACK_RE.search(text)))


class SaidLog:
    """每个群浮汐最近发出去的话（只留几十秒），给「不说重复话」比对。"""

    def __init__(self, keep: int = 20):
        self._d: dict[str, collections.deque] = {}
        self.keep = keep

    def add(self, chat: str, text: str, now: float | None = None) -> None:
        self._d.setdefault(chat, collections.deque(maxlen=self.keep)).append((now or time.time(), text))

    def recent(self, chat: str, window: float, now: float | None = None) -> list[str]:
        now = now or time.time()
        return [t for ts, t in list(self._d.get(chat) or []) if now - ts <= window]
