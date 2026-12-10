"""浮屿用户群的后台工作：群反馈收集与定时整理/摘要/群小结（F1）、云端代理进度和凭据到期提醒（F3）、
浮屿仓库动态通知（F2）、每周换群二维码（groupqr.py）。"""

from __future__ import annotations

import base64
import logging
import os
import re
import threading
import time

from . import cards, feedback, fuyu, images, mediaread, outreach
from .messages import Message
from .sending import PRIO_REPLY, SendJob, _h

# 像在报问题 / 提建议的群消息（和 assist.FEEDBACK_RE、BUG_Q 同口径，这里只用来提前整理，认错了也只是早整理一次）
_REPORT_RE = re.compile(
    r"小问题|新问题|有问题|bug|报错|闪退|崩溃|卡死|卡顿|打不开|用不了|没反应|不显示|看不到|没效果|不生效|异常|失灵|"
    r"失效|无效|不见了|消失|出不来|乱码|错位|重叠|遮挡|不对|不一致|跳跃|乱序|显示不全|展示不完|"
    r"建议|希望(能|可以)?|能不能加|可以加个|想要个|提个?需求|支持一下",
    re.I,
)

log = logging.getLogger("fuxi")


# 看图结果说的是「白的 / 看不清 / 只有缩略图」：原图换上之后要重看一遍（12-07 FB-75 等 6 张都记成了「纯白」或「只有缩略图」）
_STALE_SEEN = re.compile(r"纯白|空白|全黑|过模糊|无法辨认|只收到缩略图")
FETCH_GAP = 20.0   # 同一会话为了下原图最多多久打开一次（秒）


def stale_seen(text: str) -> bool:
    """收件箱里这条图片消息的看图结果是不是「白的 / 看不清 / 只有缩略图」那种。"""
    _, sep, seen = (text or "").partition("（图片内容：")
    return bool(sep) and bool(_STALE_SEEN.search(seen))


def _date_ts(d: str) -> float:
    try:
        return time.mktime(time.strptime(d[:10], "%Y-%m-%d"))
    except ValueError:
        return float("inf")


