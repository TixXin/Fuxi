"""回复的后半段：图片/语音先看懂听懂、把内核的回复逐个气泡发出去（真 @、打字节奏、撤回检查）、表情包。"""

from __future__ import annotations

import base64
import logging
import os
import random
import re
import threading
import time

from . import cards, grouptalk, promise, selfstate, timing
from .kernel import KernelError
from .messages import Message
from .sending import SendJob

log = logging.getLogger("fuxi")

# 浮屿用户群截图多为桌面悬浮岛 UI / 设置页 / 任务管理器 / 报错弹窗，针对性提示能显著减少误认和错行
FUYU_VISION_PROMPT = (
    "请准确识别这张图片，用纯文本简洁回答（不要 JSON、不要 markdown 代码块，总长 700 字以内）：\n"
    "1. 桌面软件/界面截图（群里常见「浮屿 / Fuyu」顶部悬浮岛软件、设置页、任务管理器、系统弹窗、终端报错）：\n"
    "   - 优先原样抄写关键标题、报错文案、按钮文字、设置项名称及开关状态（开/关/当前选中项）。\n"
    "   - 表格或进程列表（如任务管理器）必须把每一行的「名称」和对应「数值（CPU/内存等）」严格同行对应，绝不错行。\n"
    "   - 若图里有红圈/箭头/高亮标注，重点说明圈出的位置和视觉异常（截断、重叠、阴影、黑线、空白）。\n"
    "   - 屏幕顶部的长条悬浮栏通常是桌面软件「浮屿（Fuyu）」的悬浮岛，不要误判为手机状态栏。\n"
    "2. 若是微信聊天截图：左边气泡写「对方：」，右边绿色气泡写「本人：」，从上到下逐条抄写。\n"
    "3. 若图片纯白、全黑或过于模糊看不清文字：直接写「图片过模糊或空白，无法辨认细节」，绝不猜测编造。\n"
    "最后一行用一句话总结核心内容。"
)


BLANK_RE = re.compile(r"过模糊|空白|纯白|全黑|无法辨认")
ACK_TEXTS = ("收到，我查一下～", "收到，在查，稍等哈", "看到了，翻下资料马上回你")
# 像在问问题 / 报问题：问号、疑问词、报错词，或者够长的一段话（「@浮汐 谢谢」这种不应）
_ASKING = re.compile(r"[?？]|怎么|为什么|为啥|咋|如何|能不能|可不可以|是不是|有没有|吗|哪|多少|啥|什么|"
                     r"报错|不行|不能|失败|没反应|闪退|卡|bug", re.I)
# 没有字母、数字、汉字的短气泡（「🥺」「(｡•̀ᴗ-)✧」「~~」）：群里并进上一条，别单独占一条
_NO_WORDS = re.compile(r"^[^0-9A-Za-z\u4e00-\u9fff]{1,12}$")
GROUP_MAX_BUBBLES = 3


def tidy_bubbles(bubbles: list[str], group: bool) -> list[str]:
    """群里：纯表情 / 颜文字气泡并进上一条，最多 GROUP_MAX_BUBBLES 条（多的接到最后一条里）。私聊原样。
    复盘时群里 22 条浮汐发言是单独的颜文字，111 条是 15 秒内连发。"""
    if not group:
        return bubbles
    out: list[str] = []
    for b in bubbles:
        t = b.strip()
        if out and _NO_WORDS.match(t.replace(" ", "")):
            out[-1] = out[-1].rstrip() + " " + t
        else:
            out.append(b)
    if len(out) > GROUP_MAX_BUBBLES:
        out = out[:GROUP_MAX_BUBBLES - 1] + ["\n".join(x.strip() for x in out[GROUP_MAX_BUBBLES - 1:])]
    return out


# 先应过「看到了，翻下资料马上回你」：正式回答开头别再「看到了 / 收到」一遍（12-07 群里有一条连着两句「看到了」）
_ACK_ECHO = re.compile(r"^\s*(?:@\S+\s*)?(?:看到了|收到了?|好的?)[，,。！!～~\s]*")


