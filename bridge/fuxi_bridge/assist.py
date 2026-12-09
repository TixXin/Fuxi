"""产品助手：产品助手群里被 @ / 被回复时附上浮屿资料和仓库信息，答不上转人工；
未 @ 时按浮屿相关性分层主动接话（能答上的提问高概率、普通聊浮屿低频带冷却）；有人问源码时直接回仓库地址。"""

from __future__ import annotations

import concurrent.futures as cf
import json
import logging
import os
import random
import re
import threading
import time

from . import feedback, knowledge, profiles, selfstate
from .sending import SendJob

log = logging.getLogger("fuxi")

VERSION_Q = re.compile(r"版本|新版|更新|升级|发版|最新|release|changelog|v\d+\.\d+", re.I)
RELEASE_DETAIL_Q = re.compile(r"介绍|总结|汇总|更新了|新版本|新版|changelog|更新内容|更新说明|有什么变化|亮点|改了啥|加了啥|v\d+\.\d+", re.I)
RESEARCH_Q = re.compile(
    r"介绍|总结|汇总|changelog|更新了|新版本|新版|版本|功能|变化|亮点|怎么|如何|为什么|为啥|"
    r"能不能|可以|有没有|支持|哪里|在哪|修复|修了|进度|bug|报错|插件|设置|快捷键|代理|同步|反馈|#\d+|v\d+\.\d+",
    re.I,
)
TAG_RE = re.compile(r"\b(v\d+\.\d+(?:\.\d+)?(?:-[a-z0-9.]+)?)\b", re.I)
BUG_Q = re.compile(r"修(了|好|复)|bug|问题|没反应|不行|不了|不能|看不到|打不开|闪退|崩|卡|报错|失败|异常|不显示|没效果", re.I)
EXPLAIN_Q = re.compile(r"解释|说明|干啥|什么意思|原因|弹窗|权限|钥匙串|keychain|报错|异常|凭据|credential|源码", re.I)
SOURCE_Q = re.compile(r"源码|源代码|开源|source ?code|代码在哪", re.I)
SELF_WORK_Q = re.compile(
    r"(?:你|浮汐|机器人|助手).{0,10}(?:干了?啥|做了?啥|忙了?啥|干了?什么|做了?什么|忙什么|弄了?啥|搞了?啥|"
    r"战绩|实绩|成绩|工作|查岗|本事|能力|会干嘛|能干嘛|会做啥|能做啥|干嘛了|在忙啥)|"
    r"^(?:今天|最近|这几天|今晚|昨晚)?(?:都)?(?:干了?啥|做了?啥|忙了?啥|干了?什么|做了?什么|忙什么)|"
    r"(?:你|浮汐).{0,14}(?:提|建|开|修)\s*(?:issue|pr|bug)|"
    r"(?:自动|自动驾驶).{0,10}(?:修|分诊|发版|合|pr|issue)",
    re.I,
)
GROUP_CAP_TRIGGER_RE = re.compile(r"issue|艾特|@|浮汐|自动|反馈|\bpr\b", re.I)
GROUP_CAPABILITY_GUARD = (
    "【浮汐真实能力与公开群保密须知】你是浮屿的 AI 助手浮汐：群友在群里直接发言或 @ 你反馈问题与建议，你会自动整理归档；"
    "后台自动驾驶流水线会自动分诊定位源码、自动在 GitHub 脱敏创建 Issue、在隔离沙盒写代码跑测试并提 PR、随测试版发版后回群通知。"
    "严禁说「我没法直接建 issue」这类过时说法，也绝对不要在公开群里透露 `/开issue`、`/做`、`/合并` 等仅限私聊的内部遥控指令！"
)
# 用户群里要开口的每一轮都和【群里说话的规矩】一起带（12-07 21:30「安装报错是什么原因」没碰上 GROUP_CAP_TRIGGER_RE，
# 浮汐又说「转给煜哥看」；以前的规矩里还写着「说我跟煜哥说一声」）
NO_DEFER_RULE = (
    "【群里不推给开发者】问题和建议不用等开发者拍板：别说「转给煜哥 / 等煜哥看 / 得煜哥对着代码看 / 等他那边有结论 / "
    "不替煜哥答应」，说已经记下、会自动排进处理（自动分诊、开 issue、修好随版本发布后回群通知），有【已核对】进度就按进度说。"
    "只有账号、合作、商务、投诉这类必须开发者本人回的事，才说会转告开发者。"
)
# 未 @ 时判定「明确提到浮屿/浮汐」的词：只要是关于 fuyu / fuxi 的，没 @ 也回
FUYU_EXPLICIT_RE = re.compile(r"浮屿|fuyu|浮汐|fuxi", re.I)
FUXI_NAME_RE = re.compile(r"浮汐|fuxi", re.I)
# 未 @ 时判定「明显在聊浮屿」的词；纯通用词（如「更新」「截图」）不放这里，避免把日常聊天误当成浮屿话题
FUYU_TOPIC_RE = re.compile(
    r"浮屿|fuyu|灵动岛|上岛|岛上|岛屿实验室|贴图|文件架|暂存架|cc-?connect|浮汐|fuxi|\bv0\.\d+",
    re.I,
)
# 群友在用户群里报 bug / 反馈视觉与交互问题 / 提建议时的典型表达（即便没写出「浮屿」二字也能认出）
FEEDBACK_RE = re.compile(
    r"小问题|新问题|有[一]?个问题|有问题|bug|报错|闪退|崩溃|卡死|卡顿|打不开|用不了|没反应|不显示|看不到|没效果|不生效|异常|失灵|"
    r"过期|失效|无效|不见了|消失|出不来|莫名其妙|乱码|"
    r"错位|重叠|阴影|压暗|闪烁|遮挡|穿透|不和谐|任务栏.{0,12}(问题|阴影|压暗|挡|偏|歪|显示)|"
    r"建议|希望(能|可以)?|能不能|可以加个|想要个|提个建议|反馈|提个?需求|太小|太大|缩回|不好用|不方便|难用|忍了很久",
    re.I,
)
FEEDBACK_ACK_COOLDOWN = 120
OWNER_DUP_SEC = 600            # 给主人的同一条提醒 10 分钟内只发一次
FB_SENDER_ACK_SEC = 600        # 同一位群友 10 分钟内只回执一次（分几条补充细节时别每条都回）
TALK_WINDOW = 3600             # 主动开口的额度按最近一小时算
TALK_MIN = 3                   # 群里没人说话时也留几句的额度（欢迎、修好的回访之类）
FB_FOLLOWUP_COOLDOWN = 600     # 同一位群友追问反馈，10 分钟内只主动答一次
FOLLOWUP_WINDOW = 180          # 浮汐刚问过某群友问题后，3 分钟内同人回答自动续接
FOLLOWUP_MAX_TURNS = 1         # 最多自动续接 1 轮，防刷屏抢话
OWNER_YIELD_SEC = 180          # 主人在群里刚发过言的 3 分钟内，未 @ 浮汐的普通群消息主动让贤
CONTEXT_LIMIT = 3000           # 每轮注入到 fuxi_context（不落盘历史）的字符上限
CLOSING_ACK_RE = re.compile(
    r"^(?:好[的滴呀啊啦耶]?|行[吧的呀]?|嗯+[嗯呀啊]?|哦+[哦呀]?|ok|okay|收到|明白|了解|知道了|"
    r"谢+谢[啦呀啊]?|多谢|感谢[啦呀]?|辛苦[了啦]?|太好了|赞|棒|是的|对[的呀啊]?|确实|牛[的逼]?|6+|"
    r"哈+|呵+|嘿+|👍|🙏|👌|\[[^\]]{1,8}\])+[。！!~～\s]*$",
    re.I,
)
ISSUE_NUM_RE = re.compile(r"#(\d{1,6})")
# 群里赶她闭嘴/退场的常见表达（与内核 canned.js 保持一致，用来在桥接侧同步静默期，防止未 @ 主动触发误破静默）
DISMISS_DIRECT_RE = re.compile(
    r"闭嘴|滚蛋|滚开|滚出去|你滚|^滚[吧啊呀了嘛哦]*$|走开|退下|一边去|别说了|别吵|别接话|别插嘴|没你事|不用你了|安静点?$"
)
DISMISS_THIRD_RE = re.compile(
    r"(让|叫|把|喊|请)(?:她|它|这货|机器人|浮汐|fuxi)(?:赶紧|快点|马上)?(?:滚|闭嘴|安静|别说话|少说话|别接话|别插嘴|别吵|走开|退下)",
    re.I,
)
SILENCE_SEC = 600

TRIAGE_SYSTEM = """你是「浮屿（Fuyu，桌面效率悬浮岛软件）」用户交流群的智能分诊器，帮 AI 助手浮汐（Fuxi）决定要不要对当前这条【未 @ 浮汐】的群消息开口。

判断原则（关于浮屿 Fuyu / 浮汐 Fuxi 的消息都要积极回应；无关闲聊和别的软件保持克制）：
1. action="answer"（关于浮屿或浮汐的提问）：
   - 群友在请教浮屿怎么用、有没有某个功能/快捷键/设置、为什么某功能没反应、版本更新、插件怎么开发调试，或询问浮汐的能力/工作进展（即使没写出「浮屿」二字），且群里还没人回答。
   - 同时给出精炼的检索关键词 query（去掉寒暄和无关词，如「全局快捷键 打开 面板」「微信 通知 显示内容」「插件 开发者调试」）。
2. action="ack_feedback"（关于浮屿的 bug / 体验吐槽 / 建议）：
   - 群友发出了【全新的】浮屿 bug 反馈、交互体验吐槽（如通知悬停太短、框口太小、缩回太快、界面错位等，即便没写「浮屿」二字）或功能建议（前面几条里开发者和浮汐都还没接住过），需要浮汐温和简短地接一下。
3. action="chat"（聊浮屿 Fuyu 或浮汐 Fuxi）：
   - 群友在讨论、夸奖、评价、感叹或提及浮屿（Fuyu）或浮汐（Fuxi）本身（即使不是提问也不是 bug 反馈），没被 @ 也要自然搭一两句。
4. action="ignore"（仅限与浮屿/浮汐无关的消息）：
   - 与浮屿/浮汐无关的日常闲聊、开玩笑、纯表情包、简短附和（是的/对/收到/谢谢/确实/统一/大部分吧/牛的）。
   - 开发者（煜哥）刚刚正在群里和这位群友直接互动，或者已经回复了这条话题。
   - 这位群友刚刚报过 bug/建议且浮汐已经回过「记下了」，现在对方只是顺着补充细节/发截图/闲聊几句（后台反馈库会自动静默收集，不要每条都重复回「收到我记下了」）。
   - 明确在跟别的普通群友说话，与浮屿/浮汐无关。
   - 问的是别的软件（Pulse、Fences、uTools 之类，不是浮屿）怎么用、怎么设置，或者在问群里某个人他那边的情况：即使是问句也 ignore。

只输出一行合法 JSON，不要解释、不要 markdown 围栏：
{"action":"ignore|answer|ack_feedback|chat","query":"检索词或空串","reason":"不超过15字的理由"}"""

CATALOG_SYSTEM = """你在帮浮屿（桌面悬浮岛软件）用户群答疑挑文档。
给你用户问题和一个编号文档目录，挑出最可能直接回答这个问题的 1~2 个编号（用英文逗号分隔）。
如果目录里没有任何文档能回答这个问题，只输出 0。不要输出任何解释。"""

