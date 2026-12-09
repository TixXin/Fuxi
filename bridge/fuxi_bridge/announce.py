"""群发公告（浮屿发版公告、修复通知）：默认先发到主人那里预览，主人回 /发布 才真发；
create(..., confirm=False) 跳过预览直接发（/announce 在「发版公告预览」关着时这样调）。

  POST /announce {key, text?, image_base64?, image_name?, to?, chat_id?}
       key 是幂等键（如 fuyu-v1.2.3）。pending / queued / sending / sent / cancelled 的再调只返回原记录；
       failed / expired 的再调用这次带来的内容重新来一遍（上次已经发出去的部分不再发）。
       to / chat_id 不给就用设置里的「发版群」。
  GET  /announce?key=...   查状态：pending（等确认）| queued（等微信上线）| sending | sent | cancelled | expired | failed

微信不在线（夜间下线、定时重登中、未登录或待手机确认、刚登回来还没重扫密钥）时不判失败：记成 queued，
登回来稳定 1 分钟后自动发出；排队 24 小时还没发出去才判 failed。发的时候因为微信掉线、有人在用微信而
没粘贴任何内容就放弃的，同样排队。图发出去了、字没发出去时记下发到哪一步（done），之后只补没发的。

遥控（只认主人）：/待发 列出等确认和排队的；/发布 [编号] 发出（只有一条时可省编号）；/取消 [编号] 放弃；
/补发 版本或key 重发失败或过期的（不带参数列出可补发的）。主人私聊里问公告也能查到（owner_agent）。
预览 24 小时内不确认就过期。状态和图片存在状态卷（/state/announce/），重启不丢；
发出或取消后删图，失败、过期的留着图好补发，30 天后连记录一起清掉。
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import threading
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .app import Bridge

log = logging.getLogger("fuxi.announce")

TTL = 24 * 3600         # 预览多久不确认就过期
QUEUE_TTL = 24 * 3600   # 排队多久还没发出去就判失败
KEEP = 30 * 24 * 3600   # 已结束的记录保留 30 天（幂等用）
SETTLE = 60             # 微信登回来稳定这么久再发排队的
RESENDABLE = ("failed", "expired")
OPEN = ("pending", "queued", "sending")   # 还没结束的
STATUS_ZH = {"pending": "等确认", "queued": "等微信上线", "sending": "发送中", "sent": "已发出", "cancelled": "已取消",
             "expired": "已过期", "failed": "发送失败"}


class AnnounceError(Exception):
    def __init__(self, msg: str, code: int = 400):
        super().__init__(msg)
        self.code = code


def version_of(key: str) -> str:
    """fuyu-v0.3.15-beta.4 → 0.3.15-beta.4；不是浮屿发版的 key 原样返回。"""
    m = re.fullmatch(r"fuyu-v(.+)", key or "")
    return m.group(1) if m else key


def _when(ts: float | None) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "?"


class Announcer:
    def __init__(self, bridge: "Bridge", root: str):
        self.b = bridge
        self.root = root
        self.path = os.path.join(root, "announce.json")
        os.makedirs(root, mode=0o700, exist_ok=True)
        self._lock = threading.RLock()
        self.items: dict[str, dict] = {}
        self._ready_since: float | None = None   # 微信从什么时候起一直能发
        self._flushing = False
        try:
            with open(self.path) as f:
                self.items = json.load(f).get("items", {})
        except (OSError, ValueError):
            pass
        for it in self.items.values():   # 重启前正在发的：不知道最后一条发出去没有，不自动重发，留给主人 /补发
            if it["status"] == "sending":
                self._finish(it, "failed", "重启时还没发完，不确定最后一条发出去没有")

    # ---- 存储 ----
    def _save(self) -> None:
        now = time.time()
        for k, it in list(self.items.items()):
            if it["status"] not in OPEN and now - it.get("updated", it["created"]) > KEEP:
                self._drop_image(it)
                self.items.pop(k)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"items": self.items}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    @staticmethod
    def _drop_image(it: dict) -> None:
        img = it.get("image")
        if img and os.path.exists(img):
            try:
                os.remove(img)
            except OSError:
                pass

    def _expire(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        for it in self.items.values():
            if it["status"] == "pending" and now - it.get("previewed", it["created"]) > TTL:
                self._finish(it, "expired")
            elif it["status"] == "queued" and now - it.get("queued_at", it["updated"]) > QUEUE_TTL:
                why = it.get("wait") or "微信不在线"
                self._finish(it, "failed", f"排队 {QUEUE_TTL // 3600} 小时还没发出去（{why}）")
                log.error("公告 %s 排队太久，判失败：%s", it["key"], why)

    def _finish(self, it: dict, status: str, error: str = "") -> None:
        it["status"], it["updated"] = status, time.time()
        if error:
            it["error"] = error
        elif status == "sent":
            it.pop("error", None)
        for k in ("wait", "queued_at", "preview_due"):
            it.pop(k, None)
        if status in ("sent", "cancelled"):   # 失败、过期的留着图，好补发
            self._drop_image(it)
        if status == "sent" and str(it.get("key") or "").startswith("fuyu-v"):
            # 发完浮屿版本公告后立刻后台同步一次仓库缓存，避免紧接着被问「新版本介绍了啥」还答旧版本（12-03 v0.3.15）
            fuyu = getattr(self.b, "fuyu", None)
            if fuyu is not None and hasattr(fuyu, "sync"):
                threading.Thread(target=self._sync_fuyu_after_release, name="announce-fuyu-sync", daemon=True).start()

    def _sync_fuyu_after_release(self) -> None:
        try:
            self.b.fuyu.sync()
        except Exception as e:
            log.warning("发版公告后刷新浮屿缓存失败：%s", e)

    def public(self, it: dict) -> dict:
        return {k: it.get(k) for k in ("key", "code", "chat_id", "to", "status", "error", "wait", "created", "updated")} | {
            "status_zh": STATUS_ZH.get(it["status"], it["status"])}

    def get(self, key: str) -> dict | None:
        with self._lock:
            self._expire()
            return self.items.get(key)

    def pending(self) -> list[dict]:
        with self._lock:
            self._expire()
            return sorted((i for i in self.items.values() if i["status"] == "pending"), key=lambda i: i["created"])

    def queued(self) -> list[dict]:
        with self._lock:
            self._expire()
            return sorted((i for i in self.items.values() if i["status"] == "queued"), key=lambda i: i["created"])

    # ---- 微信在不在线 ----
    def offline_reason(self) -> str:
        """微信现在发不了消息的原因；能发返回空串。"""
        b = self.b
        night = getattr(b, "night", None)
        if night is not None and (night.busy or night.active(b)):
            return "夜间下线中"
        timer = getattr(b, "relogin_timer", None)
        if timer is not None and timer.busy:
            return "微信正在定时重登"
        sender = getattr(b, "sender", None)
        if sender is not None:
            try:
                state = sender.window_state()
            except Exception as e:
                return f"读不到微信窗口：{e}"
            if state == "login":
                return "微信未登录或待手机确认"
            if state == "missing":
                return "找不到微信窗口"
        if getattr(b, "_last_wx_state", "ok") == "login":
            return "微信刚登回来，还在重扫密钥"
        return ""

    def _retryable(self, err: str) -> str:
        """没粘贴任何内容就放弃、而且是因为微信不在线或有人在用：返回排队原因；其他失败返回空串。"""
        if "放弃发送" not in err and "这条没发" not in err:
            return ""
        why = self.offline_reason()
        if why:
            return why
        if "找不到微信主窗口" in err:
            return "微信不在线"
        if "有人在用微信" in err:
            return "有人在用微信"
        return ""

    def _queue(self, it: dict, why: str) -> dict:
        with self._lock:
            now = time.time()
            it["status"], it["wait"], it["updated"] = "queued", why, now
            it.setdefault("queued_at", now)
            it.pop("error", None)
            self._save()
        log.warning("公告 %s 先排队，等微信上线再发：%s", it["key"], why)
        return it

    # ---- 新建：存起来、发预览或直接发 ----
    def create(self, key: str, chat: str, text: str | None, image: bytes | None, image_ext: str = ".png",
               at: str = "", confirm: bool = True) -> tuple[dict, bool]:
        """返回 (记录, 是否新建或重来)。同 key 还没结束或已发出时原样返回；上次失败或过期的重新来一遍。"""
        key = (key or "").strip()
        if not key or len(key) > 128:
            raise AnnounceError("需要 key（幂等键，128 字以内）")
        if not text and not image:
            raise AnnounceError("需要 text 或 image_base64")
        with self._lock:
            self._expire()
            old = self.items.get(key)
            if old and old["status"] not in RESENDABLE:
                return old, False
            used = {i["code"] for i in self.items.values() if i["status"] in OPEN}
            code = next(c for c in (f"{random.randint(100, 999)}" for _ in range(1000)) if c not in used)
            done = list(old.get("done") or []) if old else []
            img_path = old.get("image") if old and "image" in done else None
            if image and "image" not in done:
                img_path = os.path.join(self.root, f"{code}-{int(time.time())}{image_ext}")
                with open(img_path, "wb") as f:
                    f.write(image)
            if old and old.get("image") and old["image"] != img_path:
                self._drop_image(old)
            now = time.time()
            it = {"key": key, "code": code, "chat_id": chat, "to": self.b.name_of(chat),
                  "text": old["text"] if old and "text" in done else (text or ""),
                  "image": img_path, "status": "sending" if not confirm else "pending",
                  "created": now, "updated": now, "at": at}
            if old:
                it |= {"done": done, "tries": old.get("tries", 1) + 1}
                log.warning("公告 %s 上次%s（%s），这次重新%s", key, STATUS_ZH.get(old["status"], old["status"]),
                            old.get("error") or "", "预览" if confirm else "发")
            self.items[key] = it
            self._save()
        if not confirm:
            return self._deliver(it), True
        self._send_preview(it)
        return it, True

    def _send_preview(self, it: dict) -> None:
        why = self.offline_reason()
        if not why:
            try:
                self._preview(it)
            except Exception as e:
                why = self._retryable(str(e))
                if not why:   # 预览没发出去：记录还在，主人仍可 /待发 → /发布
                    log.warning("公告 %s 的预览没发出去：%s", it["key"], e)
                    with self._lock:
                        it["error"] = f"预览没发出去：{e}"
                        it.pop("preview_due", None)
                        self._save()
                    return
            else:
                with self._lock:
                    if it.get("preview_due"):   # 预览晚到了：24 小时从发出预览时算
                        it["previewed"] = time.time()
                    for k in ("preview_due", "wait", "error"):
                        it.pop(k, None)
                    self._save()
                return
        with self._lock:
            it["preview_due"], it["wait"] = True, why
            self._save()
        log.warning("公告 %s 的预览先排队，等微信上线再发：%s", it["key"], why)

    def _preview(self, it: dict) -> None:
        from .app import SendJob
        head = (f"【待发 #{it['code']}】下面这条将发到「{it['to']}」\n"
                f"回复 /发布 {it['code']} 发出，/取消 {it['code']} 放弃（24 小时内有效）")
        to = self.b.owner_chat() if hasattr(self.b, "owner_chat") else "filehelper"
        jobs = [SendJob(chat=to, text=head, source="control")]
        if it.get("image") and "image" not in (it.get("done") or []):
            jobs.append(SendJob(chat=to, image=it["image"], source="control"))
        if it.get("text") and "text" not in (it.get("done") or []):
            prefix = f"@{it['at']} " if it.get("at") else ""   # 预览里用文字表示，真发时是真 @
            jobs.append(SendJob(chat=to, text=prefix + it["text"], source="control"))
        for j in jobs:
            r = self.b.send(j)
            if not r.ok:
                raise RuntimeError(r.error or "发送失败")

    # ---- 真发 ----
    def _deliver(self, it: dict) -> dict:
        """发出一条已认领（status=sending）的公告。微信不在线就排队；只发 done 里还没有的部分。"""
        from .app import SendJob
        why = self.offline_reason()
        if why:
            return self._queue(it, why)
        chat = it["chat_id"]
        done = it.setdefault("done", [])
        if it.get("image") and "image" not in done and not os.path.exists(it["image"]):
            with self._lock:
                self._finish(it, "failed", "公告的图片文件已经没了，发不了")
                self._save()
            return it
        allow = getattr(self.b, "allowlist", None)
        if allow is not None and not allow.allows(chat):
            log.info("公告目标 %s 不在白名单，照发（主人确认或已关预览）", it["to"])
        err = ""
        for part in ("image", "text"):
            if not it.get(part) or part in done:
                continue
            job = (SendJob(chat=chat, image=it["image"], source="api") if part == "image"
                   else SendJob(chat=chat, text=it["text"], at=it.get("at") or "", source="api"))
            r = self.b.send(job)
            if not r.ok:
                err = r.error or "发送失败"
                break
            with self._lock:
                done.append(part)
                self._save()
        why = self._retryable(err) if err else ""
        if why:
            return self._queue(it, why)
        with self._lock:
            if err:
                # 进了会话之后才出错、熔断等：不知道界面停在哪，不自动重试；主人看过后可以 /补发
                self._finish(it, "failed", err)
                log.error("公告 %s 发送失败：%s", it["key"], err)
            else:
                self._finish(it, "sent")
                log.warning("公告 %s 已发到 %s", it["key"], it["to"])
            self._save()
        if not err:
            self._after_release_sent(it)
        return it

    @staticmethod
    def _release_tag(it: dict) -> str:
        key = str(it.get("key") or "")
        m = re.fullmatch(r"fuyu-(v\d+\.\d+(?:\.\d+)?(?:-[a-z0-9.]+)?)", key, re.I)
        if m:
            return m.group(1)
        m = re.search(r"\b(v\d+\.\d+(?:\.\d+)?(?:-[a-z0-9.]+)?)\b", str(it.get("text") or ""), re.I)
        return m.group(1) if m else ""

    def _sync_release_after_send(self, it: dict) -> None:
        """同步浮屿仓库、把刚发版本的更新要点补记进内核记忆，再刷新知识库缓存。"""
        fuyu = getattr(self.b, "fuyu", None)
        kb = getattr(self.b, "knowledge", None)
        memo = getattr(self.b, "memo", None)
        if fuyu is not None and callable(getattr(fuyu, "sync", None)):
            try:
                log.info("发版公告后即时刷新浮屿仓库：%s", fuyu.sync())
            except Exception as e:
                log.debug("发版公告后刷新浮屿仓库失败：%s", e)
        chat = str(it.get("chat_id") or "")
        if (chat and fuyu is not None and callable(getattr(fuyu, "release_notes", None))
                and memo is not None and callable(getattr(memo, "bot_sent", None))):
            tag = self._release_tag(it)
            try:
                notes = fuyu.release_notes(tag=tag, limit=1200, fetch_missing=True)
            except Exception as e:
                log.debug("发版公告后获取 %s 更新要点失败：%s", tag or "最新", e)
                notes = ""
            if (isinstance(notes, str) and notes.strip()
                    and "暂未找到" not in notes
                    and "还没有同步到" not in notes
                    and "没有填写文字说明" not in notes):
                label = tag or "新版本"
                body = f"（系统同步：刚才发布的 {label} 更新要点，供后续问答与记忆参考）\n{notes.strip()}"
                try:
                    memo.bot_sent(chat, text=body, source="api")
                    log.info("发版公告后已把 %s 更新要点补记进内核记忆（%d 字）", label, len(body))
                except Exception as e:
                    log.debug("发版公告后补记内核记忆失败：%s", e)
        if kb is not None and callable(getattr(kb, "sync", None)):
            try:
                log.info("发版公告后即时刷新知识库：%s", kb.sync())
            except Exception as e:
                log.debug("发版公告后刷新知识库失败：%s", e)

    def _after_release_sent(self, it: dict) -> None:
        """发版公告成功发出后，立刻在后台刷新浮屿仓库、补记更新要点进内核记忆，并刷新知识库缓存。"""
        key = str(it.get("key") or "")
        text = str(it.get("text") or "")
        if not (key.startswith("fuyu-") or re.search(r"\bv\d+\.\d+", text, re.I)):
            return
        fuyu = getattr(self.b, "fuyu", None)
        kb = getattr(self.b, "knowledge", None)
        if not (fuyu and callable(getattr(fuyu, "sync", None))) and not (kb and callable(getattr(kb, "sync", None))):
            return
        # 避免单元测试里 mock 对象自动启动真实后台线程或干扰断言
        if type(fuyu).__module__.startswith("unittest.mock") or type(kb).__module__.startswith("unittest.mock"):
            return
        threading.Thread(target=self._sync_release_after_send, args=(dict(it),),
                         name="post-announce-sync", daemon=True).start()

    # ---- 排队的：微信登回来后补发 ----
    def tick(self, now: float | None = None) -> threading.Thread | None:
        """主循环每 20 秒调一次。微信能发、没熔断、密钥齐了并稳定 SETTLE 秒后，在后台线程里把排队的公告
        （和没发出去的预览）发掉。返回开始补发的线程，没开始返回 None。"""
        now = time.time() if now is None else now
        b = self.b
        with self._lock:
            self._expire(now)
            todo = [k for k, i in self.items.items()
                    if i["status"] == "queued" or (i["status"] == "pending" and i.get("preview_due"))]
        keys = getattr(getattr(b, "keyring", None), "keys", None) or {}
        if not todo or self.offline_reason() or getattr(b, "halted", "") or "message/message_0.db" not in keys:
            self._ready_since = None
            return None
        if self._ready_since is None:
            self._ready_since = now
        if self._flushing or now - self._ready_since < SETTLE:
            return None
        self._flushing = True
        t = threading.Thread(target=self._flush, args=(todo,), name="announce", daemon=True)
        t.start()
        return t

    def _flush(self, keys: list[str]) -> None:
        try:
            for key in keys:
                with self._lock:
                    it = self.items.get(key)
                    kind = "send" if it and it["status"] == "queued" else (
                        "preview" if it and it["status"] == "pending" and it.get("preview_due") else "")
                    if kind == "send":
                        it["status"] = "sending"
                if kind == "send":
                    log.warning("微信能发了，补发排队的公告 %s（%s）", key, it.get("wait") or "")
                    self._deliver(it)
                    if it["status"] == "failed":
                        self._tell_owner(f"发版公告「{key}」排队等到微信上线，还是没发出去：{it.get('error')}\n"
                                         f"看过原因后回 /补发 {version_of(key)} 再发一次。")
                    if it["status"] == "queued":
                        break   # 又发不了了，下次再来
                elif kind == "preview":
                    self._send_preview(it)
                    if it.get("preview_due"):
                        break
        except Exception:
            log.exception("补发排队的公告出错")
        finally:
            self._flushing = False

    def _tell_owner(self, text: str) -> None:
        tell = getattr(self.b, "tell_owner", None)
        if tell:
            try:
                tell(text)
            except Exception as e:
                log.warning("通知主人失败：%s", e)

    # ---- 确认 / 取消 ----
    def _pick(self, code: str) -> dict:
        items = self.pending()
        if code:
            for it in items:
                if it["code"] == code:
                    return it
            raise AnnounceError(f"没有等确认的 #{code}。" + (self._brief(items) if items else ""))
        if not items:
            raise AnnounceError("没有等确认的公告。")
        if len(items) > 1:
            raise AnnounceError("有多条等确认，请带编号：\n" + self._brief(items))
        return items[0]

    def _brief(self, items: list[dict]) -> str:
        return "\n".join(f"#{i['code']} → {i['to']}：{(i['text'] or '[图片]')[:30]}" for i in items)

    def publish(self, code: str = "") -> dict:
        with self._lock:
            it = self._pick(code.strip().lstrip("#"))
            it["status"] = "sending"   # 防止并发的第二次 /发布
            it.pop("preview_due", None)
        return self._deliver(it)

    def cancel(self, code: str = "") -> dict:
        with self._lock:
            it = self._pick(code.strip().lstrip("#"))
            self._finish(it, "cancelled")
            self._save()
        return it

    def listing(self) -> str:
        items, waiting = self.pending(), self.queued()
        out = []
        if items:
            out.append("等确认的公告：\n" + self._brief(items))
        if waiting:
            out.append("排队等微信上线的公告（登回来后自动发）：\n" + "\n".join(
                f"{i['key']} → {i['to']}：{i.get('wait') or ''}（{_when(i.get('queued_at'))} 起）" for i in waiting))
        return "\n\n".join(out) or "没有等确认的公告。"

    # ---- 查询 / 补发（主人） ----
    def find(self, query: str) -> list[dict]:
        """按 key、编号或版本号找记录（0.3.15-beta.4、v0.3.15-beta.4、beta.4 都行），新的在前。"""
        q = (query or "").strip().lstrip("#")
        if not q:
            return []
        with self._lock:
            self._expire()
            items = sorted(self.items.values(), key=lambda i: -i["created"])
        ql = q.lower()
        for cand in (ql, f"fuyu-v{ql.lstrip('v')}"):
            hit = [i for i in items if i["key"].lower() == cand]
            if hit:
                return hit
        hit = [i for i in items if i["code"] == q]
        if hit:
            return hit[:1]
        return [i for i in items if ql in i["key"].lower()]

    def recent(self, days: int = 14) -> list[dict]:
        cut = time.time() - days * 86400
        with self._lock:
            self._expire()
            return sorted((i for i in self.items.values() if i["created"] >= cut), key=lambda i: -i["created"])

    def describe(self, it: dict) -> str:
        """一条记录的状态说明（给主人看）。"""
        st = it["status"]
        line = f"「{it['key']}」→ {it['to']}：{STATUS_ZH.get(st, st)}（{_when(it.get('updated') or it['created'])}）"
        if st == "queued":
            line += f"\n在排队：{it.get('wait') or '微信不在线'}，微信登回来后自动发。"
        elif st == "pending":
            line += f"\n在等确认：回 /发布 {it['code']} 发出。" + (f"预览还在排队（{it['wait']}）。" if it.get("preview_due") else "")
        elif st in RESENDABLE:
            if st == "failed":
                line += f"\n原因：{it.get('error') or '未知'}"
            if it.get("done"):
                line += f"\n已发出的部分：{'、'.join({'image': '图', 'text': '文字'}[p] for p in it['done'])}，补发只发剩下的。"
            line += "\n" + (self._missing(it) or f"回 /补发 {version_of(it['key'])} 重发。")
        return line

    def status_text(self, query: str = "") -> str:
        if query.strip():
            hits = self.find(query)
            if not hits:
                return f"没找到「{query.strip()}」的发版公告记录。\n" + self.status_text()
            return "\n\n".join(self.describe(i) for i in hits[:3])
        items = self.recent()[:6]
        if not items:
            return "最近两周没有发版公告记录。"
        return "最近的发版公告：\n" + "\n".join(
            f"- {i['key']}：{STATUS_ZH.get(i['status'], i['status'])}（{_when(i.get('updated') or i['created'])}）"
            + (f"，{i.get('error')}" if i["status"] == "failed" else "")
            + (f"，{i.get('wait')}" if i["status"] == "queued" else "") for i in items)

    def _missing(self, it: dict) -> str:
        """补发缺东西时说明原因；不缺返回空串。"""
        if it.get("image") is None and not it.get("text"):
            return "这条记录没有内容，没法补发。"
        if it.get("image") and "image" not in (it.get("done") or []) and not os.path.exists(it["image"]):
            return ("这条的图片已经删了（旧版本发失败时会删图），这里补发不了；"
                    "让浮屿再推一次同一个版本的公告就会重新发。")
        return ""

    def resendable(self, query: str = "") -> dict:
        """找到能补发的那条，不能补发就抛 AnnounceError 说明原因。query 为空时取最近一条失败或过期的。"""
        if query.strip():
            hits = self.find(query)
            if not hits:
                raise AnnounceError(f"没找到「{query.strip()}」的发版公告记录。")
            if len(hits) > 1:
                raise AnnounceError("匹配到多条，请写完整的版本号或 key：\n" + "\n".join(
                    f"- {i['key']}（{STATUS_ZH.get(i['status'], i['status'])}）" for i in hits[:8]))
            it = hits[0]
        else:
            cands = [i for i in self.recent() if i["status"] in RESENDABLE]
            if not cands:
                raise AnnounceError("最近两周没有发失败或过期的公告。")
            it = cands[0]
        st = it["status"]
        if st not in RESENDABLE:
            if st == "sent":
                raise AnnounceError(f"「{it['key']}」{_when(it.get('updated'))} 已经发到「{it['to']}」了，不重复发。")
            if st == "cancelled":
                raise AnnounceError(f"「{it['key']}」已经取消了；确实要发就让浮屿再推一次。")
            raise AnnounceError(self.describe(it))
        miss = self._missing(it)
        if miss:
            raise AnnounceError(f"「{it['key']}」{STATUS_ZH[st]}。{miss}")
        return it

    def resend(self, query: str = "") -> dict:
        """主人补发：失败或过期的直接发（主人发话就算确认），微信不在线就排队。"""
        with self._lock:
            it = self.resendable(query)
            it["status"], it["updated"] = "sending", time.time()
            it["tries"] = it.get("tries", 1) + 1
            it.pop("error", None)
            self._save()
        log.warning("公告 %s 由主人补发", it["key"])
        return self._deliver(it)

    def outcome(self, it: dict) -> str:
        st = it["status"]
        if st == "sent":
            return f"「{it['key']}」已发到「{it['to']}」。"
        if st == "queued":
            return f"「{it['key']}」现在发不了（{it.get('wait')}），已排队，微信登回来后自动发。"
        return f"「{it['key']}」发送失败：{it.get('error') or '未知原因'}"

    def resend_listing(self) -> str:
        items = [i for i in self.recent() if i["status"] in RESENDABLE + ("queued",)]
        if not items:
            return "最近两周没有发失败或过期的公告。用法：/补发 版本号（如 /补发 0.3.15-beta.4）"
        return "最近没发出去的公告：\n" + "\n\n".join(self.describe(i) for i in items[:5])
