"""反馈自动驾驶（服务器侧）：Mac 上的 scripts/fuxi-autopilot.py 来领活、回写结果，这里存进反馈条目并私聊主人。

分工（设计见 docs/feedback-autopilot.md）：
  Mac   轮询 GET /autopilot 领要分诊 / 主人批准开工的条目，用 agy 分诊、修、开 draft PR；
        每走一步 POST /feedback/N/autopilot 回写（triage / start / pr / stuck）。
  这里  把结果存到条目的 autopilot 字段（fuxi-fb show、/fb N 看得到），按 owner_notify_hours 私聊主人；
        主人用 /做 N、/别做 N 对「先问你」的方案拍板，/autopilot 看状态、暂停、换模式。

模式（设置「自动驾驶」）：off 关；triage 只分诊、私聊报告；pr 规则放行的直接修并出 draft PR。
不管哪个模式都不合并、不发版。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import TYPE_CHECKING

from . import feedback as fb

if TYPE_CHECKING:
    from .app import Bridge

log = logging.getLogger("fuxi.autopilot")

MODES = {"off": "关闭", "triage": "只分诊", "pr": "分诊并自动出 PR"}
DECISIONS = {"auto_fix": "直接修", "propose": "先问你", "needs_info": "要群友补信息", "reply": "回复就行",
             "ignore": "不用处理"}
LEVELS = {"low": "低", "medium": "中", "high": "高"}
SIZES = {"S": "小", "M": "中", "L": "大"}
KINDS = {"bug": "bug", "ux": "体验", "feature": "新功能", "question": "提问", "noise": "无关"}
TRIAGE_DAYS = 3            # 只分诊最近 3 天有动静的，刚打开时不把积压的旧反馈全跑一遍
STALE_RUN_SEC = 3 * 3600   # 开工 3 小时没回写，当作 Mac 那边断了，可以重新领
TEXT_LIMIT = 600


def _clip(v, n: int = TEXT_LIMIT) -> str:
    s = str(v or "").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _clean_triage(t: dict) -> dict:
    """只留已知字段、截断长文本：模型输出要进私聊和 /state，不能原样信任。"""
    out: dict = {}
    for k in ("kind", "decision", "risk", "effort", "verifiable", "severity"):
        if t.get(k) is not None:
            out[k] = _clip(t[k], 40)
    for k in ("valid", "product_call"):
        if k in t:
            out[k] = bool(t[k])
    try:
        out["confidence"] = max(0.0, min(1.0, float(t.get("confidence") or 0)))
    except (TypeError, ValueError):
        out["confidence"] = 0.0
    for k in ("summary", "reason", "root_cause", "duplicate_of", "fixed_in", "reply_draft", "question",
              "title_en", "release_note", "release_note_en"):
        if t.get(k):
            out[k] = _clip(t[k])
    for k in ("files", "plan", "checks"):
        v = t.get(k)
        if isinstance(v, list):
            out[k] = [_clip(x, 200) for x in v[:10] if str(x or "").strip()]
    return out


class Autopilot:
    def __init__(self, bridge: "Bridge", path: str):
        self.b = bridge
        self.path = path
        self._lock = threading.Lock()
        self._sending: set[int] = set()
        self.sync_send = False     # 测试里同步发
        self.meta = self._load()

    # ---- 状态 ----
    def _load(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_meta(self) -> None:
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.meta, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("保存自动驾驶状态失败：%s", e)

    def mode(self) -> str:
        m = self.b.cfg.get("autopilot_mode")
        return m if m in MODES else "off"

    @staticmethod
    def ap(it: dict) -> dict:
        return it.get("autopilot") or {}

    def _set(self, it: dict, **kw) -> dict:
        ap = dict(self.ap(it))
        ap.update(kw)
        self.b.feedback.set_fields(it, autopilot=ap)
        return ap

    def started_today(self, now: float | None = None) -> int:
        day = time.strftime("%Y-%m-%d", time.localtime(now or time.time()))
        return sum(1 for it in self.b.feedback.items
                   if self.ap(it).get("started_at")
                   and time.strftime("%Y-%m-%d", time.localtime(self.ap(it)["started_at"])) == day)

    # ---- Mac 领活 ----
    def _needs_triage(self, it: dict, now: float) -> bool:
        if it.get("status") not in ("new", "reopened") or it.get("category") == "question":
            return False
        if it.get("last_seen", 0) < now - TRIAGE_DAYS * 86400:
            return False
        ap = self.ap(it)
        if ap.get("stage") == "running":
            return False
        done_at = ap.get("triaged_at") or 0
        return not done_at or (it.get("status") == "reopened" and (it.get("reopened_at") or 0) > done_at)

    def _wants_work(self, it: dict, now: float) -> bool:
        ap = self.ap(it)
        if it.get("status") == "ignored" or ap.get("rejected"):
            return False
        if ap.get("stage") == "running":
            return now - (ap.get("started_at") or 0) > STALE_RUN_SEC
        if ap.get("stage") in ("pr", "stuck"):
            return False
        if ap.get("go"):
            return True
        return self.mode() == "pr" and ap.get("gate") == "auto_fix" and it.get("status") in ("new", "known", "reopened")

    def queue(self, now: float | None = None) -> dict:
        from .handlers import _feedback_row
        now = now or time.time()
        mode = self.mode()
        f = self.b.feedback
        triage, work = [], []
        if mode != "off":
            triage = [_feedback_row(f, it, quote_limit=12) for it in f.items if self._needs_triage(it, now)]
            work = [_feedback_row(f, it, quote_limit=12) for it in f.items if self._wants_work(it, now)]
        try:
            self.resend_pending(now)
        except Exception as e:
            log.warning("自动驾驶补发私聊失败：%s", e)
        cap = int(self.b.cfg.get("autopilot_daily_cap") or 0)
        return {"mode": mode, "daily_cap": cap, "started_today": self.started_today(now),
                "deny_paths": list(self.b.cfg.get("autopilot_deny_paths") or []),
                "repo": self.b.cfg.get("knowledge_repo") or getattr(self.b.fuyu, "repo", "") or "TixXin/Fuyu",
                "triage": triage[:5], "work": work[:3]}

    # ---- Mac 回写 ----
    def record(self, iid: int, body: dict, now: float | None = None) -> dict:
        now = now or time.time()
        it = self.b.feedback.get(iid)
        if not it:
            raise KeyError(f"没有 {fb.fb_code(iid)}")
        ev = str(body.get("event") or "")
        with self._lock:
            if ev == "triage":
                t = _clean_triage(body.get("triage") or {})
                gate = str(body.get("gate") or t.get("decision") or "propose")
                gate = gate if gate in DECISIONS else "propose"
                why = [_clip(x, 120) for x in (body.get("gate_why") or [])[:6]]
                ap = self._set(it, triage=t, gate=gate, gate_why=why, triaged_at=now, stage="triaged",
                               model=_clip(body.get("model"), 60))
                self._notify(it, self.card(it, ap), now)
            elif ev == "start":
                ap = self._set(it, stage="running", started_at=now, branch=_clip(body.get("branch"), 120), go=False)
                self.b.feedback.claim(iid, by="autopilot", branch=ap["branch"], note="自动驾驶在修")
            elif ev == "issue":
                ap = self._set(it, issue=int(body.get("issue") or 0) or None)
            elif ev == "pr":
                pr = int(body.get("pr") or 0)
                ap = self._set(it, stage="pr", pr=pr, pr_url=_clip(body.get("url"), 200), finished_at=now,
                               review=_clip(body.get("review"), 300), tests=_clip(body.get("tests"), 300))
                self.b.feedback.set_fields(it, agent_pr=pr, claimed_note=f"自动驾驶出了 draft PR #{pr}")
                self._notify(it, self._pr_text(it, ap), now)
            elif ev == "stuck":
                ap = self._set(it, stage="stuck", finished_at=now, stuck=_clip(body.get("reason"), 400))
                self.b.feedback.set_fields(it, status="known" if it.get("issue") else "new")
                self._notify(it, f"🤖 {fb.fb_code(iid)} 没修成：{ap['stuck']}\n"
                                 f"要人接手就 fuxi-fb claim {iid}，或补充说明后 /做 {iid} 再试一次。", now)
            else:
                raise ValueError("event 只能是 triage / start / issue / pr / stuck")
        if hasattr(self.b, "events"):
            self.b.events.publish("feedback", {"id": iid})
        return ap

    # ---- 私聊主人（持久发件箱）----
    # 先记进条目的 autopilot.outbox 再发，微信确认发出才删；桥接重启、发送失败都不会丢，
    # Mac 每 2 分钟来领活时（queue）顺手补发。2026-12-04 FB-51 的卡片就是刚交给发送线程桥接就被重新部署，丢了。
    def _notify(self, it: dict, text: str, now: float | None = None) -> None:
        now = now or time.time()
        box = list(self.ap(it).get("outbox") or [])
        if text not in [m["text"] for m in box]:
            box.append({"text": text, "at": now})
        self._set(it, outbox=box[-5:])
        self._deliver(it, now)

    def _deliver(self, it: dict, now: float | None = None) -> None:
        from . import outreach
        from .sending import SendJob

        now = now or time.time()
        iid = it["id"]
        if iid in self._sending or not self.ap(it).get("outbox"):
            return
        window = (self.b.cfg.get("owner_notify_hours") or "").strip()
        if window and not outreach.in_window(window, now):
            for m in self.ap(it)["outbox"]:
                self.b.notify_owner(m["text"], now)   # 时段外交给主人提醒的持久暂存，到点汇总发
            self._set(it, outbox=[], notified_at=now)
            return
        self._sending.add(iid)

        def go():
            try:
                for m in list(self.ap(it).get("outbox") or []):
                    job = self.b.send(SendJob(chat=self.b.owner_chat(), text=m["text"], source="control"))
                    if not job.ok:
                        log.warning("自动驾驶私聊 %s 没发出去：%s（Mac 下次来领活时重试）", fb.fb_code(iid), job.error)
                        return
                    rest = [x for x in self.ap(it).get("outbox") or [] if x["text"] != m["text"]]
                    self._set(it, outbox=rest, notified_at=time.time())
            except Exception as e:
                log.warning("自动驾驶私聊 %s 出错：%s", fb.fb_code(iid), e)
            finally:
                self._sending.discard(iid)

        if self.sync_send:
            go()
        else:
            threading.Thread(target=go, name=f"autopilot-dm-{iid}", daemon=True).start()

    def resend_pending(self, now: float | None = None) -> int:
        now = now or time.time()
        n = 0
        for it in self.b.feedback.items:
            ap = self.ap(it)
            if (ap.get("stage") == "triaged" and not ap.get("notified_at") and not ap.get("outbox")
                    and (ap.get("triaged_at") or 0) > now - 86400):
                self._set(it, outbox=[{"text": self.card(it, ap), "at": now}])   # 发件箱上线前分诊、没送达的
            box = self.ap(it).get("outbox") or []
            if box and now - min(m.get("at", 0) for m in box) > 60:
                self._deliver(it, now)
                n += 1
        return n

    # ---- 文案 ----
    def card(self, it: dict, ap: dict) -> str:
        t = ap.get("triage") or {}
        code = fb.fb_code(it["id"])
        gate = ap.get("gate") or "propose"
        head = f"🤖 {code} 分诊：{DECISIONS.get(gate, gate)}"
        if gate == "auto_fix" and self.mode() != "pr":
            head += "（当前模式只分诊，回 /做 {0} 才开工）".format(it["id"])
        bits = [KINDS.get(t.get("kind", ""), t.get("kind", "")), f"风险{LEVELS.get(t.get('risk', ''), '?')}",
                f"改动{SIZES.get(t.get('effort', ''), '?')}", f"把握 {int(round(t.get('confidence', 0) * 100))}%"]
        if t.get("product_call"):
            bits.append("涉及取舍")
        lines = [head, f"{it.get('title', '')}（提到 {it.get('count', 1)} 次）", "判断：" + "，".join(b for b in bits if b)]
        if t.get("duplicate_of"):
            lines.append(f"重复：{t['duplicate_of']}")
        if t.get("fixed_in"):
            lines.append(f"已修：{t['fixed_in']}")
        if t.get("reason"):
            lines.append(f"理由：{_clip(t['reason'], 160)}")
        if gate != t.get("decision") and ap.get("gate_why"):
            lines.append("规则拦下：" + "；".join(ap["gate_why"]))
        plan = t.get("plan") or []
        if plan and gate in ("auto_fix", "propose"):
            lines.append("方案：\n" + "\n".join(f"{i}. {_clip(p, 70)}" for i, p in enumerate(plan[:3], 1))
                         + (f"\n（共 {len(plan)} 步，/fb {it['id']} 看全部）" if len(plan) > 3 else ""))
        if t.get("question") and gate == "needs_info":
            lines.append(f"建议在群里问：{t['question']}")
        if t.get("reply_draft") and gate in ("reply", "needs_info"):
            lines.append(f"群回复草稿：{t['reply_draft']}")
        if gate == "propose":
            lines.append(f"回 /做 {it['id']} 开工（可带补充说明），/别做 {it['id']} 跳过")
        elif gate == "auto_fix" and self.mode() == "pr":
            lines.append(f"已排队自动修，出了 draft PR 告诉你；不想修回 /别做 {it['id']}")
        return "\n".join(lines)

    @staticmethod
    def _pr_text(it: dict, ap: dict) -> str:
        lines = [f"🤖 {fb.fb_code(it['id'])} 出了 draft PR #{ap.get('pr')}：{it.get('title', '')}"]
        if ap.get("tests"):
            lines.append(f"自测：{ap['tests']}")
        if ap.get("review"):
            lines.append(f"交叉审查：{ap['review']}")
        if ap.get("pr_url"):
            lines.append(ap["pr_url"])
        lines.append("看过没问题回「合并」。")
        return "\n".join(lines)

    # ---- 主人指令 ----
    def command(self, arg: str) -> str:
        a = arg.strip()
        low = a.lower()
        if low in ("", "状态", "status"):
            return self.status()
        if low in ("暂停", "pause", "off", "关", "关闭"):
            if self.mode() != "off":
                self.meta["prev_mode"] = self.mode()
                self._save_meta()
            self.b.cfg.set("autopilot_mode", "off")
            return "自动驾驶已暂停（正在跑的那条做完当前一步就停）。/autopilot 恢复"
        if low in ("恢复", "resume", "on", "开"):
            prev = self.meta.get("prev_mode") or "triage"
            self.b.cfg.set("autopilot_mode", prev)
            return f"自动驾驶已恢复：{MODES[prev]}"
        parts = a.split(maxsplit=1)
        if parts[0] in ("模式", "mode") and len(parts) == 2:
            want = parts[1].strip()
            for k, zh in MODES.items():
                if want in (k, zh):
                    self.b.cfg.set("autopilot_mode", k)
                    return f"自动驾驶模式：{zh}"
            return "模式只能是：" + " / ".join(f"{k}（{v}）" for k, v in MODES.items())
        return "用法：/autopilot [状态|暂停|恢复|模式 off/triage/pr]；/做 N 批准开工；/别做 N 跳过"

    def status(self, now: float | None = None) -> str:
        now = now or time.time()
        items = self.b.feedback.items
        recent = [it for it in items if (self.ap(it).get("triaged_at") or 0) > now - 7 * 86400]
        by_gate: dict[str, int] = {}
        for it in recent:
            g = self.ap(it).get("gate") or "?"
            by_gate[g] = by_gate.get(g, 0) + 1
        running = [fb.fb_code(it["id"]) for it in items if self.ap(it).get("stage") == "running"]
        waiting = [fb.fb_code(it["id"]) for it in items
                   if self.ap(it).get("gate") == "propose" and not self.ap(it).get("go")
                   and not self.ap(it).get("rejected") and self.ap(it).get("stage") == "triaged"
                   and it.get("status") != "ignored"]
        prs = [f"{fb.fb_code(it['id'])}→#{self.ap(it)['pr']}" for it in items
               if self.ap(it).get("stage") == "pr" and (self.ap(it).get("finished_at") or 0) > now - 7 * 86400]
        cap = int(self.b.cfg.get("autopilot_daily_cap") or 0)
        lines = [f"自动驾驶：{MODES[self.mode()]}；今天开工 {self.started_today(now)}/{cap}",
                 "近 7 天分诊：" + ("，".join(f"{DECISIONS.get(k, k)} {v}" for k, v in by_gate.items()) or "无")]
        if running:
            lines.append("在修：" + "、".join(running))
        if waiting:
            lines.append("等你拍板：" + "、".join(waiting))
        if prs:
            lines.append("出了 PR：" + "、".join(prs))
        return "\n".join(lines)

    def approve(self, arg: str, go: bool = True) -> str:
        parts = arg.strip().split(maxsplit=1)
        iid = fb.parse_fb_id(parts[0]) if parts else None
        cmd = "/做" if go else "/别做"
        if iid is None:
            return f"用法：{cmd} 51（或 FB-51）" + ("，后面可以带补充说明" if go else "")
        it = self.b.feedback.get(iid)
        if not it:
            return f"没有 {fb.fb_code(iid)}"
        ap = self.ap(it)
        if not go:
            self._set(it, go=False, rejected=True)
            return f"{fb.fb_code(iid)} 不自动处理了。" + ("（正在跑的这一轮会做完）" if ap.get("stage") == "running" else "")
        if it.get("status") == "ignored":
            return f"{fb.fb_code(iid)} 已忽略，先 fuxi-fb unignore {iid}。"
        if ap.get("stage") == "running":
            return f"{fb.fb_code(iid)} 已经在修了。"
        if ap.get("stage") == "pr":
            return f"{fb.fb_code(iid)} 已经出了 draft PR #{ap.get('pr')}，要重做先在 GitHub 上关掉它。"
        if self.mode() == "off":
            return "自动驾驶关着，先 /autopilot 恢复。"
        note = parts[1].strip() if len(parts) > 1 else ""
        self._set(it, go=True, rejected=False, note=_clip(note, 300), stage="approved")
        return f"好，{fb.fb_code(iid)} 排上了，Mac 几分钟内开工，出了 draft PR 告诉你。"