class GroupWorkMixin:
    # ---------- 群反馈（F1） ----------
    def is_feedback_group(self, chat: str) -> bool:
        groups = self.cfg.get("feedback_groups")
        return bool(groups) and chat.endswith("@chatroom") and (chat in groups or self.name_of(chat) in groups)

    def _collect(self, new: list[Message]) -> None:
        """反馈群的每条消息都记下来（不管白名单、静默、有没有 @ bot），整理交给 feedback.py。"""
        mod = getattr(self, "moderation", None)
        for m in new:
            try:
                self.outreach.observe(m)
            except Exception:
                log.exception("群营业观察消息出错")
            if mod is not None and m.type == "system":
                for j in outreach.parse_join(m.text):
                    mod.note_join(m.chat, j["wxid"], float(m.create_time))
            if m.type in ("system", "revoke") or not m.text.strip():
                continue
            if m.is_self:
                ch = getattr(self, "_control_hashes", None)
                if ch and _h(m.text) in ch:
                    continue   # 遥控指令在群里的回报，不混进反馈原话
                if m.text.lstrip().startswith(("【预览】", "反馈群：", "最近 7 天的反馈", "用法：/")):
                    continue
                role, name = "bot", "浮汐"
            else:
                role = "owner" if m.sender in self.masters else ""
                name = self.name_of(m.sender) if m.sender else "群友"
            text = self._render(m)
            if mod is not None and not role:   # 模型确认要几秒，放线程池里，别卡住收消息
                pool = getattr(self, "pool", None)
                (pool.submit if pool is not None else (lambda f, *a: f(*a)))(self._moderate, mod, m, name, text)
            try:
                self.feedback.add(m.msg_id, float(m.create_time), m.chat, m.sender, name, text, role)
            except OSError as e:
                log.warning("反馈收集写入失败：%s", e)
            if not role and _REPORT_RE.search(text):
                self.feedback.request_soon(float(m.create_time))   # 报问题 / 提建议：2 分钟后就整理，好让自动驾驶早点接
            oa = getattr(self, "owner_answers", None)
            if oa is not None and role != "bot":
                try:
                    oa.observe(m, text, role)
                except Exception:
                    log.exception("记主人的解答出错")
            prof = getattr(self, "profiles", None)
            if prof is not None and not role and m.sender and m.type in ("text", "quote"):
                try:
                    got = prof.learn(m.sender, name, feedback.own_words(text), float(m.create_time))
                    if got:
                        log.info("反馈人档案：%s 补上 %s", name, "、".join(got))
                except Exception:
                    log.exception("反馈人档案更新出错")
            tst = getattr(self, "testers", None)
            if tst is not None and not role and not m.is_self:
                try:
                    tst.observe(m, name, text)
                except Exception:
                    log.exception("测试员处理出错")
            if m.type == "file" and not m.is_self and hasattr(self, "images") and self.cfg.get("feedback_read_media"):
                threading.Thread(target=self._read_feedback_file, args=(m,), name="fb-file", daemon=True).start()
            if m.type in ("image", "video") and m.media and not m.is_self and hasattr(self, "images"):
                threading.Thread(target=self._capture_feedback_media, args=(m,), name="fb-media", daemon=True).start()

    def _capture_feedback_media(self, m: Message, wait: float = 3.5, tries: int = 2) -> str:
        """后台把群友反馈的图片 / 视频存到 /state/feedback/media/（fuxi-fb 下载、开 issue 时上传截图用），
        返回文件名。图片等不到原图就先存缩略图，视频没下载就先存封面，之后由 _upgrade_feedback_media 换掉。"""
        fb = self.feedback
        for attempt in range(tries):
            try:
                if m.type == "video":
                    src = self.images.video_file(m.media)
                    if src:
                        fname = fb.save_media_file(m.media, src)
                        if wait:   # 刚收到的（不是启动补扫）
                            self._describe_video_later(fname, m.msg_id, m.text)
                    else:
                        fname = fb.save_media(m.media, self.images.video_cover(m.media), suffix=feedback.COVER_SUFFIX)
                        fb.pend_media(fname, m.msg_id, m.chat, m.media, "video")
                        if wait and self.cfg.get("feedback_fetch_video"):   # 刚收到（不是启动补扫）：去点开
                            self.fetch_feedback_video(m.chat, m.media)
                else:
                    jpg, tag = self.images.load(m.chat, m.media, wait=wait)
                    fname = fb.save_media(m.media, jpg, overwrite=tag != "t")
                    if tag == "t":
                        fb.pend_media(fname, m.msg_id, m.chat, m.media, "image")
                fb.annotate_media(m.msg_id, fname)
                return fname
            except Exception as e:
                if attempt + 1 < tries:
                    time.sleep(3)
                else:
                    log.debug("反馈%s %s 缓存失败：%s", "视频" if m.type == "video" else "图片", str(m.media)[:8], e)
        return ""

    # ---------- 读懂反馈文件和录屏 ----------
    @staticmethod
    def _moderate(mod, m: Message, name: str, text: str) -> None:
        try:
            mod.observe(m, name, text)
        except Exception:
            log.exception("群治理出错")

    def _read_feedback_file(self, m: Message, waits: tuple[float, ...] = (5, 30, 120)) -> str:
        """群友发的日志 / 文本 / zip：等微信下好，读出报错行交模型总结，补写到收件箱那条消息上。返回总结。"""
        title = mediaread.file_title(m.text)
        if not title:
            return ""
        account = os.path.dirname(os.path.dirname(self.images.attach))
        path = None
        for w in waits:
            time.sleep(w)
            path = mediaread.find_file(account, title, float(m.create_time))
            if path:
                break
        if not path:
            log.info("反馈文件 %s 没下载到（可能太大），不读", title)
            return ""
        ex = mediaread.excerpt(mediaread.read_text(path))
        if not ex:
            log.info("反馈文件 %s 不是能读的文本，跳过", title)
            return ""
        try:
            summary = self.kernel.complete(mediaread.FILE_PROMPT.format(name=title), ex, 500)
        except Exception as e:
            log.warning("反馈文件 %s 总结失败：%s", title, e)
            return ""
        summary = mediaread.clip_text(summary)
        if summary:
            self.feedback.annotate(m.msg_id, f"{m.text}（文件内容：{summary}）")
            log.info("反馈文件 %s 读完：%d 字摘录 → %d 字总结", title, len(ex), len(summary))
        return summary

    def _describe_video_later(self, fname: str, mid: str = "", text: str = "") -> None:
        cfg = getattr(self, "cfg", None)
        if cfg is None or not cfg.get("feedback_read_media") or not hasattr(self, "kernel"):
            return
        threading.Thread(target=self._describe_feedback_video, args=(fname, mid, text),
                         name="fb-video", daemon=True).start()

    def _describe_feedback_video(self, fname: str, mid: str = "", text: str = "") -> str:
        """录屏抽 4 帧拼图交看图模型，结果补写到收件箱那条消息上。mid 没给就按附件名反查。返回描述。"""
        fb = self.feedback
        path = fb.media_path(fname)
        if not path or feedback.media_kind(fname) != "video":
            return ""
        if not mid:
            rec = next((r for r in fb._inbox(time.time() - 7 * 86400) if r.get("media") == fname), None)
            if not rec:
                return ""
            mid, text = rec["mid"], rec.get("text") or ""
        elif not text:
            rec = next(iter(fb.records([mid])), None)
            text = (rec or {}).get("text") or ""
        if "（视频内容：" in text:
            return ""
        try:
            jpg = mediaread.montage(path)
            desc = self.kernel.vision(base64.b64encode(jpg).decode(), prompt=mediaread.VIDEO_PROMPT)
        except Exception as e:
            log.warning("反馈录屏 %s 看不了：%s", fname, e)
            return ""
        desc = mediaread.clip_text(desc)
        if desc:
            fb.annotate(mid, f"{text or '[视频]'}（视频内容：{desc}）")
            log.info("反馈录屏 %s 看完：%d 字", fname, len(desc))
        return desc

    def fetch_original(self, chat: str):
        """要看的图只有缩略图：排个界面任务在微信里打开这个会话，让微信去下原图（只打开，不发东西）。
        Linux 微信只给打开着的会话自动下原图：12-07 小路 14:58、15:14 两张图，原图都是 50 多秒后浮汐回群里
        说话、打开了那个群才下下来；17:01 主人在群里发的图，浮汐一直待在私聊，原图就一直没有。
        images.Images.load 等原图时调这里；同一会话 FETCH_GAP 秒内只开一次。返回 SendJob（已入队）或 None。"""
        if not self.cfg.get("fetch_original") or getattr(self, "paused", False) or getattr(self, "halted", ""):
            return None
        last = getattr(self, "_fetch_at", None)
        if last is None:
            last = self._fetch_at = {}
        now = time.monotonic()
        if chat in last and now - last[chat] < FETCH_GAP:
            return None
        last[chat] = now
        name = self.name_of(chat)

        def action() -> str:
            self.sender.probe_open(name)
            log.info("为了下原图打开了会话 %s", name)
            return "ok"

        return self.enqueue(SendJob(chat=chat, source="gui", verify=False, action=action, priority=PRIO_REPLY))

    def _reseen(self, chat: str, mid: str, jpg: bytes, tag: str, text: str = "") -> str:
        """原图换上了、收件箱里的看图结果却还是「白的 / 只有缩略图」：用新图重看，把结果改过来。返回新结果。"""
        if not text:
            text = (next(iter(self.feedback.records([mid])), None) or {}).get("text") or ""
        if not stale_seen(text) or not hasattr(self, "_see"):
            return ""
        try:
            got = self._see(chat, jpg, tag)
        except Exception as e:
            log.info("反馈图片重看失败 %s：%s", mid, e)
            return ""
        if not got or stale_seen(f"（图片内容：{got}"):
            return ""
        self.feedback.annotate(mid, f"{text.partition('（图片内容：')[0]}（图片内容：{got}）")
        log.info("反馈图片 %s 换原图后重看了一遍（%d 字）", mid, len(got))
        return got

    def fetch_feedback_video(self, chat: str, name: str, manual: bool = False):
        """排一个界面任务：在微信里点开这个视频（让微信下载 mp4），下好就把封面换成视频。
        刚收到的视频就在聊天区底部；manual（/feedback/<id>/fetch-videos）时会往上多翻几屏去找。
        返回 SendJob（已入队，不等结果）；没有封面或已经有 mp4 返回 None。"""
        import cv2
        import numpy as np

        if self.images.video_file(name):
            return None
        try:
            thumb = cv2.imdecode(np.frombuffer(self.images.video_cover(name), np.uint8), cv2.IMREAD_COLOR)
        except Exception as e:
            log.info("视频 %s 没有封面，没法定位：%s", name[:8], e)
            return None
        fb = self.feedback
        cover = fb.media_name(name, feedback.COVER_SUFFIX)

        def action() -> str:
            if self.images.video_file(name):
                res = "ok"
            else:
                res = self.sender.open_media(self.name_of(chat), thumb, lambda: bool(self.images.video_file(name)),
                                             max_scroll=80 if manual else 3,
                                             debug_dir=os.path.join(fb.root, "gui-debug"))
            src = self.images.video_file(name) if res == "ok" else None
            if src:
                mp4 = fb.save_media_file(name, src)
                fb.media_upgraded(cover, mp4)
                log.info("反馈视频 %s 已点开下载并存好", name[:8])
                self._describe_video_later(mp4)
            else:
                log.info("反馈视频 %s 点开下载没成：%s", name[:8], res)
            return res

        return self.enqueue(SendJob(chat=chat, source="gui", verify=False, action=action))

    def fetch_item_videos(self, iid: int) -> int:
        """条目里还只有封面的视频，逐个排界面任务去点开；返回排了几个。"""
        it = self.feedback.get(iid)
        if not it:
            raise ValueError(f"没有反馈 {iid}")
        pend = self.feedback.meta.get("media_pending") or {}
        recs = None
        n = 0
        for fname in it.get("images") or []:
            if feedback.media_kind(fname) != "cover":
                continue
            p = pend.get(fname)
            if p:
                chat, name = p["chat"], p["name"]
            else:
                if recs is None:
                    recs = self.feedback._inbox(0)
                rec = next((r for r in recs if r.get("media") == fname), None)
                if not rec:
                    continue
                chat, name = rec["chat"], fname[:-len(feedback.COVER_SUFFIX)]
            n += self.fetch_feedback_video(chat, name, manual=True) is not None
        return n

    def _upgrade_feedback_media(self, now: float) -> None:
        """之前只存了缩略图 / 视频封面的，到点再看一次：原图（或高清）/ mp4 下好了就换上。"""
        if not hasattr(self, "images"):
            return
        fb = self.feedback
        for fname, p in fb.media_due(now):
            new = ""
            try:
                if p["kind"] == "video":
                    src = self.images.video_file(p["name"])
                    if src:
                        new = fb.save_media_file(p["name"], src)
                else:
                    found = self.images.locate(p["chat"], p["name"])
                    if "full" in found or "h" in found:
                        jpg, tag = self.images.load(p["chat"], p["name"], wait=0)
                        if tag != "t":
                            new = fb.save_media(p["name"], jpg, overwrite=True)
            except Exception as e:
                log.info("反馈附件 %s 换原图失败：%s", fname, e)
            if new:
                fb.media_upgraded(fname, new)
                log.info("反馈附件 %s 已换成%s", fname, "视频文件" if p["kind"] == "video" else "原图")
                if p["kind"] == "video":
                    self._describe_video_later(new, p.get("mid") or "")
                elif p.get("mid"):
                    self._reseen(p["chat"], p["mid"], jpg, tag)
            else:
                fb.media_retry(fname, now)

    def _backfill_feedback_media(self, days: int = 7) -> None:
        """启动时补一遍：反馈群最近几天群友发的图片 / 视频，收件箱里还没存附件的（旧版不收视频、
        或桥接重启时漏了）现在存上，再按发送人和时间补挂到条目上。"""
        try:
            self._backfill_media(days)
        except Exception:
            log.exception("补存反馈附件出错")

    def _backfill_media(self, days: int) -> None:
        if not hasattr(self, "images") or not hasattr(self, "reader") or not self.images.ensure_key():
            return
        fb, since = self.feedback, time.time() - days * 86400
        recs = fb._inbox(since)
        have = {r["mid"]: r.get("media") for r in recs}
        texts = {r["mid"]: r.get("text") or "" for r in recs}
        n = up = 0
        for chat in sorted({r["chat"] for r in recs if self.is_feedback_group(r["chat"])}):
            try:
                hist = self.reader.history(chat, int(since))
            except Exception as e:
                log.warning("补存反馈附件：读 %s 历史失败：%s", chat, e)
                continue
            for m in hist:
                if m.type not in ("image", "video") or not m.media or m.is_self or m.msg_id not in have:
                    continue
                if not have[m.msg_id]:
                    n += bool(self._capture_feedback_media(m, wait=0, tries=1))
                elif m.type == "image":
                    up += self._refresh_saved_image(m, have[m.msg_id], texts.get(m.msg_id, ""))
        if n or up:
            log.info("补存了 %d 个反馈附件，%d 张缩略图或白图换成了原图", n, up)
        fb.attach_nearby()

    def _refresh_saved_image(self, m: Message, fname: str, text: str = "") -> bool:
        """旧版存下的可能只是缩略图，或者是解错的纯白图（12-07 之前两段式 wxgf 只解出了透明度蒙版）：
        原图 / 高清已经下好、而且明显更大或者旧的是纯色新的不是，就换上；看图结果是「白的」的顺便重看。
        还没有原图就排进重试。"""
        fb = self.feedback
        p = fb.media_path(fname)
        if not p or feedback.media_kind(fname) != "image":
            return False
        found = self.images.locate(m.chat, m.media)
        if "full" not in found and "h" not in found:
            if "t" in found:
                fb.pend_media(fname, m.msg_id, m.chat, m.media, "image")
            return False
        try:
            jpg, tag = self.images.load(m.chat, m.media, wait=0)
            with open(p, "rb") as f:
                old = f.read()
        except Exception as e:
            log.debug("反馈图片 %s 重新解密失败：%s", m.media[:8], e)
            return False
        if tag == "t":
            return False
        was_flat = images.is_flat(old) and not images.is_flat(jpg)
        if not was_flat and len(jpg) <= len(old) * 1.2:
            return False
        fb.save_media(m.media, jpg, overwrite=True)
        if was_flat:
            log.info("反馈图片 %s 之前存的是纯白图，换成了原图", fname)
        self._reseen(m.chat, m.msg_id, jpg, tag, text)
        return True

    def _feedback_loop(self) -> None:
        """每分钟看一次：整点前后整理（每小时）、到点发摘要和群小结。"""
        time.sleep(60)
        if self.cfg.get("feedback_groups"):
            threading.Thread(target=self._backfill_feedback_media, name="fb-backfill", daemon=True).start()
        while True:
            try:
                self._feedback_tick()
            except Exception:
                log.exception("群反馈定时任务出错")
            time.sleep(60)

    def _feedback_tick(self, now: float | None = None) -> None:
        qr = getattr(self, "groupqr", None)
        if qr is not None:
            try:
                qr.tick(now)
            except Exception:
                log.exception("换群码定时任务出错")
        fg = getattr(self, "faqgrow", None)
        if fg is not None:
            try:
                fg.tick(now)
            except Exception:
                log.exception("问答沉淀定时任务出错")
        sc = getattr(self, "selfcheck", None)
        if sc is not None:
            try:
                sc.tick(now)
            except Exception:
                log.exception("每周自检出错")
        for attr, what in (("tips", "每周小贴士"), ("watch", "同类报告"), ("survey", "小调查")):
            job = getattr(self, attr, None)
            if job is not None:
                try:
                    job.tick(now)
                except Exception:
                    log.exception("%s定时任务出错", what)
        pm = getattr(self, "prmerge", None)
        if pm is not None:
            try:
                pm.tick(now)
            except Exception:
                log.exception("自动合并检查出错")
        rs = getattr(self, "research", None)
        if rs is not None:
            try:
                rs.tick(now)
            except Exception:
                log.exception("调研任务巡检出错")
        if not self.cfg.get("feedback_groups"):
            return
        fb, now = self.feedback, now or time.time()
        try:
            self._upgrade_feedback_media(now)
        except Exception:
            log.exception("反馈附件换原图出错")
        try:
            self.outreach.tick(now)
        except Exception:
            log.exception("群营业定时任务出错")
        if hasattr(self, "flush_owner_notify"):
            try:
                self.flush_owner_notify(now)
            except Exception:
                log.exception("主人夜间暂存提醒补发出错")
        try:
            self._agent_watch(now)
        except Exception:
            log.exception("云端代理检查出错")
        comm = getattr(self, "community", None)
        if comm is not None:
            try:
                comm.tick(now)
            except Exception:
                log.exception("社区 PR 检查出错")
        rem = getattr(self, "remote", None)
        if rem is not None:
            try:
                rem.tick(now)
            except Exception:
                log.exception("远程 Agent 巡检出错")
        digest_due = fb.due("digest", self.cfg.get("digest_time"), now)
        group_due = fb.due("group", self.cfg.get("group_summary_time"), now)
        interval = fb.classify_interval(now) if hasattr(fb, "classify_interval") else feedback.CLASSIFY_EVERY
        if digest_due or group_due or fb.soon_due(now) or now - float(fb.meta.get("classified_at") or 0) >= interval:
            try:
                msg = fb.classify(now)
                if msg != "没有新消息":
                    log.info("群反馈：%s", msg)
            except Exception as e:   # 整理失败也照样发（用已有的条目），错误会写在摘要末尾
                log.warning("群反馈整理失败：%s", e)
        if digest_due:
            since = float(fb.meta.get("digest_at") or 0) or now - 86400
            text = fb.digest(since=max(since, now - 3 * 86400), open_only=bool(self.cfg.get("digest_open_only")))
            to = self.owner_chat() if hasattr(self, "owner_chat") else (self.masters[0] if self.masters else "filehelper")
            fb.mark("digest", now)
            job = self.send(SendJob(chat=to, text=text, source="control"))
            if job.ok:
                log.info("反馈摘要已发给主人")
            else:
                log.warning("反馈摘要没发出去：%s", job.error)
        if group_due:
            fb.mark("group", now)
            self.post_group_summary(now)

    def _summary_card_png(self, day: str) -> tuple[str, str]:
        """群小结画成仿版本更新分享图的卡片：(图片路径, 配图那句话)；关了、画不出、存不下返回 ("", "")。"""
        if not self.cfg.get("group_summary_card"):
            return "", ""
        md, caption, total = self.feedback.group_summary_card(day)
        if not md:
            return "", ""
        y, m, d = day.split("-")
        try:
            png = cards.render(md, "今日反馈小结", f"{y} 年 {int(m)} 月 {int(d)} 日 · 共 {total} 条",
                               "浮汐整理 · 不带人名", "有问题随时 @浮汐", kicker="浮汐 · 群反馈")
        except Exception as e:
            log.warning("群小结画卡片失败，改发文字：%s", e)
            return "", ""
        if not png:
            log.warning("群小结画不成卡片（没字体或太长），改发文字")
            return "", ""
        root = getattr(self, "cards_dir", "") or os.path.join(os.environ.get("FUXI_STATE_DIR", "/state"), "cards")
        try:
            return cards.save(root, "group-summary", png), caption
        except OSError as e:
            log.warning("群小结卡片存盘失败，改发文字：%s", e)
            return "", ""

    def post_group_summary(self, now: float | None = None) -> str:
        """把当天小结发到当天有反馈的反馈群：先发分享图再配一句话（设置「群小结发分享图」），
        图画不出、发不出就发文字版。到点自动发和主人补发（/反馈 小结 发群、私聊「补发群小结」、POST /feedback/group_summary）共用。"""
        now = now or time.time()
        fb = self.feedback
        day = feedback._day(now)
        text = fb.group_summary(day)
        if not text:
            log.info("群反馈：今天没有反馈，不发群小结")
            return "今天还没有反馈，没发群小结。"
        chats = [c for c in sorted({c for i in fb.items if feedback._day(i["last_seen"]) == day for c in i["chats"]})
                 if self.is_feedback_group(c) and self._allowed_chat(c)]
        if not chats:
            return "今天的反馈都不在可发的反馈群里，没发群小结。"
        png, caption = self._summary_card_png(day)
        sent, failed = [], []
        for chat in chats:
            ok, how = False, "文字"
            if png:
                job = self.send(SendJob(chat=chat, image=png, source="control"))
                if job.ok:
                    ok, how = True, "分享图"
                    cap = self.send(SendJob(chat=chat, text=caption, source="control"))
                    if not cap.ok:
                        log.warning("群小结配图文字没发到 %s：%s", self.name_of(chat), cap.error)
                else:
                    log.warning("群小结分享图没发到 %s（%s），改发文字", self.name_of(chat), job.error)
            if not ok:
                job = self.send(SendJob(chat=chat, text=text, source="control"))
                ok = job.ok
            if ok:
                self.outreach.bot_posted(chat, now)
                sent.append(f"{self.name_of(chat)}（{how}）")
                log.info("群小结已发到 %s（%s）", self.name_of(chat), how)
            else:
                failed.append(self.name_of(chat))
                log.warning("群小结没发到 %s：%s", self.name_of(chat), job.error)
        out = f"群小结已发到 {'、'.join(sent)}" if sent else "群小结没发出去"
        return out + (f"；没发到：{'、'.join(failed)}" if failed else "") + "。"

    AGENT_LATE = 2 * 3600

    def _agent_watch(self, now: float) -> None:
        """派给代理超过 2 小时还没结果就提醒主人一次（错过了 PR 事件的，用 PR 缓存补上）；
        开 issue 的 token、代理凭据到期前 14 天每天提醒一次。"""
        texts = []
        for it in self.feedback.agent_waiting():
            issue_num = it["issue"]
            prs = [p for p in self.fuyu.fixes_for(issue_num) if fuyu._ts(p.get("created_at")) >= it["agent_at"] - 60]
            issues_map = getattr(self.fuyu, "issues", None) or {}
            cached_issue = issues_map.get(issue_num) or issues_map.get(str(issue_num)) or {}
            if prs:
                self.feedback.set_fields(it, agent_pr=prs[-1]["number"])
            elif cached_issue.get("state") == "closed":
                self.feedback.set_fields(it, agent_done=True)
            elif "claude-stuck" in (cached_issue.get("labels") or []):
                self.feedback.set_fields(it, agent_stuck=True)
                url = cached_issue.get("html_url") or f"https://github.com/{self.cfg.get('knowledge_repo') or self.fuyu.repo}/issues/{issue_num}"
                code = feedback.fb_code(it["id"])
                texts.append(f"【代理没修成】反馈 {code}「{it['title']}」→ issue #{issue_num}\n"
                             f"查到的情况在 issue 评论里：{url}\n可以补充线索后再 /fix {it['id']} [mac|win] [fg]，或者自己修。")
            elif now - it["agent_at"] > self.AGENT_LATE and not it.get("agent_late"):
                self.feedback.set_fields(it, agent_late=True)
                repo = self.cfg.get("knowledge_repo") or self.fuyu.repo
                where = it.get("agent_where") or "cloud"
                if where in ("mac", "local"):
                    look = "Mac 开着吗？日志在 ~/.fuxi-fix/logs/"
                elif where == "win":
                    look = "Windows 开着吗？请检查本机修复脚本日志"
                else:
                    look = f"看看运行记录：https://github.com/{repo}/actions/workflows/claude-fix.yml"
                texts.append(f"【代理还没结果】反馈 {feedback.fb_code(it['id'])}「{it['title']}」→ issue #{issue_num}，派出已超过 2 小时。\n{look}")
        gh = self.fixflow.gh
        if gh.ready and now - gh.checked_at > 86400:
            try:
                gh.check()
            except Exception as e:
                log.warning("检查开 issue 的 token 失败：%s", e)
        day = feedback._day(now)
        if self.feedback.meta.get("expiry_day") != day:
            soon = [f"{name}将在 {d} 到期" for name, d in self.token_expiry() if 0 <= (_date_ts(d) - now) / 86400 <= 14]
            soon += [f"{name}已在 {d} 过期" for name, d in self.token_expiry() if _date_ts(d) < now]
            if soon:
                self.feedback.meta["expiry_day"] = day
                self.feedback._save()
                texts.append("【到期提醒】" + "；".join(soon) + "。到期后 /修 用不了，记得换新的（步骤见 docs/feedback-loop.md）。")
        to = self.owner_chat() if hasattr(self, "owner_chat") else (self.masters[0] if self.masters else "filehelper")
        for text in texts:
            job = self.send(SendJob(chat=to, text=text, source="control"))
            if not job.ok:
                log.warning("云端代理提醒没发出去：%s", job.error)

    def token_expiry(self) -> list[tuple[str, str]]:
        """[(名称, YYYY-MM-DD)]：开 issue 的 token（GitHub 响应头）、代理凭据（设置「代理凭据到期」）。"""
        out = []
        if self.fixflow.gh.expires:
            out.append(("开 issue 的 token", self.fixflow.gh.expires[:10]))
        if self.cfg.get("agent_token_expires"):
            out.append(("代理凭据 CLAUDE_CODE_OAUTH_TOKEN", self.cfg.get("agent_token_expires")))
        return out

    def _fuyu_events(self, events: list[dict]) -> None:
        """浮屿仓库同步发现变化：发正式版时通知群里的反馈人（见 outreach.py）；按「浮屿动态」设置私聊主人（文件传输助手）。"""
        for e in events:
            if e.get("type") == "new_release" and e.get("prerelease") and hasattr(self, "autopilot"):
                try:
                    self.autopilot.on_prerelease(e["tag"], e.get("at") or "")
                except Exception:
                    log.exception("手动测试版的修好通知出错")
            if e.get("type") == "new_release" and not e.get("prerelease"):
                if self.cfg.get("outreach"):
                    threading.Thread(target=self.outreach.on_release, args=(e["tag"],), name="fix-notify", daemon=True).start()
                if hasattr(self, "autopilot"):
                    try:
                        self.autopilot.on_stable_release(e["tag"])
                    except Exception:
                        log.exception("自动驾驶正式版毕业标记出错")
        comm = getattr(self, "community", None)
        if comm is not None:
            try:
                comm.on_main_events(events, self.cfg.get("knowledge_repo") or self.fuyu.repo)
            except Exception:
                log.exception("主仓库外部 PR 通知出错")
        texts = []
        fb = getattr(self, "feedback", None)
        for e in events:   # /fix 派给代理的 issue 有结果了：不管「浮屿动态」怎么设都告诉主人
            if not fb:
                break
            if e.get("type") == "pr_opened":
                for it in fb.agent_items(e.get("refs") or []):
                    if it.get("agent_pr"):
                        continue
                    fb.set_fields(it, agent_pr=e["number"])
                    texts.append(f"【代理出 PR 了】反馈 {feedback.fb_code(it['id'])}「{it['title']}」→ issue #{it['issue']}\n"
                                 f"PR #{e['number']}：{e['title']}\n{e['url']}\n看过没问题回「合并」，我来转正式并合并。")
            elif e.get("type") == "pr_merged":
                for it in fb.agent_items(e.get("refs") or []):
                    if not it.get("agent_pr"):
                        fb.set_fields(it, agent_pr=e["number"])
            elif e.get("type") == "agent_stuck":
                for it in fb.agent_items([e["number"]]):
                    if it.get("agent_stuck") or it.get("agent_pr"):
                        continue
                    fb.set_fields(it, agent_stuck=True)
                    texts.append(f"【代理没修成】反馈 {feedback.fb_code(it['id'])}「{it['title']}」→ issue #{it['issue']}\n"
                                 f"它查到的情况写在 issue 评论里：{e['url']}\n可以补充线索后再 /fix {it['id']} [mac|win] [fg]，或者自己修。")
            elif e.get("type") == "issue_closed":
                for it in fb.agent_items([e["number"]]):
                    if not it.get("agent_done") and not it.get("agent_pr"):
                        fb.set_fields(it, agent_done=True)
        mode = self.cfg.get("fuyu_notify")
        if mode == "release":
            events = [e for e in events if e.get("type") == "new_release"]
        if events and mode != "off":
            lines = [fuyu.render_event(e) for e in events[:12]]
            if len(events) > 12:
                lines.append(f"……还有 {len(events) - 12} 条（/浮屿 看最近动态）")
            texts.append("【浮屿动态】\n" + "\n".join("- " + x for x in lines))
        if not texts:
            return
        text = "\n\n".join(texts)

        to = self.owner_chat() if hasattr(self, "owner_chat") else (self.masters[0] if self.masters else "filehelper")

        def go():   # 同步线程还拿着锁，发送可能要等几十秒，放到别的线程里
            job = self.send(SendJob(chat=to, text=text, source="control"))
            if not job.ok:
                log.warning("浮屿动态通知没发出去：%s", job.error)
        threading.Thread(target=go, name="fuyu-notify", daemon=True).start()