RESEARCH_SYSTEM = """你是「浮汐」（浮屿 / Fuyu 桌面悬浮岛软件的 AI 助手）的【只读资料调研器】。
你的任务是：在回答用户前，决定是否需要调用只读工具去查真实资料（版本更新日志、使用文档、Issue/PR 进度、近期反馈），避免空口瞎编或画大饼。

可用只读工具（每轮最多 3 个）：
1. get_release_notes: {"tag":""} — 获取浮屿指定版本（如 "v0.3.15"、"v0.3.15-beta.5"）或最新版本的完整更新说明（changelog）。若最近群消息刚提到某个新版本号（如刚发了 v0.3.15 公告），必须把该 tag 传进去！缓存没有时会自动从 GitHub 即时拉取。
2. search_docs: {"query":"关键词"} — 按关键词检索浮屿用户使用文档与常见问答。
3. read_doc: {"index":1} — 按下面「文档目录」里的编号读取整篇用户文档或 FAQ。
4. search_issues: {"query":"","number":0} — 查指定编号（number>0）或按关键词查浮屿 GitHub issue/PR 修复进度。
5. list_feedback: {"query":""} — 查近期群里已记录的未处理/处理中反馈列表（可带关键词过滤）。
6. get_my_work_status: {} — 查询浮汐（你自己）今天与近 7 天的真实工作记录（收集整理的群反馈统计、自动驾驶已分诊/自动建 Issue/自动写代码合入的 PR 与测试版、夜间自进化复盘、正在后台攻克的任务及自身能力）。当有人问「你今天干了啥/忙啥/做了什么/查岗/你会干嘛/能不能建 issue」时必调！

规则：
- 如果这是闲聊、打招呼、纯情绪、或不需要查任何资料就能答的简单话，输出：{"calls":[]}
- 如果对方问你今天/最近干了啥、忙什么、修了啥或你有什么能力，优先调用 get_my_work_status。
- 如果对方问新版本介绍/更新了什么/某个版本号，优先调用 get_release_notes（并从上下文提取准确 tag）。
- 如果对方问怎么用/有没有某功能/设置项/快捷键/报错排查，结合文档目录调用 read_doc 或 search_docs（不要盲目瞎猜）。
- 如果对方问某个 bug 修了没、进度如何、#编号，调用 search_issues 或 list_feedback。
- 只输出一行合法 JSON，不要解释、不要 markdown 围栏：
  {"calls":[{"tool":"工具名","args":{...}}],"need_handoff":false}
  （当这是第二轮、且已查过相关工具仍确定没有任何资料能回答该问题时，输出 {"calls":[],"need_handoff":true}）"""

# 资料里没答案时的默认说法：问题和建议都会自动进整理和自动驾驶，不再说「转给开发者 / 等煜哥」（12-07 主人：要全自动）
UNKNOWN_LOGGED = ("浮屿资料与仓库里暂未查到这个问题的直接答案：坦诚直说目前没有对应资料，严禁猜测编造原因；"
                  "告诉对方这条已经记进群反馈，会自动整理、排进处理，别说转给开发者或等煜哥。")

NO_PROMISE_RULE = (
    "【回复硬约束】只根据上面工具查到的真实内容回答；查不到的就坦诚直说目前没有资料，严禁编造。"
    "涉及版本、功能是否已上线、bug 是否已修复或排期时，以本轮工具查到的最新资料为准，不要采信可能已过时的历史聊天记忆。"
    "查不到就说查不到，别编出处（「我查了一下」「仓库记录显示…」），联网搜到的网页也不是浮屿仓库的记录。"
    "资料（文档、版本说明、常见问答）里写着已经有的功能就按已经有答；聊天里开发者说「要做 / 在调研」的是还没有的新东西，"
    "两者别混为一谈。"
    "绝对不要答应「我去 release 页翻齐再写给你」「我一会儿查完再发给你」这类无法兑现的后续承诺。"
)

# 主人私聊 / 主人 @ 的每一轮都带：她这一轮说完就结束了，没有谁会在背后「跑完再发你」
OWNER_NO_PROMISE_RULE = (
    "【回复硬约束】你没有后台任务，这条回复发出去就结束了：不会有「跑完 / 查完 / 整理好再私发你」「稍后给你」「开跑」这种后续。"
    "当场给得出的就当场给；给不出的直说，并问主人要不要派给 Mac 上的 Claude 去办（主人回「好」才会真的开始）。"
    "上面「浮汐实时自身状态」里列出来的能力和数据都是真的，别说自己查不到、看不了、没接口。"
)


def strip_self_mentions(text: str, self_names: list[str] | None) -> str:
    """去掉消息里 @ 机器人自己的片段（不区分大小写，且吃掉 `@浮汐 - Fuxi\\u2005` 整段群名片）。"""
    q = str(text or "")
    names = [n.strip() for n in (self_names or []) if n and str(n).strip()]
    if not names:
        return q.strip()
    lows = [n.lower() for n in names]

    def _drop_u2005(m: re.Match) -> str:
        body = m.group(1).lower()
        return " " if any(n in body for n in lows) else m.group(0)

    q = re.sub(r"@([^\u2005\n]{1,40})\u2005", _drop_u2005, q)
    for n in sorted(names, key=len, reverse=True):
        q = re.sub(rf"@{re.escape(n)}(?:\s*[-–—]\s*\S+)?", " ", q, flags=re.I)
    return re.sub(r"\s+", " ", q).strip()


def append_context(payload: dict, *blocks: str, limit: int = CONTEXT_LIMIT) -> None:
    """把当轮系统参考资料/行为提示追加到 payload['fuxi_context']（绝不污染 payload['text'] 和聊天历史）。"""
    parts = [str(payload.get("fuxi_context") or "").strip()]
    parts.extend(str(b or "").strip() for b in blocks if b and str(b).strip())
    merged = "\n\n".join(p for p in parts if p)
    if not merged:
        return
    if len(merged) > limit:
        merged = merged[:limit - 1].rstrip() + "…"
    payload["fuxi_context"] = merged


def _extract_json(raw: str) -> dict | None:
    m = re.search(r"\{[\s\S]*\}", raw or "")
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