def strip_ack_echo(resp: dict) -> dict:
    """先应过一声之后，去掉正式回答第一句开头的「看到了」「收到」。去掉后没剩下字就原样不动。"""
    bubbles = list(resp.get("bubbles") or ([resp["reply"]] if resp.get("reply") else []))
    if resp.get("action") != "reply" or not bubbles:
        return resp
    rest = _ACK_ECHO.sub("", bubbles[0], count=1)
    if rest == bubbles[0] or not rest.strip():
        return resp
    bubbles[0] = rest
    out = dict(resp)
    if resp.get("bubbles"):
        out["bubbles"] = bubbles
    else:
        out["reply"] = rest
    return out


THUMB_ONLY = "只收到缩略图，原图还没下载下来，看不清细节；别猜图里有什么，请对方说下截图里是什么或再发一次原图"


class ReplyMixin:

    def _card_reply(self, chat: str, text: str, title: str = "") -> str:
        """主人助手和遥控指令的长回复先发成分享图风格的卡片，返回还要发的那句结论；画不出、发不出图时原样返回。
        title 是胶囊上的大字（「群反馈」「自动驾驶」…），没给就从内容里取。"""
        if chat.endswith("@chatroom") or not cards.worthy(text):
            return text
        try:
            png = cards.render(text, title or cards.title(text), time.strftime("%Y-%m-%d %H:%M"),
                               "浮汐 · 私聊", "fuxi-bridge")
        except Exception as e:
            log.warning("主人助手长回复画卡片失败，改发文字：%s", e)
            return text
        if not png:
            return text
        root = getattr(self, "cards_dir", "") or os.path.join(os.environ.get("FUXI_STATE_DIR", "/state"), "cards")
        try:
            path = cards.save(root, "owner", png)
        except OSError as e:
            log.warning("主人助手卡片存盘失败，改发文字：%s", e)
            return text
        job = self.send(SendJob(chat=chat, image=path, source="control"))
        if not job.ok:
            log.warning("主人助手卡片发送失败（%s），改发文字：%s", self.name_of(chat), job.error)
            return text
        return cards.summary(text) or "（详见上图）"

    def _understand(self, chat: str, batch: list[Message], tr: "timing.Trace") -> None:
        """图片、语音交给内核前先看懂/听懂：「[图片]（图片内容：…）」「[语音 5秒]（语音内容：…）」。
        只处理最后发言人的（_payload 只带这些），每种最多最后三条。任何失败都保留原占位，不影响回复。"""
        group = chat.endswith("@chatroom")
        last = batch[-1].sender
        t0 = time.monotonic()
        did = False
        for kind, mode, label in (("image", self.vision_mode, "图片内容"), ("voice", self.voice_mode, "语音内容")):
            if mode == "off" or (mode == "private" and group):
                continue
            todo = [m for m in batch if m.type == kind and m.media and m.sender == last]
            for m in todo[-3:]:
                key = f"{kind}:{chat}:{m.media}"
                got = self.media_cache.get(key)
                if got is None:
                    did = True
                    try:
                        got = self._recognize(chat, kind, m.media)
                    except (ValueError, KernelError) as e:
                        log.info("%s失败 %s：%s", "看图" if kind == "image" else "语音识别", self.name_of(chat), e)
                        continue
                    if got:
                        self.media_cache[key] = got
                        while len(self.media_cache) > 300:
                            self.media_cache.popitem(last=False)
                    else:
                        log.warning("%s返回空结果 %s（media=%s）", "看图" if kind == "image" else "语音识别",
                                    self.name_of(chat), str(m.media)[:8])
                if got:
                    m.text = f"{m.text}（{label}：{got}）"
                    if self.is_feedback_group(chat):
                        self.feedback.annotate(m.msg_id, self._render(m))
        if did:
            tr.add("vision", time.monotonic() - t0)

    @staticmethod
    def _ocr_jpeg(jpeg: bytes) -> str:
        """视觉模型未配置或失败时，用本机 RapidOCR 兜底提取截图里的文字（报错/弹窗/设置页等）。"""
        try:
            import cv2
            import numpy as np
            from .sender import _ocr

            arr = np.frombuffer(jpeg, dtype=np.uint8)
            img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if img is None:
                return ""
            res, _ = _ocr()(img, use_cls=False)
            if not res:
                return ""
            # 按从上到下、从左到右排列文字
            boxes = sorted(res, key=lambda r: (int(r[0][0][1]) // 16, int(r[0][0][0])))
            lines = [str(b[1]).strip() for b in boxes if str(b[1]).strip() and float(b[2]) >= 0.55]
            text = " / ".join(lines).strip()
            return text[:400]
        except Exception as e:
            log.debug("本地 OCR 兜底跳过：%s", e)
            return ""

    def _recognize(self, chat: str, kind: str, media: str) -> str:
        if kind == "image":
            jpeg, src = self.images.load(chat, media)
            text = self._see(chat, jpeg, src)
            if src == "t" and (not text or BLANK_RE.search(text)):
                # 原图 5 秒内没下完只拿到缩略图：桌面截图缩小后几乎全白，看图会说「空白」。多等原图再看一次
                jpeg, src = self.images.load(chat, media, wait=25.0)
                if src == "t":
                    log.info("看图只有缩略图且看不清 %s，不当作空白图", self.name_of(chat))
                    return THUMB_ONLY
                log.info("缩略图看不清，等到原图重看 %s：%s", self.name_of(chat), src)
                return self._see(chat, jpeg, src)
            return text
        wav = self.voices.load(chat, int(media))
        text = self.kernel.asr(base64.b64encode(wav).decode())
        log.info("语音识别 %s：%.1f 秒 → %d 字", self.name_of(chat), (len(wav) - 44) / 32000, len(text))
        return text

    def _see(self, chat: str, jpeg: bytes, src: str) -> str:
        prompt = FUYU_VISION_PROMPT if hasattr(self, "is_assistant_group") and self.is_assistant_group(chat) else ""
        try:
            b64 = base64.b64encode(jpeg).decode()
            text = self.kernel.vision(b64, prompt=prompt) if prompt else self.kernel.vision(b64)
        except KernelError as e:
            ocr = self._ocr_jpeg(jpeg)
            if ocr:
                log.info("看图降级本地 OCR %s：%s（%d 字，原错：%s）", self.name_of(chat), src, len(ocr), e)
                return f"截图文字(OCR)：{ocr}"
            raise
        if not text:
            ocr = self._ocr_jpeg(jpeg)
            if ocr:
                log.info("看图返回空，降级本地 OCR %s：%s（%d 字）", self.name_of(chat), src, len(ocr))
                return f"截图文字(OCR)：{ocr}"
        log.info("看图 %s：%s（%d 字）", self.name_of(chat), src, len(text))
        return text

    def _guard_promise(self, chat: str, payload: dict, resp: dict, since: float) -> dict:
        """主人私聊 / 主人 @ 的回复里答应「跑完私发你」但这一轮没建任务：删掉承诺，改问要不要派给 Mac，
        并存一个待确认派单（主人回「好」就真的派）。回复里本来就在问要不要派给电脑的，也存一个。"""
        if resp.get("action") != "reply" or not self.cfg.get("promise_guard"):
            return resp
        if not selfstate.owner_turn(self, payload):
            return resp
        bubbles = [b for b in (resp.get("bubbles") or [resp.get("reply") or ""]) if b and b.strip()]
        text = "\n".join(bubbles)
        promised = promise.has_promise(text)
        offered = bool(promise.OFFER_RE.search(text))
        if not (promised or offered) or promise.job_created_this_turn(self, chat, since, payload):
            return resp
        agent = getattr(self, "owner_agent", None)
        from .assist import strip_self_mentions
        ask = strip_self_mentions(str(payload.get("text") or ""), payload.get("self_names"))
        pend = None
        if agent is not None and ask:
            try:
                pend = agent.offer_dispatch(chat, ask)
            except Exception as e:
                log.warning("存待确认派单失败：%s", e)
        if not promised:
            return resp
        if pend is None:      # 派不了：只删承诺，不许诺「回好就开始」
            new = [t for t in (promise.strip_promise(b) for b in bubbles) if t.strip(" ，,。…~～")] or ["这个我这边当场给不了。"]
        else:
            new = promise.rewrite(bubbles)
        log.warning("改掉空头承诺 %s：%s → %s", self.name_of(chat), text[:80], " / ".join(new)[:80])
        return {**resp, "bubbles": new, "reply": "\n".join(new)}

    def _start_slow_ack(self, chat: str, batch: list[Message], payload: dict,
                        boot_catchup: bool = False) -> "threading.Timer | None":
        """群里有人 @ 浮汐问问题：从他发消息算起 slow_ack_s 秒还没出回复，就先 @ 他应一句「收到，在查」。
        返回计时器，内核回来后调用方 cancel()；主人、补处理的旧消息、不像在问的不应。"""
        try:
            wait = self.cfg.get("slow_ack_s")
        except AttributeError:
            return None
        if not isinstance(wait, int) or isinstance(wait, bool) or wait <= 0 or boot_catchup or payload.get("chat_type") != "group" or not payload.get("at_me"):
            return None
        if (payload.get("sender_id") or "") in (getattr(self, "masters", None) or []):
            return None
        text = str(payload.get("text") or "")
        if not (_ASKING.search(text) or len(text) >= 20):
            return None
        last = batch[-1]
        delay = max(1.0, wait - (time.time() - float(last.create_time)))

        def fire() -> None:
            if self.paused or self.halted or not self.rate_ok(chat):
                return
            try:
                name = self.reader.member_name(chat, last.sender) or payload.get("senderName") or ""
            except Exception:
                name = payload.get("senderName") or ""
            self.sent_times.append((time.time(), chat))
            job = self.send(SendJob(chat=chat, text=random.choice(ACK_TEXTS), at=name, source="bot"))
            if job.ok:
                t.acked = True
                self.slow_acks = int(getattr(self, "slow_acks", 0) or 0) + 1
                log.info("%s 的 %s 等了 %d 秒还没回复，先应了一声", self.name_of(chat), name, wait)
            else:
                log.warning("先应一声没发出去 %s：%s", self.name_of(chat), job.error)

        t = threading.Timer(delay, fire)
        t.daemon = True
        t.acked = False
        t.start()
        return t

    def _deliver(self, chat: str, batch: list[Message], resp: dict, tr: "timing.Trace", k0: float) -> bool:
        """发出内核的文字回复；全部气泡都发成功才返回 True（随后才发表情包）。"""
        if resp.get("action") != "reply":
            log.info("内核不回复：%s", resp.get("reason") or resp.get("skipped") or resp.get("action"))
            tr.reason = f"内核决定不回：{resp.get('reason') or resp.get('skipped') or resp.get('action')}"
            return False
        bubbles = [b for b in (resp.get("bubbles") or [resp.get("reply") or ""]) if b and b.strip()]
        bubbles = tidy_bubbles(bubbles, chat.endswith("@chatroom"))
        bubbles = self._drop_repeats(chat, bubbles, resp)
        if not bubbles:
            tr.reason = "和浮汐刚说过的话重复，不再发"
            return False
        allowed, reason = self.kernel.send_permission(chat, self.name_of(chat))
        if not allowed:
            log.info("内核不允许在 %s 发言：%s", chat, reason)
            tr.reason = f"不允许发言：{reason}"
            return False
        tr.add("kernel", time.monotonic() - k0)
        mention = resp.get("mention") or ""
        for i, b in enumerate(bubbles):
            if self.paused:
                tr.reason = "发送途中被暂停"
                return False
            if not self.rate_ok(chat):
                tr.reason = "超过发送频率上限"
                log.warning("超过发送频率上限，丢弃 %s 的剩余 %d 条回复", self.name_of(chat), len(bubbles) - i)
                return False
            at, text = "", b
            if i == 0 and mention and chat.endswith("@chatroom"):
                at = self._mention_name(chat, batch, mention)
                head = text.lstrip()
                if head.startswith("@" + mention):   # 模型自己写了「@名字」开头：去掉，换成真 @
                    text = head[len(mention) + 1:].lstrip(" \u2005：:，,") or text
            delay = self.first_delay(text, tr.s["kernel"]) if i == 0 else self.typing_delay(text)
            time.sleep(delay)
            tr.add("typing", delay)
            if i == 0 and self._revoked(batch):
                log.info("%s 在生成回复期间撤回了消息，放弃这次回复", self.name_of(chat))
                tr.reason = "对方撤回了"
                return False
            self.sent_times.append((time.time(), chat))
            job = self.send(SendJob(chat=chat, text=text, at=at, source=resp.get("source") or "bot",
                                    origin=resp.get("origin") or ""))
            if not job.ok:
                tr.reason = f"发送失败：{job.error}"
                return False
            tr.replies.append(text)
            self._said().add(chat, text)
            if job.t_sent:
                tr.add("queue", job.t_start - job.t_queued)
                tr.add("open", job.open_s)
                tr.add("paste", job.t_sent - job.t_start - job.open_s)
                tr.add("verify", job.t_done - job.t_sent)
                tr.bubble_sent(time.time() - (time.monotonic() - job.t_sent))
        return True

    def _said(self) -> "grouptalk.SaidLog":
        said = getattr(self, "said_log", None)
        if said is None:
            said = self.said_log = grouptalk.SaidLog()
        return said

    def _drop_repeats(self, chat: str, bubbles: list[str], resp: dict) -> list[str]:
        """群里内核的回复：和浮汐自己 repeat_window_s 秒内说过的话基本一样的句子删掉，整条都重复就不发
        （12-07 16:17 小俊问 beta.7 几点发的，39 秒、47 秒、56 秒三条都在说「查不到几点发的」）。
        主人助手、遥控指令的回执（「好，私聊你了」）不管；私聊不管：一分钟内再问一遍的人还是要得到回答。"""
        if not chat.endswith("@chatroom") or (resp.get("source") or "bot") != "bot":
            return bubbles
        try:
            window = int(self.cfg.get("repeat_window_s") or 0)
        except (AttributeError, KeyError, TypeError, ValueError):
            window = 0
        if window <= 0:
            return bubbles
        kept = grouptalk.drop_repeats(bubbles, self._said().recent(chat, window))
        if kept != bubbles:
            log.info("%s 和刚说过的话重复，%s：%s", self.name_of(chat), "整条不发" if not kept else "删掉重复的句子",
                     " / ".join(bubbles)[:80])
        return kept

    def _mention_name(self, chat: str, batch: list[Message], mention: str) -> str:
        """内核给的 @ 对象（名字）→ 该成员在群里的显示名（@ 弹窗按它过滤）。
        认不出是这批消息里的谁，就原样用内核给的名字（多半会退回文字 @）。"""
        for m in reversed(batch):
            if not m.sender or m.sender == self.self_wxid:
                continue
            try:
                shown = self.reader.member_name(chat, m.sender)
            except Exception:
                log.debug("读群昵称失败", exc_info=True)
                shown = ""
            names = [n for n in (shown, self.name_of(m.sender)) if n]
            # 内核取 @ 名字时遇空格截断（「tixxin - 建议…」→「tixxin」），所以前缀也算
            if mention == m.sender or any(n == mention or n.startswith(mention) for n in names):
                return shown or mention
        return mention

    def _sticker_file(self, path: str) -> str:
        """内核容器里的路径（/app/data/...）→ 桥接这边只读挂载的同一个文件。"""
        for prefix in ("/app/data/", "data/"):
            if path.startswith(prefix):
                return os.path.join(self.kernel_data, path[len(prefix):])
        return path

    def _send_sticker(self, chat: str, item: dict, delivered: bool) -> None:
        """文字发完后发内核预留的表情包：领取 → 发送 → 回执。文字没发成就取消预留。"""
        sid = item.get("id") or ""
        try:
            if not delivered or self.paused or self.halted or not self.rate_ok(chat):
                self.kernel.sticker_cancel(item)
                log.info("取消表情包任务（文字回复没发完或已暂停）")
                return
            got = self.kernel.sticker_claim(sid)
            path = self._sticker_file(got.get("path") or item.get("path") or "")
            if not os.path.isfile(path):
                self.kernel.sticker_ack(sid, "failed", "表情包文件桥接读不到（内核 data 卷没挂载？）")
                log.error("表情包文件读不到：%s", path)
                return
            time.sleep(random.uniform(0.8, 2.0))
            self.sent_times.append((time.time(), chat))
            job = self.send(SendJob(chat=chat, sticker=path))
            status = "failed" if not job.ok else ("confirmed" if job.verified else "unconfirmed")
            self.kernel.sticker_ack(sid, status, job.error)
        except KernelError as e:
            log.warning("表情包任务处理失败：%s", e)

    def _revoked(self, batch: list[Message]) -> set[str]:
        try:
            return self.reader.revoked(batch)
        except Exception:
            log.exception("检查撤回失败")
            return set()
