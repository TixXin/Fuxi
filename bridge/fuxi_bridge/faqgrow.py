"""问答沉淀：每周把群里问过、答过的问题整理成浮屿仓库 docs/faq.md 的 PR，主人看过回「合并」才进 main。

合进 main 后资料库同步会读到 docs/faq.md（答疑时和本地自定义问答一样优先级最高），以后同样的问题浮汐直接照着答。

时间：每周日 21:00（设置「问答沉淀」关掉就不做）；周日没在线的话周一白天补一次。
候选：近 8 天还有人提过、整理成「提问」类、没忽略、还没交给模型挑过的反馈条目（原话里有人问，也常有主人或浮汐的回答）。
交给模型：仓库里 docs/faq.md 已有的问题 + 本地自定义问答（/kb faq）+ 候选的原话 → 只挑答案在原话里说清楚了、以后别人
也会问、FAQ 里还没有的，写成「问 / 答」（只用原话里有的信息，不编版本和时间，不带群友名字）。
写法：docs/faq.md 不存在就新建（标题 + 一句说明），每条一个「## 问题」小节接在文件末尾；开 PR 不合并，私聊主人
PR 链接和问题列表，主人回「合并」走 prmerge 的合并预览。交给模型挑过的条目记下来，下周不再送。
token 用换群码那个（FUXI_GITHUB_QR_TOKEN）；没配就只把挑出来的问答私聊主人。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from typing import TYPE_CHECKING

from . import groupqr

if TYPE_CHECKING:
    from .app import Bridge

log = logging.getLogger("fuxi.faqgrow")

FAQ_PATH = "docs/faq.md"
HEADER = ("# 常见问题\n\n群里问过、答过的问题，浮汐（Fuxi）每周整理一次，维护者看过再合并。"
          "浮汐在群里答疑时优先参考这里。\n")
WEEKDAY = 6           # 周日
AT = (21, 0)
CATCH_UP = 20 * 3600  # 到点没在线，之后这么久内补一次
WINDOW = 8 * 86400
MAX_CANDS = 40
SYSTEM = """你在给浮屿（Windows / macOS 桌面灵动岛软件）维护常见问题文档。下面是这周群里有人问过的问题（含原话，原话里常有主人或浮汐的回答），以及 FAQ 里已经有的问题。
挑出值得写进 FAQ 的：答案在原话里说清楚了、以后别的用户也会问、FAQ 里还没有同一个问题。没回答、答案含糊、只跟某个人的特殊情况有关、闲聊，都不要。
答案只用原话里有的信息，不编、不猜版本号和时间；口语改成书面但保持简短（一到三句）；问题写成用户会问的样子；不要出现群友或主人的名字。
只输出 JSON：{"entries": [{"q": "问题", "a": "答案", "from": [条目编号]}]}，没有就给空列表。"""


def _norm(q: str) -> str:
    return re.sub(r"[\s？?。.!！，,、~～]+", "", q or "").lower()


def slot_before(now: float) -> float:
    """now 之前（含）最近一个周日 21:00 的时间戳。"""
    t = time.localtime(now)
    back = (t.tm_wday - WEEKDAY) % 7
    day = time.mktime((t.tm_year, t.tm_mon, t.tm_mday - back, AT[0], AT[1], 0, 0, 0, -1))
    return day if day <= now else day - 7 * 86400


def append_entries(text: str, entries: list[dict]) -> str:
    out = (text or HEADER).rstrip("\n") + "\n"
    for e in entries:
        out += f"\n## {e['q'].strip()}\n\n{e['a'].strip()}\n"
    return out


class FaqGrow:
    def __init__(self, bridge: "Bridge", root: str, gh: groupqr.GitHub | None = None):
        self.b = bridge
        self.root = root
        self._gh = gh
        os.makedirs(root, mode=0o700, exist_ok=True)
        self._busy = threading.Lock()
        self.state: dict = self._load()

    @property
    def gh(self) -> groupqr.GitHub:
        if self._gh is None:
            qr = getattr(self.b, "groupqr", None)
            self._gh = qr.gh if qr is not None else groupqr.GitHub(
                lambda: self.b.cfg.get("knowledge_repo") or "TixXin/Fuyu")
        return self._gh

    def _path(self) -> str:
        return os.path.join(self.root, "state.json")

    def _load(self) -> dict:
        try:
            with open(self._path(), encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
        return {"slot": 0.0, "seen": {}, "last": "", "last_error": ""}

    def _save(self) -> None:
        p = self._path()
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=1)
        os.replace(p + ".tmp", p)

    def _tell(self, msg: str) -> None:
        (getattr(self.b, "notify_owner", None) or self.b.tell_owner)(msg)

    # ---- 定时 ----
    def due(self, now: float) -> bool:
        slot = slot_before(now)
        return float(self.state.get("slot") or 0) < slot and now - slot < CATCH_UP

    def tick(self, now: float | None = None) -> None:
        now = now or time.time()
        if not self.b.cfg.get("faq_grow") or self.b.halted or not self.due(now):
            return
        if not self._busy.acquire(blocking=False):
            return
        try:
            self.state["slot"] = slot_before(now)
            self._save()
            msg = self.run(now)
            log.info("问答沉淀：%s", msg)
        except Exception as e:
            log.warning("问答沉淀失败：%s", e)
            self.state["last_error"] = f"{time.strftime('%m-%d %H:%M', time.localtime(now))} {e}"
            self._save()
            self._tell(f"【问答沉淀】这周没整理成：{e}（/kb 沉淀 可以再来一次）")
        finally:
            self._busy.release()

    # ---- 整理 ----
    def candidates(self, now: float) -> list[dict]:
        fb = getattr(self.b, "feedback", None)
        seen = self.state.get("seen") or {}
        items = [it for it in (getattr(fb, "items", None) or [])
                 if it.get("category") == "question" and it.get("status") != "ignored"
                 and float(it.get("last_seen") or 0) > now - WINDOW and str(it.get("id")) not in seen
                 and len(it.get("quotes") or []) >= 2]
        return items[-MAX_CANDS:]

    def existing(self) -> tuple[str, list[str]]:
        """(仓库里 docs/faq.md 原文，没有是空串；已有的问题：仓库的 + 本地自定义问答的)。"""
        text = ""
        if self.gh.ready:
            try:
                text = self.gh.get_file(FAQ_PATH).decode("utf-8")
            except groupqr.QrError as e:
                if "返回 404" not in str(e):
                    raise
        qs = re.findall(r"^##\s+(.+?)\s*$", text, re.M)
        kb = getattr(self.b, "knowledge", None)
        try:
            qs += [f["q"] for f in kb.faq_list()] if kb is not None and hasattr(kb, "faq_list") else []
        except Exception as e:
            log.warning("读本地问答失败：%s", e)
        return text, qs

    def pick(self, cands: list[dict], have: list[str]) -> list[dict]:
        complete = getattr(getattr(self.b, "feedback", None), "complete", None)
        if not complete:
            raise RuntimeError("没有可用的模型")
        prompt = ("FAQ 里已有的问题：\n" + ("\n".join(f"- {q}" for q in have) or "（无）")
                  + "\n\n这周群里的问题：\n" + "\n\n".join(
                      f"#{it['id']} {it.get('title') or ''}\n" + "\n".join(it.get("quotes") or []) for it in cands))
        raw = complete(SYSTEM, prompt)
        m = re.search(r"\{[\s\S]*\}", raw or "")
        if not m:
            raise RuntimeError("模型没有输出 JSON")
        data = json.loads(m.group(0))
        known = {_norm(q) for q in have}
        ids = {it["id"] for it in cands}
        out = []
        for e in data.get("entries") or []:
            if not isinstance(e, dict):
                continue
            q, a = str(e.get("q") or "").strip(), str(e.get("a") or "").strip()
            src = [x for x in e.get("from") or [] if x in ids]
            if not q or not a or not src or _norm(q) in known or len(q) > 80 or len(a) > 400:
                continue
            q = q.replace("\n", " ").lstrip("#").strip()
            known.add(_norm(q))
            out.append({"q": q, "a": a, "from": src})
        return out

    def run(self, now: float | None = None, dry: bool = False) -> str:
        now = now or time.time()
        cands = self.candidates(now)
        if not cands:
            self.state["last"] = f"{time.strftime('%m-%d', time.localtime(now))} 没有新的群问答"
            self._save()
            return "这周没有新的群问答"
        text, have = self.existing()
        entries = self.pick(cands, have)
        if dry:
            if not entries:
                return f"这周 {len(cands)} 条群问答，模型觉得都不用进 FAQ"
            return f"【预演】这周 {len(cands)} 条群问答里挑出 {len(entries)} 条（不开 PR、不记下）：\n" + "\n\n".join(
                f"{i}. {e['q']}\n   {e['a']}" for i, e in enumerate(entries, 1))
        seen = self.state.setdefault("seen", {})
        for it in cands:
            seen[str(it["id"])] = "skip"
        if not entries:
            self.state["last"] = f"{time.strftime('%m-%d', time.localtime(now))} {len(cands)} 条群问答，没有要进 FAQ 的"
            self._save()
            return f"这周 {len(cands)} 条群问答，没有要进 FAQ 的"
        listing = "\n".join(f"{i}. {e['q']}" for i, e in enumerate(entries, 1))
        if not self.gh.ready:
            self._save()
            msg = (f"【问答沉淀】这周挑出 {len(entries)} 条可以进 FAQ 的问答（没配 FUXI_GITHUB_QR_TOKEN，没开 PR）：\n"
                   + "\n\n".join(f"{i}. {e['q']}\n{e['a']}" for i, e in enumerate(entries, 1)))
            self._tell(msg)
            return msg
        title = f"docs(faq): add {len(entries)} questions answered in the WeChat group"
        body = ("浮汐每周把群里问过、答过的问题整理进 docs/faq.md，答案只用群里原话里有的信息。看过没问题再合并；"
                "不对的直接在 PR 里改或删。\n\n" + "\n".join(
                    f"- {e['q']}（群反馈 " + "、".join(f"FB-{x}" for x in e["from"]) + "）" for e in entries))
        branch = f"faq/weekly-{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}"
        res = self.gh.publish({FAQ_PATH: append_entries(text, entries).encode("utf-8")}, branch, title, body, merge=False)
        for e in entries:
            for x in e["from"]:
                seen[str(x)] = res["number"]
        # 只留最近的记录，免得一直长
        if len(seen) > 2000:
            self.state["seen"] = dict(list(seen.items())[-1500:])
        self.state.update(last=f"{time.strftime('%m-%d', time.localtime(now))} PR #{res['number']}（{len(entries)} 条）",
                          last_error="")
        self._save()
        msg = (f"【问答沉淀】这周群里答过的问题整理出 {len(entries)} 条新问答，开了 PR #{res['number']}：{res['url']}\n"
               f"{listing}\n看过没问题回「合并」，不对的在 PR 里改。")
        self._tell(msg)
        return msg

    # ---- 遥控 ----
    def status(self) -> str:
        st = self.state
        on = "开" if self.b.cfg.get("faq_grow") else "关"
        nxt = slot_before(time.time()) + 7 * 86400
        lines = [f"问答沉淀：{on}（每周日 21:00，下次 {time.strftime('%m-%d %H:%M', time.localtime(nxt))}）",
                 f"上次：{st.get('last') or '还没跑过'}"]
        if st.get("last_error"):
            lines.append(f"上次出错：{st['last_error']}")
        lines.append("/kb 沉淀：现在整理一次并开 PR；/kb 沉淀 预演：只看挑出了哪些，不开 PR")
        return "\n".join(lines)

    def command(self, arg: str) -> str:
        a = arg.strip()
        if a in ("状态", "status"):
            return self.status()
        dry = a in ("预演", "dry", "try")

        def go():
            if not self._busy.acquire(timeout=60):
                self.b.tell_owner("【问答沉淀】上一次还没做完")
                return
            try:
                out = self.run(dry=dry)
                if dry or not out.startswith("【问答沉淀】"):
                    self.b.tell_owner(out if out.startswith("【") else "【问答沉淀】" + out)
            except Exception as e:
                log.warning("问答沉淀出错：%s", e)
                self.b.tell_owner(f"【问答沉淀】出错：{e}")
            finally:
                self._busy.release()
        threading.Thread(target=go, name="faqgrow", daemon=True).start()
        return "开始整理这周的群问答" + ("（预演，不开 PR）" if dry else "") + "，模型挑完私聊你。"