class AssistMixin:
    def _source_asked(self, payload: dict) -> bool:
        """有人直接问 bot 的源码（私聊，或群里 @ / 引用 bot）。问浮屿开不开源的不算。"""
        if not self.cfg.get("source_url"):
            return False
        if payload["chat_type"] == "group" and not (payload.get("at_me") or payload.get("reply_to_bot")):
            return False
        text = payload["text"]
        for n in payload.get("self_names") or []:
            text = text.replace(f"@{n}", " ")
        return bool(SOURCE_Q.search(text)) and not re.search(r"浮屿|fuyu", text, re.I) and len(text.strip()) <= 40

    # ---------- 产品助手 ----------
    def is_assistant_group(self, chat: str) -> bool:
        groups = self.cfg.get("assistant_groups")
        return bool(groups) and chat.endswith("@chatroom") and (chat in groups or self.name_of(chat) in groups)

    @staticmethod
    def _talking_to_other(payload: dict) -> bool:
        """未 @ bot 时，对方是否在 @ 别人或引用回复别人的消息。"""
        if payload.get("at_other"):
            return True
        if payload.get("reply_to_user_id") and not payload.get("reply_to_bot"):
            return True
        self_names = {n.lower() for n in (payload.get("self_names") or []) if n}
        for name in payload.get("mentioned_names") or []:
            if name and name.lower() not in self_names:
                return True
        return False

    def _fuyu_cooldown_ok(self, chat: str, cooldown: float) -> bool:
        if cooldown <= 0:
            return True
        table = getattr(self, "_fuyu_proactive_at", None) or {}
        last = table.get(chat, 0.0)
        return not last or (time.monotonic() - last) >= cooldown

    def _mark_fuyu_proactive(self, chat: str) -> None:
        table = getattr(self, "_fuyu_proactive_at", None)
        if table is None:
            table = {}
            self._fuyu_proactive_at = table
        table[chat] = time.monotonic()

    def _is_group_silenced(self, chat: str) -> bool:
        table = getattr(self, "_group_silenced_until", None) or {}
        return time.monotonic() < table.get(chat, 0.0)

    def _update_group_silence(self, chat: str, payload: dict, q: str) -> None:
        """同步群里「闭嘴/滚」触发的静默期，防止未 @ 的主动插话把静默意外打破。"""
        table = getattr(self, "_group_silenced_until", None)
        if table is None:
            table = {}
            self._group_silenced_until = table
        addressed = bool(payload.get("at_me") or payload.get("reply_to_bot"))
        clean = q.strip(" ，,。.!！~～、…")
        dismissed = (addressed and bool(DISMISS_DIRECT_RE.search(clean))) or bool(DISMISS_THIRD_RE.search(clean))
        if dismissed:
            table[chat] = time.monotonic() + SILENCE_SEC
            log.info("产品助手 %s：检测到退场指令，%d 秒内暂停主动插话", self.name_of(chat), SILENCE_SEC)
        elif addressed:
            masters = getattr(self, "masters", None) or []
            if payload.get("sender_id") in masters or payload.get("user_id") in masters:
                table.pop(chat, None)

    def _wait_qa_yield(self, chat: str, seq_before: int | None, delay: float, sender: str = "") -> bool:
        """主动答疑前先观察 delay 秒；期间若群里已有新消息（别人/主人接了话）或被暂停，返回 True 表示让贤。
        给了 sender 时只看别人发的（本人接着补一张截图不算有人接话）。"""
        if delay <= 0 or seq_before is None:
            return False
        seq_map = getattr(self, "_chat_msg_seq", None)
        if seq_map is None:
            return False
        seq_log = (getattr(self, "_chat_seq_log", None) or {}).get(chat) if sender else None

        def newer() -> bool:
            if seq_log is not None:
                return any(n > seq_before and who != sender for n, who in list(seq_log))
            return seq_map.get(chat, 0) > seq_before

        if newer():
            return True
        deadline = time.monotonic() + delay
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return newer() or bool(getattr(self, "paused", False))
            time.sleep(min(0.5, left))
            if newer() or getattr(self, "paused", False):
                return True

    def _owner_recently_active(self, chat: str) -> bool:
        """主人在群里最近 OWNER_YIELD_SEC 秒内刚发过言（非 @ 机器人），助手主动让贤不抢话。"""
        table = getattr(self, "_owner_active_at", None) or {}
        last = float(table.get(chat, 0.0) or 0.0)
        return bool(last and (time.time() - last) < OWNER_YIELD_SEC)

    def _search_with_catalog(self, q: str, k: int = 4, budget: int = 1200, allow_catalog: bool = True) -> list:
        """先 BM25 粗筛，再按需用目录选文档补召回（解决 BM25 漏召回，如「插件调试」「全局快捷键」）。"""
        hits = []
        if hasattr(self, "knowledge"):
            try:
                hits = self.knowledge.search(q, k=k, budget=budget)
            except Exception as e:
                log.warning("资料检索出错：%s", e)
                hits = []
        if hits:
            return self._judge(q, hits)
        if not allow_catalog or not hasattr(self, "knowledge") or not hasattr(self.knowledge, "catalog"):
            return []
        return self._catalog_pick(q, budget=budget, k=min(k, 3))

    def _catalog_pick(self, q: str, budget: int = 1200, k: int = 3) -> list:
        """BM25 没命中时，让轻量模型从紧凑的文档目录里挑 1~2 篇相关文档，再做一次相关性验证。"""
        cat = self.knowledge.catalog()
        if not cat:
            return []
        listing = "\n".join(f"[{i}] {label}" for i, (_, label) in enumerate(cat, 1))
        pool = cf.ThreadPoolExecutor(max_workers=1)
        try:
            out = pool.submit(self.kernel.complete, CATALOG_SYSTEM, f"问题：{q}\n\n目录：\n{listing}", 30).result(timeout=15)
        except Exception as e:
            log.debug("目录选文档出错，跳过：%s", e)
            return []
        finally:
            pool.shutdown(wait=False)
        nums = [int(n) for n in re.findall(r"\d+", str(out or "")) if 1 <= int(n) <= len(cat)]
        if not nums:
            return []
        keys = [cat[i - 1][0] for i in dict.fromkeys(nums[:2])]
        cand = self.knowledge.fetch_catalog_keys(keys, query=q, budget=budget, k=k)
        if not cand:
            return []
        log.info("产品助手目录补召回：%s → %s", q[:24], "、".join(c.title[:20] for c in cand))
        return self._judge(q, cand)

    def _recent_group_lines(self, chat: str, limit: int = 6) -> list[str]:
        """取群里最近几条消息给分诊模型看上下文（读不到返回空列表）。"""
        reader = getattr(self, "reader", None)
        if reader is None or not hasattr(reader, "history"):
            return []
        masters = set(getattr(self, "masters", None) or [])
        try:
            hist = reader.history(chat, int(time.time() - 900))[-limit:]
        except Exception:
            return []
        lines: list[str] = []
        for m in hist:
            if getattr(m, "is_self", False):
                who = "浮汐(机器人)"
            elif getattr(m, "sender", "") in masters:
                who = f"{self.name_of(m.sender)}(开发者/主人)"
            else:
                who = self.name_of(m.sender) if getattr(m, "sender", "") else "群友"
            txt = " ".join(str(getattr(m, "text", "") or "").split())[:140]
            if txt:
                lines.append(f"- {who}：{txt}")
        return lines

    def _triage_proactive(self, chat: str, payload: dict, q: str) -> dict | None:
        """对未 @ 的群消息做轻量上下文分诊；返回 dict(action, query, reason)，模型不可用/非 JSON 时返回 None 走规则兜底。"""
        if not hasattr(self, "kernel") or not hasattr(self.kernel, "complete"):
            return None
        recent = self._recent_group_lines(chat, limit=6)
        sender = payload.get("senderName") or "群友"
        prompt_parts = []
        if recent:
            prompt_parts.append("最近群聊上下文：\n" + "\n".join(recent))
        prompt_parts.append(f"当前待判断消息（未 @ 浮汐）：\n{sender}：{q[:400]}")
        pool = cf.ThreadPoolExecutor(max_workers=1)
        try:
            raw = pool.submit(self.kernel.complete, TRIAGE_SYSTEM, "\n\n".join(prompt_parts), 160).result(timeout=12)
        except Exception as e:
            log.debug("群消息分诊超时/出错，回退规则：%s", e)
            return None
        finally:
            pool.shutdown(wait=False)
        plan = _extract_json(str(raw or ""))
        if not plan:
            return None
        action = str(plan.get("action") or "").strip().lower()
        if action not in ("ignore", "answer", "ack_feedback", "chat"):
            return None
        query = str(plan.get("query") or "").strip()[:80]
        reason = str(plan.get("reason") or "").strip()[:40]
        log.info("产品助手分诊 %s [%s]：%s（%s）", self.name_of(chat), sender, action, reason or query or "-")
        return {"action": action, "query": query, "reason": reason}

    def _recent_tag_hint(self, text: str, recent_lines: list[str] | None = None) -> str:
        """从当前消息或最近几条聊天记录里找最近提到的版本号（如刚发的 v0.3.15 公告）。"""
        m = TAG_RE.search(text or "")
        if m:
            return m.group(1)
        for line in reversed(recent_lines or []):
            m = TAG_RE.search(line)
            if m:
                return m.group(1)
        return ""

    def _exec_readonly_tool(self, tool: str, args: dict, catalog: list[tuple[str, str]],
                            recent_lines: list[str] | None = None, sender: str = "") -> tuple[str, bool]:
        """执行单个只读查询工具，返回 (输出文本, 是否查到有效信息)。绝不做任何写操作。"""
        if tool == "get_release_notes":
            fuyu = getattr(self, "fuyu", None)
            if fuyu is None or not hasattr(fuyu, "release_notes"):
                return ("仓库同步模块未启用", False)
            tag = str(args.get("tag") or "").strip()
            if not tag:
                tag = self._recent_tag_hint("", recent_lines)
            try:
                out = fuyu.release_notes(tag=tag, limit=1600, fetch_missing=True)
            except Exception as e:
                log.warning("只读工具 get_release_notes 出错：%s", e)
                return (f"拉取版本说明失败：{e}", False)
            found = "暂未找到" not in out and "还没有同步到" not in out
            return (out, found)

        if tool == "search_docs":
            kb = getattr(self, "knowledge", None)
            query = str(args.get("query") or "").strip()
            if kb is None or not query:
                return ("未提供检索关键词", False)
            try:
                hits = kb.search(query, k=3, budget=1200)
            except Exception as e:
                log.warning("只读工具 search_docs 出错：%s", e)
                return (f"文档检索出错：{e}", False)
            if not hits:
                return ("按关键词未直接命中文档（可改用文档目录里的 read_doc 编号读取）", False)
            return (knowledge.render(hits), True)

        if tool == "read_doc":
            kb = getattr(self, "knowledge", None)
            if kb is None or not hasattr(kb, "fetch_catalog_keys") or not catalog:
                return ("文档目录不可用", False)
            try:
                idx = int(args.get("index") or 0)
            except (TypeError, ValueError):
                return ("无效的文档编号", False)
            if not (1 <= idx <= len(catalog)):
                return (f"编号 {idx} 超出目录范围（1~{len(catalog)}）", False)
            key, label = catalog[idx - 1]
            chunks = kb.fetch_catalog_keys([key], query=str(args.get("query") or ""), budget=1200, k=3)
            if not chunks:
                return (f"文档「{label}」内容为空", False)
            return (knowledge.render(chunks), True)

        if tool == "search_issues":
            fuyu = getattr(self, "fuyu", None)
            if fuyu is None:
                return ("仓库同步模块未启用", False)
            try:
                num = int(args.get("number") or 0)
            except (TypeError, ValueError):
                num = 0
            if num > 0:
                try:
                    st = fuyu.status(num)
                except Exception as e:
                    return (f"查询 #{num} 失败：{e}", False)
                return (st, "不在缓存里" not in st)
            query = str(args.get("query") or "").strip()
            if not query:
                return ("未提供 issue 检索词", False)
            try:
                matches = fuyu.find(query, k=3)
            except Exception as e:
                return (f"搜索 issue 失败：{e}", False)
            lines = [fuyu.status(it["number"]) for score, it in matches if score >= 0.35]
            if not lines:
                return ("未在仓库缓存里找到匹配的 issue/PR", False)
            return ("\n".join(lines), True)

        if tool == "list_feedback":
            fb = getattr(self, "feedback", None)
            if fb is None:
                return ("反馈库未启用", False)
            query = str(args.get("query") or "").strip().lower()
            items = [it for it in getattr(fb, "items", []) if it.get("status") not in ("ignored", "fixed")]
            items.sort(key=lambda it: float(it.get("last_seen") or 0), reverse=True)
            if query:
                # 和认已知问题同一套相似度，再加上这位群友自己刚报过的（12-07 20:32「顶部滚动切换」字面对不上 FB-70
                # 「页头滚动切页」，浮汐说成「没查到记录、转给煜哥」）；拿不到就退回字面包含
                try:
                    filtered = list(fb.search(query, sender=sender))
                except (TypeError, AttributeError):
                    filtered = [it for it in items
                                if query in (it.get("title") or "").lower() or query in (it.get("detail") or "").lower()]
                if not filtered:
                    # 以前没对上也拿最近 5 条凑数、算「查到了」，没 @ 时主动答疑就带着不相干的反馈开口
                    return (f"近期群反馈里没有和「{query}」相关的", False)
                items = filtered
            lines = []
            for it in items[:8]:
                st = fb.progress(it) if hasattr(fb, "progress") else (it.get("status") or "")
                lines.append(f"- FB-{it.get('id')} [{it.get('status')}] {it.get('title')}（{st}）")
            if not lines:
                return ("近期没有未处理的群反馈", True)
            return ("\n".join(lines), True)

        if tool == "get_my_work_status":
            return (self._format_bot_work_status(), True)

        return (f"不支持的只读工具：{tool}", False)

    def _format_bot_work_status(self) -> str:
        """汇总浮汐自身今日/近 7 天真实工作实绩与当前能力（脱敏、适合群聊和私聊直接参考）。"""
        now = time.time()
        parts: list[str] = [
            "1. 自身定位与能力：24 小时在群里答疑、自动收集整理群反馈；接入全链路自动驾驶系统（自动分诊群反馈与 GitHub Issue、"
            "自动脱敏建 Issue、隔离沙盒写代码补测试、提 PR 与 CI 自愈、跟进测试版发布回群通知，每晚自动复盘沉淀 LESSONS.md 工程规则）。"
        ]
        fuyu = getattr(self, "fuyu", None)
        if fuyu is not None and callable(getattr(fuyu, "version_brief", None)):
            try:
                vb = fuyu.version_brief()
                if vb:
                    parts.append(f"2. 当前浮屿最新版本：{vb}")
            except Exception:
                pass
        fb = getattr(self, "feedback", None)
        fb_items = [it for it in (getattr(fb, "items", None) or []) if isinstance(it, dict) and it.get("status") != "ignored"]
        if fb_items:
            day_cnt = sum(1 for it in fb_items if float(it.get("last_seen") or 0) > now - 86400)
            wk = [it for it in fb_items if float(it.get("first_seen") or it.get("last_seen") or 0) > now - 7 * 86400]
            wk_done = sum(1 for it in wk if it.get("status") == "fixed" or it.get("fixed_in")
                          or (it.get("autopilot") or {}).get("stage") in ("merged", "released"))
            parts.append(f"3. 群反馈整理统计：近 24 小时跟进 {day_cnt} 条；近 7 天共整理 {len(wk)} 条群反馈，其中已修好/合入 {wk_done} 条。")

        ap_mgr = getattr(self, "autopilot", None)
        if ap_mgr is not None:
            try:
                all_items = list(fb_items)
                if callable(getattr(ap_mgr, "_all_gh_views", None)):
                    all_items.extend(ap_mgr._all_gh_views())
                triaged_24h, shipped, active = [], [], []
                for it in all_items:
                    ap = (it.get("autopilot") or {}) if it.get("source") != "github" else (
                        ap_mgr.ap(it) if callable(getattr(ap_mgr, "ap", None)) else (it.get("autopilot") or {})
                    )
                    if not isinstance(ap, dict) or not ap:
                        continue
                    code = f"GH-{it['id']}" if it.get("source") == "github" else f"FB-{it['id']}"
                    title = str(it.get("title") or "")[:36]
                    if float(ap.get("triaged_at") or 0) > now - 86400:
                        triaged_24h.append(f"{code}「{title}」")
                    st = ap.get("stage")
                    if st in ("merged", "released") and float(ap.get("merged_at") or ap.get("released_at") or ap.get("finished_at") or 0) > now - 7 * 86400:
                        rel_tag = ap.get("released_in") or ""
                        shipped.append(f"{code}「{title}」（PR #{ap.get('pr')}" + (f"，已发 {rel_tag}" if rel_tag else "，已合并") + "）")
                    elif st in ("pr", "running", "approved") or (st == "stuck" and float(ap.get("finished_at") or 0) > now - 86400):
                        iss_no = it["id"] if it.get("source") == "github" else (it.get("issue") or ap.get("issue"))
                        tag_txt = f"PR #{ap['pr']} 待审/合入" if st == "pr" and ap.get("pr") else (
                            f"Issue #{iss_no} 后台编码推进中" if iss_no else "排队处理中"
                        )
                        active.append(f"{code}「{title}」（{tag_txt}）")
                if triaged_24h:
                    parts.append("4. 近 24 小时自动分诊分析：" + "、".join(triaged_24h[:6]))
                if shipped:
                    parts.append("5. 近期自动驾驶已完成修复合入：" + "；".join(shipped[:5]))
                if active:
                    parts.append("6. 当前正在后台推进的任务：" + "；".join(active[:5]))
                if callable(getattr(ap_mgr, "health_metrics", None)):
                    hm = ap_mgr.health_metrics(now)
                    if hm.get("prs_24h") or hm.get("avg_cycle_min_7d"):
                        parts.append(
                            f"7. 自动化吞吐与效率：近 24 小时开出 PR {hm.get('prs_24h', 0)} 个、合入 {hm.get('merged_24h', 0)} 个"
                            + (f"，近 7 天单任务平均交付耗时 {hm['avg_cycle_min_7d']} 分钟" if hm.get("avg_cycle_min_7d") else "")
                        )
                meta = getattr(ap_mgr, "meta", None) or {}
                nl = meta.get("nightly_last") if isinstance(meta, dict) else None
                if isinstance(nl, dict) and nl.get("event") == "opened" and float(nl.get("at") or 0) > now - 3 * 86400:
                    parts.append(f"8. 夜间自进化复盘：已自动总结案例更新 LESSONS.md（{nl.get('pr_url') or ''}）")
            except Exception as e:
                log.debug("汇总自动驾驶工作状态出错：%s", e)
        return "\n".join(parts)

    def _research_readonly(self, chat: str, q: str, sender: str = "") -> tuple[list[str], bool, bool] | None:
        """轻量只读 Tool-Use 调研（最多 2 轮，每轮最多 3 个只读调用）。
        返回 (工具结果段列表, 是否查到有效信息, 是否明确建议转人工)；
        模型不可用或返回非 JSON 时返回 None，让调用方无缝回退到旧 BM25 逻辑。"""
        if not hasattr(self, "kernel") or not hasattr(self.kernel, "complete"):
            return None
        recent = self._recent_group_lines(chat, limit=6)
        kb = getattr(self, "knowledge", None)
        catalog = kb.catalog() if kb is not None and hasattr(kb, "catalog") else []
        cat_text = "\n".join(f"[{i}] {label}" for i, (_, label) in enumerate(catalog, 1)) if catalog else "（空）"
        ver_brief = ""
        if hasattr(self, "fuyu") and hasattr(self.fuyu, "version_brief"):
            try:
                ver_brief = self.fuyu.version_brief()
            except Exception:
                pass

        base_parts = [f"当前时间：{time.strftime('%Y-%m-%d %H:%M')}"]
        if ver_brief:
            base_parts.append(f"当前本地缓存版本：{ver_brief}")
        if recent:
            base_parts.append("最近聊天上下文（只读参考）：\n" + "\n".join(recent))
        base_parts.append("浮屿用户文档目录（供 read_doc 按编号读取）：\n" + cat_text)
        base_parts.append(f"当前用户消息：\n{q[:500]}")

        evidence: list[str] = []
        any_found = False
        need_handoff = False
        seen_calls: set[str] = set()

        for rnd in range(2):
            prompt = "\n\n".join(base_parts)
            if evidence:
                prompt += "\n\n上一轮工具已查到的结果：\n" + "\n\n".join(evidence)
                prompt += "\n\n如果以上信息已够回答或确定查不到，请输出 {\"calls\":[],\"need_handoff\":false或true}；如需换工具补充查询，再输出 calls。"
            pool = cf.ThreadPoolExecutor(max_workers=1)
            try:
                raw = pool.submit(self.kernel.complete, RESEARCH_SYSTEM, prompt, 260).result(timeout=12)
            except Exception as e:
                log.debug("只读调研第 %d 轮超时/出错：%s", rnd + 1, e)
                return (evidence, any_found, need_handoff) if evidence else None
            finally:
                pool.shutdown(wait=False)
            plan = _extract_json(str(raw or ""))
            if not plan or "calls" not in plan or not isinstance(plan.get("calls"), list):
                return (evidence, any_found, need_handoff) if evidence else None
            if plan.get("need_handoff") is True:
                need_handoff = True
            calls = plan["calls"][:3]
            if not calls:
                break
            round_found = False
            for c in calls:
                if not isinstance(c, dict):
                    continue
                tool = str(c.get("tool") or "").strip()
                args = c.get("args") if isinstance(c.get("args"), dict) else {}
                sig = f"{tool}:{json.dumps(args, sort_keys=True, ensure_ascii=False)}"
                if sig in seen_calls:
                    continue
                seen_calls.add(sig)
                res, ok = self._exec_readonly_tool(tool, args, catalog, recent_lines=recent, sender=sender)
                log.info("产品助手只读工具 %s(%s) → %s（%d 字）", tool, json.dumps(args, ensure_ascii=False)[:60],
                         "命中" if ok else "未命中", len(res))
                if ok:
                    round_found = True
                    any_found = True
                evidence.append(f"【工具查询：{tool}】\n{res[:1600]}")
            # 第一轮已经查到有效内容就直接交给回复模型，省一轮延迟；没查到才给第二轮换路子
            if round_found:
                break

        docs = self._docs_backstop(q, {s.split(":", 1)[0] for s in seen_calls})
        if docs:
            evidence.insert(0, docs)
            any_found = True
        return (evidence, any_found, need_handoff)

    def _docs_backstop(self, q: str, called: set[str]) -> str:
        """调研器没翻文档时（问「能不能 / 支不支持」常被当成提需求，只查 issue 和反馈），自己按关键词补查一次文档，
        让模型筛过能答的才附上。12-07 16:11 小新问自选股能不能加首页组件，调研器只调了 search_issues、list_feedback，
        浮汐把早就有的首页组件答成「还在调研」。"""
        kb = getattr(self, "knowledge", None)
        if kb is None or called & {"search_docs", "read_doc"} or not (knowledge.is_question(q) or RESEARCH_Q.search(q)):
            return ""
        try:
            hits = kb.search(q, k=2, budget=900)
        except Exception as e:
            log.debug("补查文档出错：%s", e)
            return ""
        hits = self._judge(q, hits) if hits else []
        if not hits:
            return ""
        log.info("产品助手补查文档：%s → %s", q[:24], "、".join(h.title[:20] for h in hits))
        return "【工具查询：search_docs（补查文档）】\n" + knowledge.render(hits)

    def _assist(self, chat: str, payload: dict) -> None:
        """产品助手处理（所有参考资料与行为提示只写入 payload['fuxi_context']，绝不污染 payload['text']）：
        1) 私聊：聊到浮屿 / 仓库 / #issue 时顺手附资料和仓库动态（不转人工）；
        2) 产品助手群被 @ / 被回复：非寒暄时优先走只读 Tool-Use 调研，查完直接带着真实资料回答；
        3) 产品助手群未被 @：主人活跃时主动让贤；对非噪音消息优先走轻量上下文分诊，决定 ignore / answer / ack_feedback / chat。
        """
        seq_before = payload.pop("_chat_seq", None)
        boot_catchup = bool(payload.pop("_boot_catchup", False))
        msg_ts = payload.pop("_msg_ts", None)
        followup_img = bool(payload.pop("_followup_img", False))
        q = strip_self_mentions(payload["text"], payload.get("self_names"))
        self._inject_self_state(chat, payload, q)
        if payload.get("chat_type") == "private":
            self._assist_private(chat, payload, q)
            return
        if not self.is_assistant_group(chat):
            return
        payload["fuxi_assistant"] = True
        self._update_group_silence(chat, payload, q)
        if GROUP_CAP_TRIGGER_RE.search(q):
            append_context(payload, GROUP_CAPABILITY_GUARD)
        facts = self._release_time_facts(payload)   # 内核自己接话（接话窗口）时也要有，所以不看走哪条路
        if facts:
            append_context(payload, facts)
        takeover = self._take_takeover(payload)
        if takeover:
            self._assist_takeover(chat, payload, q, takeover)
            kind = "takeover"
        elif payload.get("at_me") or payload.get("reply_to_bot"):
            self._assist_addressed(chat, payload, q)
            kind = "addressed"
        else:
            self._assist_proactive(chat, payload, q, seq_before, boot_catchup=boot_catchup,
                                   msg_ts=msg_ts, followup_img=followup_img)
            if payload.get("_followup_turn"):
                kind = "continue"
            elif payload.pop("_fuyu_direct", False):
                kind = "fuyu_topic"
            elif payload.get("at_me"):
                kind = "proactive"
            else:
                kind = "quiet"
        self._note_turn(payload, kind)
        # 要开口（带了资料 / 被 @ 说了句正经话）才附上群里的规矩；「谢谢」「哈哈」不加料
        if payload.get("fuxi_context") or ((payload.get("at_me") or payload.get("reply_to_bot")) and len(q) >= 4):
            append_context(payload, self._group_manners(), NO_DEFER_RULE)

    def _group_manners(self) -> str:
        """用户群里每一轮都带：怎么称呼开发者、管理命令不外露、话短（2026-11-24～12-06 群聊复盘）。"""
        masters = getattr(self, "masters", None) or []
        try:
            owner = self.name_of(masters[0]).split(" - ")[0].strip() if masters else ""
        except Exception:
            owner = ""
        owner = owner if owner and not owner.startswith("wxid_") else "开发者"
        return (f"【群里说话的规矩】这是公开的用户群：称呼开发者用「{owner}」，绝不叫「主人」；群友看不到也用不了管理和遥控命令"
                "（/ 开头的命令、换码、白名单、设置、自动驾驶指令），别跟群友讲这些；"
                f"也不要向非{owner}透露{owner}的私聊派单、内部开发任务或远程 Agent 会话进度；"
                "一两句话说完，颜文字写在句子里，别单独发一条，报喜或正常回复时别配哭泣（😭）或掀桌颜文字。"
                "反馈和 issue 的状态你在群里改不了，别说「我划掉了」「我关了」「标成已解决」，说已经记下、会自动排进处理。"
                "群友之间聊的、不是问你的，没有确定有用的信息就别插嘴；查不到就说查不到，别编「我查了一下」这类出处；"
                f"{owner}说「要做」的是还没有的东西，别和资料里已经有的功能混为一谈。")

    def _is_addressed_msg(self, m) -> bool:
        """群友这条消息是不是明确 @ 了浮汐或引用了浮汐。"""
        wxid = getattr(self, "self_wxid", "") or ""
        quote = getattr(m, "quote", None) or {}
        if wxid and quote.get("sender") == wxid:
            return True
        src = str(getattr(m, "source", "") or "")
        if wxid and "atuserlist" in src and wxid in src:
            return True
        txt = str(getattr(m, "text", "") or "")
        if "@" in txt:
            names: list[str] = ["浮汐", "fuxi"]
            try:
                fn = getattr(self, "self_names", None)
                if callable(fn):
                    names = list(fn(getattr(m, "chat", ""))) + names
            except Exception:
                pass
            low = txt.lower()
            if any(f"@{n.lower()}" in low for n in names if n):
                return True
        return False

    def _talk_budget_ok(self, chat: str) -> bool:
        """没被 @ 时主动开口的额度：最近一小时浮汐主动开口的轮次不超过群友发言数的 group_talk_ratio%（至少留 TALK_MIN 轮）。
        只计主动开口轮次：单次回复拆出的连续多气泡合并算 1 轮；被 @/引用后的被动回复与欢迎新人消息不占主动额度。"""
        ratio = int(self.cfg.get("group_talk_ratio") or 0)
        reader = getattr(self, "reader", None)
        if ratio <= 0 or reader is None:
            return True
        try:
            hist = reader.history(chat, int(time.time() - TALK_WINDOW))
        except Exception:
            return True
        if not isinstance(hist, (list, tuple)):
            return True
        theirs = sum(1 for m in hist if not getattr(m, "is_self", False) and getattr(m, "type", "") not in ("system", "pat"))
        proactive_turns = 0
        last_self_ts: float | None = None
        last_user_msg = None
        saw_system = False
        for m in hist:
            mtype = getattr(m, "type", "")
            ts = float(getattr(m, "create_time", 0) or 0)
            if not getattr(m, "is_self", False):
                last_self_ts = None
                if mtype == "system":
                    saw_system = True
                elif mtype != "pat":
                    last_user_msg = m
                    saw_system = False
                continue
            # 同一轮连续多气泡（中间无他人发言，间隔 <= 30 秒）合并算 1 轮
            if last_self_ts is not None and 0 <= ts - last_self_ts <= 30:
                last_self_ts = ts
                continue
            last_self_ts = ts
            txt = str(getattr(m, "text", "") or "")
            # 欢迎新人消息不占主动开口额度
            if saw_system and "欢迎" in txt:
                saw_system = False
                continue
            # 被 @ / 引用触发的被动回复（180 秒内）不占主动开口额度
            if last_user_msg is not None and self._is_addressed_msg(last_user_msg):
                user_ts = float(getattr(last_user_msg, "create_time", 0) or 0)
                if not ts or not user_ts or 0 <= ts - user_ts <= 180:
                    last_user_msg = None
                    continue
            last_user_msg = None
            proactive_turns += 1
        return proactive_turns < max(TALK_MIN, -(-theirs * ratio // 100))

    def _fb_sender_ok(self, chat: str, sender: str) -> bool:
        table = getattr(self, "_fb_sender_at", None) or {}
        last = table.get((chat, sender), 0.0)
        return not last or time.monotonic() - last >= FB_SENDER_ACK_SEC

    def _mark_fb_sender(self, chat: str, sender: str) -> None:
        table = getattr(self, "_fb_sender_at", None)
        if table is None:
            table = self._fb_sender_at = {}
        table[(chat, sender)] = time.monotonic()

    def _inject_self_state(self, chat: str, payload: dict, q: str) -> None:
        """主人私聊和主人 @ 的每一轮都附上实时自身状态 + 不许空头承诺；
        群里非主人 @ 浮汐、且在问她干了啥 / 能做啥时只给公开子集。"""
        try:
            if selfstate.owner_turn(self, payload):
                append_context(payload, selfstate.build(self, owner=True), OWNER_NO_PROMISE_RULE)
            elif (payload.get("chat_type") == "group"
                  and (payload.get("at_me") or payload.get("reply_to_bot") or FUXI_NAME_RE.search(q))
                  and len(q) >= 2 and SELF_WORK_Q.search(q)):
                append_context(payload, selfstate.build(self, owner=False))
        except Exception as e:
            log.warning("注入自身状态失败：%s", e)

    def _assist_private(self, chat: str, payload: dict, q: str) -> None:
        """私聊聊到浮屿 / 仓库 / #编号 / 自身工作实绩时顺手附上动态或相关资料（不触发转人工）。"""
        if len(q) < 2:
            return
        if SELF_WORK_Q.search(q):
            append_context(
                payload,
                "【浮汐自身真实工作记录与状态（按此如实自然回答，不要瞎编未做的事）】\n" + self._format_bot_work_status(),
                NO_PROMISE_RULE,
            )
            payload["fuxi_thinking"] = True
            return
        if not (FUYU_TOPIC_RE.search(q) or ISSUE_NUM_RE.search(q)):
            return
        if RESEARCH_Q.search(q):
            res = self._research_readonly(chat, q)
            if res is not None:
                evidence, any_found, _ = res
                if evidence:
                    append_context(payload, *evidence, NO_PROMISE_RULE)
                    payload["fuxi_thinking"] = True
                    return
        hits = []
        if hasattr(self, "knowledge"):
            try:
                hits = self.knowledge.search(q, k=2, budget=800)
            except Exception as e:
                log.warning("私聊资料检索出错：%s", e)
        notes, _ = self._fuyu_notes(q, recent_lines=self._recent_group_lines(chat, limit=4))
        if not notes and re.search(r"浮屿|fuyu", q, re.I) and hasattr(self, "fuyu"):
            try:
                if self.fuyu.latest():
                    notes.append(self.fuyu.version_brief())
            except Exception:
                pass
        blocks: list[str] = []
        if hits:
            blocks.append("以下是浮屿相关说明资料（仅作参考）：\n" + knowledge.render(hits))
        if notes:
            blocks.append("浮屿仓库最新情况（仅作事实参考）：\n" + "\n".join(notes))
        if blocks:
            append_context(payload, *blocks, NO_PROMISE_RULE)
            log.info("私聊 %s：附上浮屿参考（%d 段资料/%d 条仓库）", self.name_of(chat), len(hits), len(notes))

    def _assist_addressed(self, chat: str, payload: dict, q: str) -> None:
        # 群友只是 @ 了浮汐说「谢谢 / 好的 / 哈哈」或空 @：不查资料，避免无关文档糊脸
        if len(q) < 2 or CLOSING_ACK_RE.match(q):
            return
        if SELF_WORK_Q.search(q):
            append_context(
                payload,
                "【浮汐自身真实工作记录与状态（对方在问你干了啥或你的能力，请按以下真实战报自然、自信地回答，"
                "别谦虚说没干正经事，也不要翻过时的旧版本记录）】\n" + self._format_bot_work_status(),
                GROUP_CAPABILITY_GUARD,
                NO_PROMISE_RULE,
            )
            payload["fuxi_thinking"] = True
            return
        sender = payload.get("sender_id") or payload.get("user_id") or ""
        reporting = bool(BUG_Q.search(q) or FEEDBACK_RE.search(q)) or self._recent_reporter(sender)
        known = self._known_issue(chat, payload, q) if reporting else ""
        if known:
            append_context(payload, known)
        is_q = knowledge.is_question(q) or bool(EXPLAIN_Q.search(q))
        want_research = is_q or bool(RESEARCH_Q.search(q))
        if want_research:
            res = self._research_readonly(chat, q, sender=sender)
            if res is not None:
                evidence, any_found, need_handoff = res
                if any_found:
                    append_context(payload, *evidence, NO_PROMISE_RULE)
                    payload["fuxi_thinking"] = True
                    return
                if need_handoff or (evidence and is_q):
                    append_context(
                        payload,
                        *evidence,
                        self._unknown_note(payload, UNKNOWN_LOGGED),
                        NO_PROMISE_RULE,
                    )
                    self._handoff(chat, payload, q)
                    payload["fuxi_thinking"] = True
                    return
                # 调研器明确判断 calls=[]（纯闲聊/无需查资料）：不再强塞 BM25 噪音
                return
        # 调研器不可用（超时或单元测试 mock）时回退到规则 + BM25 流程
        recent = self._recent_group_lines(chat, limit=6)
        hits = self._search_with_catalog(q, allow_catalog=is_q)
        notes, sure = self._fuyu_notes(q, recent_lines=recent)
        blocks: list[str] = []
        if hits:
            blocks.append(
                "以下是浮屿的说明资料，回答问题时以它为准；如果资料主题和对方问的弹窗、报错或具体代码对不上，"
                "严禁硬套或编造，直接说不确定、需要查源码，这条已经记进群反馈了：\n" + knowledge.render(hits)
            )
            log.info("产品助手 %s：附上 %d 段资料（%s）", self.name_of(chat), len(hits), "、".join(h.title[:20] for h in hits))
        if notes:
            blocks.append("浮屿仓库的最新情况，回答版本、修没修时参考；开发记录未必就是对方说的问题，对不上就别提：\n" + "\n".join(notes))
            log.info("产品助手 %s：附上仓库信息 %d 条", self.name_of(chat), len(notes))
        if not hits and not sure and is_q:
            blocks.append(self._unknown_note(payload, UNKNOWN_LOGGED))
            self._handoff(chat, payload, q)
        if blocks:
            append_context(payload, *blocks, NO_PROMISE_RULE)
        if hits or notes or is_q:
            payload["fuxi_thinking"] = True

    def _fb_cooldown_ok(self, chat: str) -> bool:
        table = getattr(self, "_fuyu_fb_at", None) or {}
        last = table.get(chat, 0.0)
        return not last or (time.monotonic() - last) >= FEEDBACK_ACK_COOLDOWN

    def _mark_fb_ack(self, chat: str) -> None:
        table = getattr(self, "_fuyu_fb_at", None)
        if table is None:
            table = {}
            self._fuyu_fb_at = table
        table[chat] = time.monotonic()

    def _note_group_reply(self, chat: str, payload: dict, resp: dict, was_followup: bool = False) -> None:
        """记录产品助手群里浮汐刚回复过的非主人群友，仅在浮汐主动提问时用于后续 1 轮自动续接。"""
        if not self.is_assistant_group(chat):
            return
        sender = payload.get("sender_id") or payload.get("user_id") or ""
        self._mark_replied(chat, sender, payload)   # 主人也记：「正在和谁聊」给插话把关用
        masters = set(getattr(self, "masters", None) or [])
        if not sender or sender in masters:
            return
        table = getattr(self, "_group_followup", None)
        if table is None:
            table = {}
            self._group_followup = table
        now = time.monotonic()
        for k in [k for k, v in table.items() if now - v.get("at", 0) > FOLLOWUP_WINDOW]:
            table.pop(k, None)
        prev = table.get((chat, sender)) or {}
        turns = int(prev.get("turns", 0)) + 1 if was_followup else 0
        reply_text = str((resp or {}).get("reply") or "")
        table[(chat, sender)] = {
            "at": now,
            "turns": turns,
            "had_question": bool(re.search(r"[?？]", reply_text)),
        }

    def _has_recent_followup(self, chat: str, payload: dict) -> bool:
        """当前消息是否来自刚被浮汐追问过（3 分钟内且未超 1 轮）的同一非主人群友。"""
        if not self.is_assistant_group(chat) or self._is_group_silenced(chat):
            return False
        if self._owner_recently_active(chat):
            return False
        if self._talking_to_other(payload):
            return False
        sender = payload.get("sender_id") or payload.get("user_id") or ""
        masters = set(getattr(self, "masters", None) or [])
        if not sender or sender in masters:
            return False
        table = getattr(self, "_group_followup", None) or {}
        entry = table.get((chat, sender))
        if not entry:
            return False
        if time.monotonic() - float(entry.get("at") or 0) > FOLLOWUP_WINDOW:
            table.pop((chat, sender), None)
            return False
        return int(entry.get("turns", 0)) < FOLLOWUP_MAX_TURNS

    def _try_followup(self, chat: str, payload: dict, q: str, hits: list, notes: list[str],
                      followup_img: bool = False) -> bool:
        """克制的同人续接：仅当上一轮浮汐问了问题且对方在认真回答、或对方接着发新提问时续接 1 轮；
        纯表情/附和/补充截图交给后台反馈库静默记录，不再每句刷屏回「我记下了」。"""
        if followup_img:
            return False
        if not self._has_recent_followup(chat, payload):
            return False
        sender = payload.get("sender_id") or payload.get("user_id") or ""
        table = getattr(self, "_group_followup", None) or {}
        entry = table.get((chat, sender)) or {}
        clean_q = q.strip()
        if CLOSING_ACK_RE.match(clean_q) or len(clean_q) < 4:
            table.pop((chat, sender), None)
            return False
        if not entry.get("had_question") and not knowledge.is_question(clean_q):
            return False
        blocks: list[str] = []
        if hits:
            blocks.append("相关浮屿说明资料（仅作参考）：\n" + knowledge.render(hits[:2]))
        if notes:
            blocks.append("浮屿仓库的相关记录（对不上就别提）：\n" + "\n".join(notes))
        blocks.append("对方正在回答你刚才的问题或继续追问，没再 @ 你；请简短自然地接住，别反复复读「我记下了转给煜哥」，别用客服腔。")
        append_context(payload, *blocks)
        payload["at_me"] = True
        payload["_followup_turn"] = True
        log.info("产品助手 %s：同人对话续接（%s，第 %d/%d 轮）",
                 self.name_of(chat), payload.get("senderName") or sender,
                 int(entry.get("turns", 0)) + 1, FOLLOWUP_MAX_TURNS)
        return True

    def _emit_feedback_ack(self, chat: str, payload: dict, q: str, notes: list[str], seq_before: int | None,
                           owner_at: bool = False, boot_catchup: bool = False, msg_ts: float | None = None) -> bool:
        masters = set(getattr(self, "masters", None) or [])
        sender = payload.get("sender_id") or payload.get("user_id") or ""
        if sender and sender in masters:
            return False
        fb_pct = self.cfg.get("fuyu_feedback_pct")
        if fb_pct <= 0:
            return False
        known = self._known_issue(chat, payload, q)   # 认出来就当场挂上，回不回都挂
        if not sender and not self._fb_cooldown_ok(chat):
            return False
        if sender and not self._fb_sender_ok(chat, sender):
            log.info("产品助手 %s：同一位群友 10 分钟内回执过，这条补充不再接话", self.name_of(chat))
            return False
        if not known and not boot_catchup and random.random() * 100 >= fb_pct:
            return False
        base_delay = self.cfg.get("fuyu_qa_delay") or 8
        wait_s = 10 if owner_at else max(10, base_delay)
        elapsed = max(0.0, time.time() - float(msg_ts)) if msg_ts else 0.0
        remain = max(0.0, wait_s - elapsed)
        if self._wait_qa_yield(chat, seq_before, remain):
            log.info("产品助手 %s：反馈兜底避让（%d 秒内群里已有新消息）", self.name_of(chat), wait_s)
            return True
        blocks: list[str] = [known] if known else []
        if notes:
            blocks.append("浮屿仓库的相关记录（对不上就别提）：\n" + "\n".join(notes))
        prof = getattr(self, "profiles", None)
        env = prof.env(sender) if prof is not None and sender else ""
        if prof is not None and sender and prof.should_ask(sender) and not profiles.parse_env(q).get("platform"):
            prof.mark_asked(sender, payload.get("senderName") or "")
            ask = ("这位群友还没说过用的是 Windows 还是 Mac：接话时顺口问这一句就行（只问平台这一个，"
                   "别连着问版本号或复现步骤；可以顺带说一句「设置 → 关于 → 诊断信息」里点复制贴过来最省事）")
        else:
            ask = "不要追问系统版本、浮屿版本号或复现步骤"
            if env:
                blocks.append(f"这位群友的环境（之前说过的）：{env}。不用复述，也别再问。")
        blocks.append(
            "群友在反馈一个新问题或建议，没直接 @ 你，开发者暂时没回复；"
            f"请像群里熟人一样简短自然地接一句（一句话，别用「记下了转给开发者」这类机械套话，{ask}，别用客服腔）。"
            "只回应对方刚才这条新反馈本身，不要主动翻旧账提对方以前问过的其他问题，"
            "也严禁凭历史记忆复述「还没修 / 下个版本会做 / 还没定」等未经本轮核实的版本或排期结论；"
            "别说「手头没资料 / 不确定 / 不敢瞎猜」，也别猜原因（他没问你，这种话说了没用，发之前会被删掉）。"
        )
        append_context(payload, *blocks)
        payload["at_me"] = True
        self._mark_fb_ack(chat)
        if sender:
            self._mark_fb_sender(chat, sender)
        self._mark_fuyu_proactive(chat)
        self._notify_feedback(chat, payload, q)
        log.info("产品助手 %s：反馈兜底接话（未 @%s%s，概率 %d%%）",
                 self.name_of(chat), "、原 @ 主人" if owner_at else "",
                 "、重启补回" if boot_catchup else "", fb_pct)
        return True

    def _known_issue(self, chat: str, payload: dict, q: str) -> str:
        """群友报的是不是已有反馈里的同一个问题：是就当场挂到那条上（反馈群里），返回给内核的一段【已核对】进度。"""
        fb = getattr(self, "feedback", None)
        if fb is None or not callable(getattr(fb, "known_issue", None)) or not self.cfg.get("feedback_known_reply"):
            return ""
        sender = payload.get("sender_id") or payload.get("user_id") or ""
        if sender and sender in set(getattr(self, "masters", None) or []):
            return ""
        try:
            it = fb.known_issue(q, sender=sender)
        except Exception as e:
            log.warning("认已知问题失败：%s", e)
            return ""
        if not it:
            return ""
        is_fb = getattr(self, "is_feedback_group", None)
        if sender and callable(is_fb) and is_fb(chat):
            try:
                for rec in fb.records(list(payload.get("_mids") or [])):
                    if rec.get("sender") == sender and not rec.get("role"):
                        fb.mount(it, rec)
            except Exception as e:
                log.warning("挂到已知问题失败：%s", e)
        state = fb.public_state(it)
        n = len(it.get("reporters") or [])
        log.info("产品助手 %s：认出已知问题 #%s「%s」（%s）", self.name_of(chat), it.get("id"), it.get("title"), state)
        return (f"【已核对】群友这条说的和之前的反馈是同一个问题：「{it['title']}」（算上他一共 {n} 位群友报过），"
                f"现在的进度：{state}。接话时把这个进度自然地告诉他（这条进度是刚查到的，可以说；不报编号、不提别人名字、"
                "不夸大也不承诺时间），修好发版时浮汐会在群里 @ 报过的人。")

    def _try_feedback_fallback(self, chat: str, payload: dict, q: str, notes: list[str], seq_before: int | None,
                               owner_at: bool, boot_catchup: bool = False, msg_ts: float | None = None) -> bool:
        """群友（非主人）报 bug/提建议、或直接 @ 主人说正事且主人没立刻回复时，主动接住并确认记下。"""
        if owner_at:
            body = re.sub(r"@[^\u2005\n]+\u2005", "", q)
            for mn in payload.get("mentioned_names") or []:
                if mn:
                    body = body.replace(f"@{mn}", "")
            body = re.sub(r"^@\S+(?:\s*-\s*\S+)?\s*", "", body.strip())
            body = re.sub(r"@[^\s@，,。！？!?]+\s*", "", body).strip()
            if len(body) < 4:
                return False
        elif len(q) < 6 or not FEEDBACK_RE.search(q):
            return False
        return self._emit_feedback_ack(chat, payload, q, notes, seq_before, owner_at=owner_at,
                                       boot_catchup=boot_catchup, msg_ts=msg_ts)

    def _followup_target_ok(self, payload: dict, sender: str) -> bool:
        """追问反馈时可以接：没 @ 别人、没引用别人；@ 的或引用的是主人、引用自己当初那条也算。"""
        masters = set(getattr(self, "masters", None) or [])
        quoted = payload.get("reply_to_user_id") or ""
        if quoted and not payload.get("reply_to_bot") and quoted != sender and quoted not in masters:
            return False
        if payload.get("at_owner_only"):
            return True
        return not self._talking_to_other({**payload, "reply_to_user_id": ""})

    def _try_feedback_followup(self, chat: str, payload: dict, q: str, seq_before: int | None = None,
                               boot_catchup: bool = False, msg_ts: float | None = None) -> bool:
        """反馈人追问自己最近报过的反馈（「这个还没修好吗」「还是这样」），没 @ 也接：先把追问挂到原条目上
        （已处理过的改成待复核并告诉主人），再附上这条反馈的真实状态让她如实回答。其他人闲聊不受影响。"""
        fb = getattr(self, "feedback", None)
        if fb is None or not getattr(self, "is_feedback_group", lambda _c: False)(chat):
            return False
        sender = payload.get("sender_id") or payload.get("user_id") or ""
        if not sender or sender in set(getattr(self, "masters", None) or []):
            return False
        kind = feedback.followup_kind(q)
        days = self.cfg.get("feedback_followup_days")
        if not kind or not days or not self._followup_target_ok(payload, sender):
            return False
        ts = float(msg_ts) if msg_ts else time.time()
        if kind == "ok":
            return self._try_feedback_confirm(chat, payload, q, sender, ts, seq_before, boot_catchup)
        it = fb.find_followup(chat, sender, ts, days)
        if not it:
            return False
        recs = fb.records(payload.get("_mids") or [])
        if not recs:
            recs = [{"mid": payload.get("msg_id") or f"{chat}:{ts}", "ts": ts, "chat": chat, "sender": sender,
                     "name": payload.get("senderName") or "", "text": q}]
        before = fb.progress(it)
        reopened = fb.note_followup(it, recs, broken=kind == "broken")
        code, name = feedback.fb_code(it["id"]), payload.get("senderName") or "群友"
        log.info("产品助手 %s：%s 追问 %s「%s」（%s%s）", self.name_of(chat), name, code, it["title"],
                 "说还有问题" if kind == "broken" else "问进度", "，改为待复核" if reopened else "")
        if reopened:
            self.events.publish("feedback", {"id": it["id"]})
            self.notify_owner(f"【反馈追问 · 待复核】{name} 在「{self.name_of(chat)}」追问 {code}「{it['title']}」：\n"
                              f"{q[:200]}\n\n之前：{before}\n已改为待复核（fuxi-fb list 能看到），/fb {it['id']} 看详情")
        if not boot_catchup and self._owner_recently_active(chat):
            log.info("产品助手 %s：主人刚活跃，追问已静默挂账不抢答", self.name_of(chat))
            return True
        table = getattr(self, "_fb_followup_at", None)
        if table is None:
            table = self._fb_followup_at = {}
        last = table.get((chat, sender), 0.0)
        if last and time.monotonic() - last < FB_FOLLOWUP_COOLDOWN:
            return False
        wait_s = 10 if payload.get("at_owner_only") else max(8, self.cfg.get("fuyu_qa_delay") or 0)
        elapsed = max(0.0, time.time() - ts) if msg_ts else 0.0
        if not boot_catchup and self._wait_qa_yield(chat, seq_before, max(0.0, wait_s - elapsed), sender=sender):
            log.info("产品助手 %s：追问反馈避让（%d 秒内已有人接话）", self.name_of(chat), wait_s)
            return True
        append_context(
            payload,
            "这位群友在追问自己之前报过的问题，没 @ 你。下面是这条反馈的真实记录，只按它回答：不编进度、"
            "版本号和时间，不承诺什么时候修好，也不用报编号；简短自然地告诉对方现在的状态，别用客服腔，别追问系统版本：\n"
            + fb.followup_facts(it),
        )
        payload["at_me"] = True
        table[(chat, sender)] = time.monotonic()
        self._mark_fb_ack(chat)
        self._mark_fuyu_proactive(chat)
        return True

    def _try_feedback_confirm(self, chat: str, payload: dict, q: str, sender: str, ts: float,
                              seq_before: int | None, boot_catchup: bool) -> bool:
        """发版回访后反馈人说「好了」：记成反馈人确认，简短接一句。没回访过的「好了」当普通聊天。"""
        fb = self.feedback
        it = fb.confirm_target(chat, sender, ts)
        if not it:
            return False
        rec = {"mid": payload.get("msg_id") or f"{chat}:{ts}", "ts": ts, "chat": chat, "sender": sender,
               "name": payload.get("senderName") or "", "text": q}
        fresh = fb.confirm(it, sender, ts, rec)
        log.info("产品助手 %s：%s 确认 %s「%s」已经好了", self.name_of(chat), rec["name"] or "群友",
                 feedback.fb_code(it["id"]), it["title"])
        self.events.publish("feedback", {"id": it["id"]})
        if not fresh or (not boot_catchup and self._owner_recently_active(chat)):
            return True
        table = getattr(self, "_fb_followup_at", None)
        if table is None:
            table = self._fb_followup_at = {}
        last = table.get((chat, sender), 0.0)
        if last and time.monotonic() - last < FB_FOLLOWUP_COOLDOWN:
            return True
        if not boot_catchup and self._wait_qa_yield(chat, seq_before, 6, sender=sender):
            return True
        append_context(
            payload,
            f"这位群友之前反馈的「{it['title']}」修好发版后你 @ 过他，他刚说已经好了。"
            "简短自然地回一句（一句话即可），别客服腔，别再问别的。",
        )
        payload["at_me"] = True
        table[(chat, sender)] = time.monotonic()
        self._mark_fb_ack(chat)
        self._mark_fuyu_proactive(chat)
        return True

    def _emit_proactive_qa(self, chat: str, payload: dict, q: str, hits: list, notes: list[str],
                           seq_before: int | None, boot_catchup: bool, msg_ts: float | None,
                           allow_unknown: bool = False) -> bool:
        if not (hits or notes):
            # 资料里没有：没人问浮汐就不开口说「没资料 / 转给开发者」（12-07 15:17 小李问 小路 的 Pulse 能不能接管
            # Win+E，分诊当成产品问题，浮汐插了句「手头没资料，不敢乱说」）。分诊认定是浮屿的问题时私聊转给主人。
            if allow_unknown:
                self._handoff(chat, payload, q)
                log.info("产品助手 %s：资料里没答案，不主动接话", self.name_of(chat))
            return False
        qa_pct = self.cfg.get("fuyu_qa_pct")
        if qa_pct <= 0:
            return False
        if not boot_catchup and random.random() * 100 >= qa_pct:
            return True
        delay = self.cfg.get("fuyu_qa_delay")
        elapsed = max(0.0, time.time() - float(msg_ts)) if msg_ts else 0.0
        remain = max(0.0, delay - elapsed)
        if self._wait_qa_yield(chat, seq_before, remain):
            log.info("产品助手 %s：主动答疑避让（%d 秒内群里已有新消息）", self.name_of(chat), delay)
            return True
        blocks: list[str] = []
        if hits:
            blocks.append("以下是浮屿的说明资料，回答浮屿用法问题时以它为准；资料里没写的不要编：\n" + knowledge.render(hits))
        if notes:
            blocks.append("浮屿仓库的最新情况，回答版本、修没修时参考；开发记录未必就是对方说的问题，对不上就别提：\n" + "\n".join(notes))
        blocks.append("群里没直接 @ 你，但这个问题资料里有答案；自然顺手帮答一句即可，别用客服腔。"
                      "资料里没写的部分别猜也别说「不确定」，只说资料里有的。")
        append_context(payload, *blocks, NO_PROMISE_RULE)
        payload["at_me"] = True
        payload["fuxi_thinking"] = True
        self._mark_fuyu_proactive(chat)
        log.info("产品助手 %s：主动答疑（未 @%s，概率 %d%%，命中 %d 段资料/%d 条仓库）",
                 self.name_of(chat), "、重启补回" if boot_catchup else "", qa_pct, len(hits), len(notes))
        return True

    def _emit_direct_fuyu(self, chat: str, payload: dict, q: str, hits: list, notes: list[str],
                          asked: bool = False) -> None:
        """明确提到浮屿/浮汐（fuyu/fuxi）但未 @ 时：即使没查到对应文档，也坦诚自然地回复，不静默吞掉。"""
        blocks: list[str] = []
        if hits:
            blocks.append("相关浮屿资料（仅作事实参考，不要照本宣科）：\n" + knowledge.render(hits[:2]))
        if notes:
            blocks.append("浮屿仓库的最新情况，回答版本、修没修时参考；对不上就别提：\n" + "\n".join(notes))
        if asked and not hits and not notes:
            blocks.append(self._unknown_note(payload, UNKNOWN_LOGGED))
            self._handoff(chat, payload, q)
        else:
            blocks.append(
                "群里在聊浮屿或浮汐，没直接 @ 你；像熟人一样自然简短地回应即可，不要用客服腔，没看到的内容不要编，"
                "也不要凭历史记忆主动翻旧账或复述未经本轮核实的修复/排期状态。"
            )
        append_context(payload, *blocks, NO_PROMISE_RULE)
        payload["at_me"] = True
        payload["_fuyu_direct"] = True
        if asked:
            payload["fuxi_thinking"] = True
        self._mark_fuyu_proactive(chat)
        log.info("产品助手 %s：明确提及浮屿/浮汐，主动回应（未 @）", self.name_of(chat))

    def _assist_proactive(self, chat: str, payload: dict, q: str, seq_before: int | None = None,
                          boot_catchup: bool = False, msg_ts: float | None = None,
                          followup_img: bool = False) -> None:
        if len(q) < 2 or self._is_group_silenced(chat):
            return
        if not followup_img and self._try_feedback_followup(chat, payload, q, seq_before,
                                                            boot_catchup=boot_catchup, msg_ts=msg_ts):
            return
        reply_to_other = bool(payload.get("reply_to_user_id") and not payload.get("reply_to_bot"))
        if reply_to_other:
            return
        plain_q = re.sub(r"\n?（引用 [^\n]*? 的消息：[\s\S]*）\s*$", "", q)
        explicit_fuyu = bool(FUYU_EXPLICIT_RE.search(plain_q))
        mentions_fuxi = bool(FUXI_NAME_RE.search(plain_q))
        fuyu_topic = explicit_fuyu or bool(FUYU_TOPIC_RE.search(plain_q))
        # 主人刚刚在群里说话（3 分钟内）：主动让贤，不打断主人和群友的一对一交流；
        # 直接叫浮汐/fuxi 的是在找浮汐，不让贤；群友报的问题主人「主人没回就接」分钟没回他，再接过来（grouptalk._wait_owner）
        if not boot_catchup and not mentions_fuxi and self._owner_recently_active(chat):
            log.info("产品助手 %s：主人正在群里活跃，主动让贤", self.name_of(chat))
            self._wait_owner(chat, payload, q, msg_ts)
            return
        # 关于浮屿/浮汐（fuyu/fuxi）的话题不受主动开口额度限制
        if not boot_catchup and not fuyu_topic and not self._talk_budget_ok(chat):
            log.info("产品助手 %s：最近一小时主动发言已达上限，没被 @ 就不接话", self.name_of(chat))
            return
        talking_other = self._talking_to_other(payload)
        owner_at = bool(payload.get("at_owner_only"))
        if talking_other:
            if owner_at:
                notes, _ = self._fuyu_notes(q)
                self._try_feedback_fallback(chat, payload, q, notes, seq_before, owner_at=True,
                                            boot_catchup=boot_catchup, msg_ts=msg_ts)
            return

        if followup_img:
            return

        if CLOSING_ACK_RE.match(q):
            return

        # 优先走轻量上下文分诊（仅非重启补回、且发送者不是主人；模型不可用或返回非 JSON 时回退到规则流）
        masters = set(getattr(self, "masters", None) or [])
        sender = payload.get("sender_id") or payload.get("user_id") or ""
        triage = None if (boot_catchup or (sender and sender in masters) or len(q) < 4) else self._triage_proactive(chat, payload, q)
        if triage is not None:
            action = triage["action"]
            tq = triage["query"] or q
            if action == "ignore":
                if explicit_fuyu:
                    # 明确提到 fuyu/fuxi 时即使分诊偏保守也继续走兜底回应
                    log.info("产品助手 %s：分诊判 ignore，但明确提及浮屿/浮汐，继续走兜底", self.name_of(chat))
                else:
                    return
            elif action == "answer":
                res = self._research_readonly(chat, q, sender=sender)
                if res is not None:
                    evidence, any_found, _ = res
                    if any_found:
                        if self._emit_proactive_qa(chat, payload, q, [], evidence, seq_before, boot_catchup, msg_ts,
                                                   allow_unknown=False) and explicit_fuyu:
                            payload["_fuyu_direct"] = True
                        return
                    if explicit_fuyu:
                        self._emit_direct_fuyu(chat, payload, q, [], [], asked=True)
                        return
                    self._emit_proactive_qa(chat, payload, q, [], [], seq_before, boot_catchup, msg_ts,
                                            allow_unknown=True)
                    return
                hits = self._search_with_catalog(tq, allow_catalog=True)
                notes, sure = self._fuyu_notes(tq, strict=False, recent_lines=self._recent_group_lines(chat, limit=6))
                if not (hits or notes) and explicit_fuyu:
                    self._emit_direct_fuyu(chat, payload, q, [], [], asked=True)
                    return
                if self._emit_proactive_qa(chat, payload, q, hits, notes, seq_before, boot_catchup, msg_ts,
                                           allow_unknown=True) and explicit_fuyu:
                    payload["_fuyu_direct"] = True
                return
            elif action == "ack_feedback":
                notes, _ = self._fuyu_notes(tq, strict=False)
                if self._emit_feedback_ack(chat, payload, q, notes, seq_before, owner_at=False,
                                           boot_catchup=boot_catchup, msg_ts=msg_ts) and explicit_fuyu:
                    payload["_fuyu_direct"] = True
                return
            elif action == "chat":
                if "[图片]" in payload.get("text", "") and "（图片内容：" not in payload.get("text", ""):
                    return
                chat_pct = self.cfg.get("fuyu_chat_pct")
                cooldown = self.cfg.get("fuyu_chat_cooldown")
                if chat_pct <= 0 or not self._fuyu_cooldown_ok(chat, cooldown):
                    return
                if random.random() * 100 >= chat_pct:
                    return
                append_context(
                    payload,
                    "群里在轻松聊浮屿或浮汐，没直接 @ 你；像熟人一样自然搭一两句短话即可，不要用客服腔，没看到的内容不要编，"
                    "也不要凭历史记忆主动翻旧账或复述未经本轮核实的修复/排期状态。",
                )
                payload["at_me"] = True
                if explicit_fuyu:
                    payload["_fuyu_direct"] = True
                self._mark_fuyu_proactive(chat)
                log.info("产品助手 %s：分诊同意闲聊插话（未 @，概率 %d%%）", self.name_of(chat), chat_pct)
                return

        # ---- 规则兜底流（分诊不可用、重启补回、或明确提到浮屿/浮汐时） ----
        fuyu_mentioned = fuyu_topic
        has_issue = bool(ISSUE_NUM_RE.search(q))
        asked = knowledge.is_question(q) or has_issue
        try:
            hits = self.knowledge.search(q)
        except Exception as e:
            log.warning("资料检索出错：%s", e)
            hits = []
        notes, sure = self._fuyu_notes(q, strict=not (fuyu_mentioned or bool(hits)))

        if asked:
            qa_pct = self.cfg.get("fuyu_qa_pct")
            if qa_pct > 0 and (hits or sure):
                if hits:
                    hits = self._judge(q, hits)
                if hits or sure:
                    if self._emit_proactive_qa(chat, payload, q, hits, notes, seq_before, boot_catchup, msg_ts) and explicit_fuyu:
                        payload["_fuyu_direct"] = True
                    return
            if self._try_followup(chat, payload, q, hits, notes):
                return
            if self._try_feedback_fallback(chat, payload, q, notes, seq_before, owner_at=False,
                                           boot_catchup=boot_catchup, msg_ts=msg_ts):
                if explicit_fuyu:
                    payload["_fuyu_direct"] = True
                return
            if explicit_fuyu:
                self._emit_direct_fuyu(chat, payload, q, hits, notes, asked=True)
            return

        if self._try_followup(chat, payload, q, hits, notes):
            return

        if self._try_feedback_fallback(chat, payload, q, notes, seq_before, owner_at=False,
                                       boot_catchup=boot_catchup, msg_ts=msg_ts):
            if explicit_fuyu:
                payload["_fuyu_direct"] = True
            return

        if not fuyu_mentioned or ("[图片]" in payload.get("text", "") and "（图片内容：" not in payload.get("text", "")):
            return
        chat_pct = self.cfg.get("fuyu_chat_pct")
        cooldown = self.cfg.get("fuyu_chat_cooldown")
        if chat_pct <= 0 or not self._fuyu_cooldown_ok(chat, cooldown):
            return
        if random.random() * 100 >= chat_pct:
            return
        blocks: list[str] = []
        if hits:
            blocks.append("相关浮屿资料（仅作事实参考，不要照本宣科）：\n" + knowledge.render(hits[:2]))
        blocks.append(
            "群里在聊浮屿或浮汐，没直接 @ 你；像熟人一样自然搭一两句短话即可，不要用客服腔，没看到的内容不要编，"
            "也不要凭历史记忆主动翻旧账或复述未经本轮核实的修复/排期状态。"
        )
        append_context(payload, *blocks)
        payload["at_me"] = True
        if explicit_fuyu:
            payload["_fuyu_direct"] = True
        self._mark_fuyu_proactive(chat)
        log.info("产品助手 %s：浮屿话题主动插话（未 @，概率 %d%%）", self.name_of(chat), chat_pct)

    def _judge(self, q: str, hits: list) -> list:
        """关键词检索只能找到「相关」的段落，让模型挑出真能回答这个问题的；都不能就返回空（转人工）。
        模型出错或超时就原样返回，宁可多给资料也不挡回复。"""
        listing = "\n\n".join(f"[{i}] {c.title}\n{c.text[:600]}" for i, c in enumerate(hits, 1))
        system = ("你在帮浮屿（一款桌面应用）的用户群答疑做资料筛选。给你用户的问题和几段编号的说明资料，"
                  "找出能直接回答这个问题的资料编号。只输出编号，用英文逗号分隔；没有任何一段能回答就只输出 0。")
        pool = cf.ThreadPoolExecutor(max_workers=1)
        try:
            out = pool.submit(self.kernel.complete, system, f"问题：{q}\n\n资料：\n{listing}", 20).result(timeout=20)
        except Exception as e:
            log.warning("资料筛选出错，原样附上：%s", e)
            return hits
        finally:
            pool.shutdown(wait=False)
        picked = [int(n) for n in re.findall(r"\d+", out) if 1 <= int(n) <= len(hits)]
        log.info("产品助手资料筛选：%s → %s", out[:20], picked or "都不能回答")
        return [hits[i - 1] for i in dict.fromkeys(picked)]

    def _fuyu_notes(self, q: str, strict: bool = False, recent_lines: list[str] | None = None) -> tuple[list[str], bool]:
        """版本 / #编号 / 像问题反馈时，从 F2 的仓库缓存里找参考。返回 (几行说明, 是否把握较大可不转人工)。
        strict=True 用于未 @ 且未明提浮屿/未命中文档时：不把泛泛的「更新/最新」当浮屿版本提问。"""
        notes, sure = [], False
        try:
            bug = bool(BUG_Q.search(q))   # 「更新后打不开了」是故障反馈，不算问版本
            if not strict and VERSION_Q.search(q):
                notes.append(self.fuyu.version_brief())
                sure = bool(self.fuyu.latest()) and not bug
                if not bug and RELEASE_DETAIL_Q.search(q) and hasattr(self.fuyu, "release_notes"):
                    tag = self._recent_tag_hint(q, recent_lines)
                    rn = self.fuyu.release_notes(tag=tag, limit=1500, fetch_missing=True)
                    if isinstance(rn, str) and rn and "暂未找到" not in rn and "还没有同步到" not in rn:
                        notes.append(rn)
                        sure = True
            numbers = list(dict.fromkeys(int(x) for x in ISSUE_NUM_RE.findall(q)))
            for n in numbers:
                notes.append(self.fuyu.status(n))
                sure = True
            if bug and not numbers:
                for score, it in self.fuyu.find(q, k=2):
                    if score >= 0.45:
                        notes.append(self.fuyu.status(it["number"]))
                        sure = sure or score >= 0.55
        except Exception as e:
            log.warning("浮屿仓库信息出错：%s", e)
        return notes, sure

    def owner_chat(self) -> str:
        """通知主人的目标会话：优先发给主人个人微信（owners[0]），未配主人时回退到 filehelper。"""
        masters = getattr(self, "masters", None) or []
        return masters[0] if masters else "filehelper"

    def tell_owner(self, text: str) -> None:
        """立刻私聊主人，不等结果（用于主人主动指令的回报或紧急提醒）。"""
        to = self.owner_chat()

        def go():
            job = self.send(SendJob(chat=to, text=text, source="control"))
            if not job.ok:
                log.warning("给主人的通知没发出去（%s）：%s", to, job.error)
        threading.Thread(target=go, name="tell-owner", daemon=True).start()

    def _owner_notify_lock(self) -> threading.Lock:
        lk = getattr(self, "_owner_notify_lk", None)
        if lk is None:
            lk = threading.Lock()
            self._owner_notify_lk = lk
        return lk

    def _load_owner_queue(self) -> list[dict]:
        path = getattr(self, "owner_notify_path", "")
        if path:
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, list):
                    return data
            except (OSError, ValueError):
                return []
        return list(getattr(self, "_owner_notify_mem", []))

    def _save_owner_queue(self, items: list[dict]) -> None:
        items = items[-30:]
        path = getattr(self, "owner_notify_path", "")
        if path:
            try:
                os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(items, f, ensure_ascii=False, indent=1)
                os.replace(tmp, path)
                return
            except OSError as e:
                log.warning("保存主人暂存提醒失败：%s", e)
        self._owner_notify_mem = list(items)

    def notify_owner(self, text: str, now: float | None = None, ref: dict | None = None) -> bool:
        """被动提醒（群反馈、转人工、外部 PR、夜间换码等）：在 owner_notify_hours 内立刻私聊；
        时段外（如凌晨 00:00-09:00）持久化暂存，到点由 flush_owner_notify 汇总发出。返回 True=已立即发。
        ref：自动驾驶要你拍板的卡片的出处，到点发出前交回 autopilot.stashed_text 再核一遍（已经批了否了的不再发）。"""
        from . import outreach

        now = now or time.time()
        if self._owner_dup(text, now):
            log.info("同一条提醒 %d 分钟内发过，不再私聊：%s", OWNER_DUP_SEC // 60, text.splitlines()[0][:40])
            return True
        window = (self.cfg.get("owner_notify_hours") or "").strip() if hasattr(self, "cfg") else ""
        if not window or outreach.in_window(window, now):
            self.tell_owner(text)
            return True
        with self._owner_notify_lock():
            q = self._load_owner_queue()
            if not any(x.get("text") == text for x in q):
                q.append({"ts": now, "text": text, **({"ref": ref} if ref else {})})
                self._save_owner_queue(q)
            cnt = len(q)
        log.info("非主人通知时段（%s），暂存 1 条私聊提醒（当前待发 %d 条）", window, cnt)
        return False

    def _restash(self, x: dict) -> dict:
        """暂存的自动驾驶拍板卡到点发出前再核一遍：夜里已经批了、否了的去掉，攒卡只留还没定的。"""
        ap = getattr(self, "autopilot", None)
        if not x.get("ref") or ap is None or not hasattr(ap, "stashed_text"):
            return x
        try:
            return {**x, "text": ap.stashed_text(x["ref"], x["text"])}
        except Exception as e:
            log.debug("核对暂存的自动驾驶卡片出错，照发：%s", e)
            return x

    def _owner_dup(self, text: str, now: float) -> bool:
        """同一条提醒（去掉空白后一样）OWNER_DUP_SEC 内只发一次：复盘时「CI 没过」「已合并」各连发了两遍。"""
        key = re.sub(r"\s+", "", text or "")
        seen = getattr(self, "_owner_sent", None)
        if seen is None:
            seen = self._owner_sent = {}
        for k in [k for k, t in seen.items() if now - t > OWNER_DUP_SEC]:
            seen.pop(k, None)
        if key in seen:
            return True
        seen[key] = now
        return False

    def flush_owner_notify(self, now: float | None = None) -> int:
        """进入主人通知时段后，把夜间暂存的私聊提醒汇总成一条发出。"""
        from . import outreach

        now = now or time.time()
        if getattr(self, "paused", False):
            return 0
        window = (self.cfg.get("owner_notify_hours") or "").strip() if hasattr(self, "cfg") else ""
        if window and not outreach.in_window(window, now):
            return 0
        with self._owner_notify_lock():
            q = self._load_owner_queue()
            if not q:
                return 0
            fresh = [x for x in q if now - float(x.get("ts") or 0) <= 3 * 86400 and x.get("text")]
            self._save_owner_queue([])
        fresh = [x for x in map(self._restash, fresh) if x.get("text")]
        if not fresh:
            return 0
        if len(fresh) == 1:
            t = time.strftime("%H:%M", time.localtime(float(fresh[0]["ts"])))
            msg = f"【夜间暂存提醒 {t}】\n{fresh[0]['text']}"
        else:
            parts = [f"【夜间暂存提醒汇总（共 {len(fresh)} 条）】"]
            for it in fresh:
                t = time.strftime("%H:%M", time.localtime(float(it["ts"])))
                parts.append(f"[{t}] {it['text']}")
            msg = "\n\n".join(parts)
        self.tell_owner(msg)
        log.info("已汇总补发 %d 条夜间暂存的主人私聊提醒", len(fresh))
        return len(fresh)

    def _notify_feedback(self, chat: str, payload: dict, q: str) -> None:
        """群反馈兜底接住后通知主人（遵循 owner_notify_hours），并在反馈群场景下补跑一次归类以带上编号与操作提示。"""
        now = time.time()
        recent = [t for t, c in self.handoffs if now - t < 3600]
        if len(recent) >= 10 or any(c == chat and now - t < 180 for t, c in self.handoffs):
            return
        self.handoffs.append((now, chat))
        sender = payload.get("senderName") or "群友"
        chat_name = self.name_of(chat)
        self.events.publish("handoff", {"chat": chat, "chat_name": chat_name,
                                        "sender": sender, "question": q[:300]})

        def go():
            hint = "回复 /反馈 整理 可立刻归类，/反馈 看列表"
            fb = getattr(self, "feedback", None)
            if fb is not None and getattr(self, "is_feedback_group", lambda _c: False)(chat):
                try:
                    fb.classify(time.time() + 31)   # 跳过 30 秒缓冲，立即把刚收到的反馈归类出编号
                except Exception as e:
                    log.debug("反馈即时归类失败：%s", e)
                items = [it for it in getattr(fb, "items", []) if chat in (it.get("chats") or [])]
                if items:
                    latest = max(items, key=lambda it: it.get("last_seen", 0))
                    if time.time() - latest.get("last_seen", 0) <= 7200:
                        iid = latest["id"]
                        if self._autopilot_takes(latest):
                            log.info("群反馈 FB-%s 交给自动驾驶分诊卡，不再单独私聊主人", iid)
                            return
                        hint = (f"已归类为反馈 FB-{iid}「{latest['title']}」\n"
                                f"回复 /fb {iid} 看详情，/issue {iid} 开 issue，/fix {iid} [mac|win] [fg] 派修")
            text = f"【浮屿群反馈】{sender} 在「{chat_name}」反馈：\n{q[:300]}\n\n{hint}"
            self.notify_owner(text)
        threading.Thread(target=go, name="fb-notify", daemon=True).start()

    def _autopilot_takes(self, it: dict) -> bool:
        """自动驾驶开着、这条是 bug 或建议：它会分诊并发卡片，【浮屿群反馈】这条私聊就重复了
        （复盘时 25 条群反馈提醒只引出过 2 次操作）。"""
        ap = getattr(self, "autopilot", None)
        try:
            return ap is not None and ap.mode() != "off" and it.get("category") in ("bug", "suggestion")
        except Exception:
            return False

    def _recent_reporter(self, sender: str) -> bool:
        """这位群友最近一天报过还没处理完的问题 / 建议：他接着补充定位、截图时也去认那条，别说「没查到记录」。"""
        fb = getattr(self, "feedback", None)
        if not sender or fb is None or sender in set(getattr(self, "masters", None) or []):
            return False
        try:
            return fb.recent_reporter(sender) is True
        except Exception:
            return False

    def _from_owner(self, payload: dict) -> bool:
        sender = payload.get("sender_id") or payload.get("user_id") or ""
        return bool(sender) and sender in set(getattr(self, "masters", None) or [])

    def _unknown_note(self, payload: dict, default: str) -> str:
        """资料里没答案时给模型的提示。问的是主人（开发者本人）就别说「转给开发者」。"""
        if self._from_owner(payload):
            return "问的是开发者本人。浮屿资料和仓库里没查到这个问题的直接答案：直说没查到，严禁编造，别说转给开发者。"
        if payload.get("_takeover") == "owner_asked":
            return ("是开发者让你来答的，浮屿资料和仓库里没查到直接答案：直说没查到，严禁编造原因，"
                    "请对方补充用的是 Windows 还是 Mac 和诊断信息，别说转给开发者。")
        return default

    def _handoff(self, chat: str, payload: dict, q: str) -> None:
        """资料里没答案：这条已经在反馈收件箱里，约 2 分钟后整理成条目（问题、建议交给自动驾驶）。
        设置「答不上时私聊我」开着才另外私聊主人【浮屿群求助】（12-07 主人：别老是等煜哥，要全自动）。"""
        if self._from_owner(payload):   # 主人自己在群里问的，转人工就是转回给他自己
            log.info("产品助手 %s：资料里没找到，提问的是主人，不转人工", self.name_of(chat))
            return
        if payload.get("_takeover") == "owner_asked":   # 主人刚让浮汐答的，他就在群里看着
            log.info("产品助手 %s：资料里没找到，是主人让答的，不再私聊主人", self.name_of(chat))
            return
        now = time.time()
        fb = getattr(self, "feedback", None)
        is_fb = getattr(self, "is_feedback_group", None)
        if fb is not None and callable(is_fb) and is_fb(chat):
            try:
                fb.request_soon(now)
            except Exception as e:
                log.warning("约整理失败：%s", e)
        self.last_handoff = {"at": now, "chat": chat, "sender": payload.get("sender_id") or payload.get("user_id") or "",
                             "name": payload.get("senderName") or "", "q": q[:500], "mids": list(payload.get("_mids") or [])}
        recent = [t for t, c in self.handoffs if now - t < 3600]
        if len(recent) >= 10 or any(c == chat and now - t < 180 for t, c in self.handoffs):
            log.info("产品助手 %s：转人工太频繁，这次不私聊主人", self.name_of(chat))
            return
        self.handoffs.append((now, chat))
        self.events.publish("handoff", {"chat": chat, "chat_name": self.name_of(chat),
                                        "sender": payload.get("senderName") or "", "question": q[:300]})
        if not self.cfg.get("handoff_dm"):
            log.info("产品助手 %s：资料里没找到，记进反馈、约了整理，不私聊主人", self.name_of(chat))
            return
        text = (f"【浮屿群求助】{payload.get('senderName') or '有人'} 在「{self.name_of(chat)}」问：\n{q[:300]}\n"
                "资料里没找到相关内容，已记进群反馈。要建成任务开干，回「建任务」。")
        sent_now = self.notify_owner(text)
        to = self.owner_chat()
        log.info("产品助手 %s：资料里没找到，已%s（%s）", self.name_of(chat),
                 "转主人" if sent_now else "暂存待主人通知时段转交",
                 self.name_of(to) if to != "filehelper" else "filehelper")
