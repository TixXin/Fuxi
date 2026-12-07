"""定时重登：每隔几小时（随机）在微信里退出登录，等几秒再点「进入微信」登回来。

界面路径（Linux 微信 4）：主窗口左下角 ≡ → 设置 → 账号与存储 → 退出登录 → 确认框「确定」
→ 登录小窗「进入微信」。只有本机「登录方式」是「自动」（进入微信不用手机确认）且「保留聊天记录」
开着时才退出，否则什么都不点、关掉设置窗口。界面任务排在发送队列里，和发消息串行。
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

from .sending import SendJob

if TYPE_CHECKING:
    from .app import Bridge
    from .sender import Sender

log = logging.getLogger(__name__)

MENU_FROM_BOTTOM = 70     # ≡ 按钮：距主窗口左边 60、底边 70（窗口坐标）
MENU_X = 60
DEFAULT_HOURS = (3.0, 5.0)
RETRY_LATER = 600         # 暂停、熔断、微信本来就不在线时，10 分钟后再看
QR_HINTS = ("扫一扫", "扫码登录", "二维码")
WAIT_HINTS = ("手机上确认", "请在手机", "等待确认", "取消登录")


def parse_hours(text) -> tuple[float, float]:
    """「3-5」→ (3, 5)；「4」→ (4, 4)；不合法时用 3～5。最短 1 小时。"""
    nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", str(text or ""))][:2]
    if not nums:
        return DEFAULT_HOURS
    lo, hi = (nums[0], nums[-1])
    lo, hi = max(1.0, min(lo, hi)), max(1.0, max(lo, hi))
    return lo, hi


def _find(boxes, text: str):
    return next(((cx, cy) for cx, cy, t, _ in boxes if t.replace(" ", "") == text), None)


def _others(s: "Sender", main: str, min_w: int):
    return [w for w in s._windows() if w[0] != main and w[1] >= min_w]


def _wait(cond, timeout: float, step: float = 0.5) -> bool:
    end = time.monotonic() + timeout
    while True:
        if cond():
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(step)


def _toggle_on(bgr, cy: int) -> bool:
    """设置页这一行最右边的开关是不是绿的（开着）。"""
    h, w = bgr.shape[:2]
    reg = bgr[max(0, cy - 14):min(h, cy + 14), max(0, w - 220):max(0, w - 30)]
    if reg.size == 0:
        return False
    b, g, r = reg[..., 0].astype(int), reg[..., 1].astype(int), reg[..., 2].astype(int)
    return int(((g > 150) & (r < 120) & (g - b > 40)).sum()) >= 40


def check_settings(boxes, bgr) -> str:
    """退出前的把关：空串 = 可以退出，否则是不退出的原因。"""
    mode = _find(boxes, "登录方式")
    if not mode:
        return "没找到「登录方式」"
    auto = any(t.replace(" ", "") == "自动" and abs(cy - mode[1]) < 45 and cx > mode[0]
               for cx, cy, t, _ in boxes)
    if not auto:
        return "登录方式不是「自动」，退出后要手机确认"
    keep = _find(boxes, "保留聊天记录")
    if not keep:
        return "没找到「保留聊天记录」"
    if not _toggle_on(bgr, keep[1]):
        return "「保留聊天记录」没开，退出会丢记录"
    if not _find(boxes, "退出登录"):
        return "没找到「退出登录」按钮"
    return ""


def logout_relogin(s: "Sender", wait: float = 5.0, login_timeout: float = 60.0) -> str:
    """退出登录 → 等 wait 秒 → 进入微信。返回 ok 或没做成的原因（中文）。"""
    with s._lock:
        try:
            res = _logout(s)
            if res != "ok":
                return res
            log.warning("定时重登：已退出登录，%g 秒后进入微信", wait)
            time.sleep(wait)
            return _login(s, login_timeout)
        finally:
            s._current_chat = None


def logout_only(s: "Sender") -> str:
    """只退出登录（夜间下线）。返回 ok 或没做成的原因。"""
    with s._lock:
        try:
            return _logout(s)
        finally:
            s._current_chat = None


def login_only(s: "Sender", login_timeout: float = 60.0) -> str:
    """在登录小窗点「进入微信」（夜间下线结束）。已经登着返回 ok。"""
    with s._lock:
        try:
            return "ok" if s.window_state() == "ok" else _login(s, login_timeout)
        finally:
            s._current_chat = None


def _logout(s: "Sender") -> str:
    main = s.window()
    mh = next((hh for w, _, hh in s._windows() if w == main), 1280)
    s._click_in(main, MENU_X, mh - MENU_FROM_BOTTOM)
    time.sleep(0.8)
    menu = next(iter(_others(s, main, 150)), None)
    item = _find(s._ocr_boxes(menu[0]), "设置") if menu else None
    if not item:
        s._run("xdotool", "key", "Escape")
        return "没打开 ≡ 菜单里的「设置」"
    s._click_in(menu[0], *item)
    if not _wait(lambda: _others(s, main, 600), 5):
        return "设置窗口没出来"
    st = _others(s, main, 600)[0][0]
    logged_out = False
    try:
        time.sleep(0.8)
        boxes = s._ocr_boxes(st)
        tab = _find(boxes, "账号与存储")
        if tab:
            s._click_in(st, *tab)
            time.sleep(0.6)
            boxes = s._ocr_boxes(st)
        why = check_settings(boxes, s._capture(st).bgr)
        if why:
            return why
        s._click_in(st, *_find(boxes, "退出登录"))
        time.sleep(1.2)
        boxes = s._ocr_boxes(st)
        ok = _find(boxes, "确定")
        if not ok or not any("确定退出登录" in t for _, _, t, _ in boxes):
            return "没看到「确定退出登录」确认框"
        s._click_in(st, *ok)
        logged_out = True
    finally:
        if not logged_out:   # 什么都没退：关掉确认框和设置窗口
            for _ in range(2):
                if _others(s, main, 600):
                    s._run("xdotool", "key", "Escape")
                    time.sleep(0.5)
    if not _wait(lambda: s.window_state() == "login", 20):
        return "点了确定但没回到登录窗口"
    return "ok"


def _login(s: "Sender", login_timeout: float) -> str:
    wins = [w for w in s._windows() if w[1] >= 300]
    if not wins:
        return "退出后找不到登录窗口"
    login = max(wins, key=lambda w: w[1] * w[2])[0]
    boxes = s._ocr_boxes(login)
    btn = _find(boxes, "进入微信") or _find(boxes, "登录")
    if not btn:
        txt = " ".join(t for _, _, t, _ in boxes)
        return "要扫码登录" if any(h in txt for h in QR_HINTS) else f"登录窗口没有「进入微信」：{txt[:60]}"
    s._click_in(login, *btn)
    if _wait(lambda: s.window_state() == "ok", login_timeout, step=1.0):
        return "ok"
    txt = " ".join(t for _, _, t, _ in s._ocr_boxes(login)) if s.window_state() == "login" else ""
    return "在等手机确认" if any(h in txt for h in WAIT_HINTS) else f"{login_timeout:g} 秒内没登回来"


class ReloginCycle:
    """每轮在主循环里 tick 一次；到点就往发送队列里排一个退出重登任务。"""

    def __init__(self, rand=random.uniform):
        self.rand = rand
        self.next_at: float | None = None
        self.job: SendJob | None = None
        self.last: tuple[float, str] | None = None   # (时间, 结果)

    @property
    def busy(self) -> bool:
        return self.job is not None and not self.job.done.is_set()

    def _schedule(self, b: "Bridge", now: float) -> None:
        lo, hi = parse_hours(b.cfg.get("relogin_every"))
        self.next_at = now + self.rand(lo, hi) * 3600
        log.info("定时重登：下次在 %s", time.strftime("%m-%d %H:%M", time.localtime(self.next_at)))

    def tick(self, b: "Bridge", now: float | None = None) -> None:
        if not b.cfg.get("relogin_cycle"):
            self.next_at = None
            return
        now = time.time() if now is None else now
        if self.next_at is None:
            self._schedule(b, now)
            return
        if now < self.next_at or self.busy:
            return
        night = getattr(b, "night", None)
        if b.paused or (night and (night.busy or night.active(b, now))) or b.halted or b.sender.window_state() != "ok":
            self.next_at = now + RETRY_LATER
            return
        self._schedule(b, now)
        self.start_now(b)

    def start_now(self, b: "Bridge") -> SendJob:
        """立刻排一个退出重登任务（POST /relogin/cycle 手动触发也走这里）。"""
        if self.busy:
            return self.job
        self.job = b.enqueue(SendJob(chat="", source="gui", verify=False, action=lambda: self.run(b)))
        return self.job

    def run(self, b: "Bridge") -> str:
        res = logout_relogin(b.sender)
        self.last = (time.time(), res)
        if res == "ok":
            log.warning("定时重登：已重新登录")
            b._last_wx_state = "login"   # 下一轮 _relogin_tick 看到 login → ok，会重扫数据库密钥
        else:
            log.warning("定时重登没做成：%s", res)
        return res


def _minutes(spec: str) -> tuple[int, int] | None:
    """「02:00-06:00」→ (120, 360)；不合法返回 None。可以跨午夜（23:00-05:00）。"""
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", str(spec or ""))
    if not m:
        return None
    a, b = int(m[1]) * 60 + int(m[2]), int(m[3]) * 60 + int(m[4])
    return (a, b) if a != b and a < 1440 and b <= 1440 else None


def window_start(spec: str, now: float) -> float | None:
    """now 落在下线时段里时，返回这一段开始的时间戳（每晚一个，用来记「这一晚退过了」）；不在时段里返回 None。"""
    ab = _minutes(spec)
    if not ab:
        return None
    a, b = ab
    t = time.localtime(now)
    m = t.tm_hour * 60 + t.tm_min
    inside = a <= m < b if a < b else (m >= a or m < b)
    if not inside:
        return None
    midnight = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))
    start = midnight + a * 60
    return start - 86400 if start > now else start


class NightOffline:
    """夜间下线（设置「夜间下线」，如 02:00-06:00）：时段开始时退出微信登录，结束时点「进入微信」登回来。

    每晚只退一次：时段里有人手动登回来就不再退。时段里不自动重登、不定时重登，
    微信不在线也不算问题（不告警）。退出没成功 10 分钟后再试，每晚最多 3 次。

    微信退出登录几个小时后，「进入微信」就要在手机上确认或扫码（定时重登退 5 秒没事）。所以时段结束
    GRACE 秒后还没登上，就当登不回来：清空「夜间下线」这一项（夜里不再退），等微信登回来私聊主人。"""

    MAX_TRIES = 3
    GRACE = 300   # 自己登回来最多一两分钟（进入微信等 60 秒、再加自动重登一轮）

    def __init__(self, path: str = ""):
        self.path = path                      # 落盘：重启后还知道「这一晚是我们退的」、在不在等它登回来
        self.done_for: float | None = None   # 哪一晚（时段开始时间）已经退过了
        self.tries_for: float | None = None
        self.tries = 0
        self.retry_at = 0.0
        self.inside = False
        self.job: SendJob | None = None
        self.login_res = ""                   # 时段结束时「进入微信」的结果
        self._lk = threading.Lock()
        # logged_out：我们退出登录的那一晚（时段开始时间）；spec：当时的时段设置；
        # end_at：时段结束、在等它自己登回来；login_res：那时「进入微信」的结果；notice：登不回来，等微信登上后私聊主人
        self.st: dict = self._load()

    def _load(self) -> dict:
        if self.path:
            try:
                with open(self.path, encoding="utf-8") as f:
                    d = json.load(f)
                return d if isinstance(d, dict) else {}
            except (OSError, ValueError):
                pass
        return {}

    def _save(self, **kw) -> None:
        """改几项并落盘；值为 None 表示删掉这一项。"""
        with self._lk:
            for k, v in kw.items():
                if v is None:
                    self.st.pop(k, None)
                else:
                    self.st[k] = v
            if not self.path:
                return
            try:
                tmp = self.path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self.st, f, ensure_ascii=False)
                os.replace(tmp, self.path)
            except OSError as e:
                log.warning("保存夜间下线状态失败：%s", e)

    @property
    def busy(self) -> bool:
        return self.job is not None and not self.job.done.is_set()

    def active(self, b: "Bridge", now: float | None = None) -> bool:
        return window_start(b.cfg.get("night_offline") or "", time.time() if now is None else now) is not None

    def tick(self, b: "Bridge", now: float | None = None) -> None:
        now = time.time() if now is None else now
        start = window_start(b.cfg.get("night_offline") or "", now)
        if start is None:
            if self.inside or self.st.get("logged_out"):   # 重启后已经过了时段：照样登回来、看结果
                self.inside = False
                log.warning("夜间下线结束，进入微信")
                state = b.sender.window_state()
                if not self.busy and state == "login":
                    self.login_res = ""
                    self.job = b.enqueue(SendJob(chat="", source="gui", verify=False, action=lambda: self._login(b)))
                if self.st.get("logged_out") and state != "ok":
                    self._save(end_at=now)   # 是我们退的：看它能不能自己登回来
                self._save(logged_out=None)
            self._check_back(b, now)
            return
        if not self.inside:
            self.inside = True
            log.warning("夜间下线开始（%s）", b.cfg.get("night_offline"))
        if self.done_for == start or self.busy or now < self.retry_at:
            return
        if self.tries_for != start:
            self.tries_for, self.tries = start, 0
        if self.tries >= self.MAX_TRIES:
            return
        if b.sender.window_state() != "ok":   # 本来就不在线（掉线了）：不用退
            self.done_for = start
            return
        self.job = b.enqueue(SendJob(chat="", source="gui", verify=False, action=lambda: self._logout(b, start)))

    def _logout(self, b: "Bridge", start: float) -> str:
        res = logout_only(b.sender)
        if res == "ok":
            self.done_for = start
            self._save(logged_out=start, spec=b.cfg.get("night_offline") or "", end_at=None, login_res=None)
            log.warning("夜间下线：已退出微信登录")
        else:
            self.tries += 1
            self.retry_at = time.time() + RETRY_LATER
            log.warning("夜间下线没退成（第 %d 次）：%s", self.tries, res)
        return res

    def _login(self, b: "Bridge") -> str:
        res = login_only(b.sender)
        self.login_res = res
        self._save(login_res=res)
        if res == "ok":
            log.warning("夜间下线结束：已重新登录")
            b._last_wx_state = "login"   # 下一轮 _relogin_tick 重扫数据库密钥
        else:
            log.warning("夜间下线结束，登回来没成：%s（交给自动重登和告警）", res)
        return res

    def _check_back(self, b: "Bridge", now: float) -> None:
        """时段结束后：GRACE 内自己登回来就好；登不回来就关掉夜间下线，等微信登上再私聊主人。"""
        end, notice = self.st.get("end_at"), self.st.get("notice")
        if not end and not notice:
            return
        state = b.sender.window_state()
        if end:
            if state == "ok" and now - end <= self.GRACE:
                log.warning("夜间下线：微信自己登回来了")
                self._save(end_at=None, login_res=None)
            elif now - end > self.GRACE and not self.busy:
                self._give_up(b, end, now)
                notice = self.st.get("notice")
        if notice and state == "ok":
            b.notify_owner(self._owner_text(notice, now))
            self._save(notice=None)

    def _give_up(self, b: "Bridge", end: float, now: float) -> None:
        spec = self.st.get("spec") or ""
        why = self.login_res or self.st.get("login_res") or "进入微信后没登上"
        if spec and (b.cfg.get("night_offline") or "") == spec:
            b.cfg.set("night_offline", "")
            log.warning("夜间下线结束 %d 分钟了微信还没登回来（%s），要手机确认或扫码：已关掉夜间下线（原来 %s），"
                        "微信登上后私聊主人", (now - end) // 60, why, spec)
            self._save(end_at=None, login_res=None, notice={"end_at": end, "spec": spec, "why": why})
        else:   # 主人这期间改过设置：不动它，也不用再说
            log.warning("夜间下线结束 %d 分钟了微信还没登回来（%s）；设置已经改过，不再关", (now - end) // 60, why)
            self._save(end_at=None, login_res=None)

    @staticmethod
    def _owner_text(notice: dict, now: float) -> str:
        spec = notice.get("spec") or ""
        late = max(0, int((now - float(notice.get("end_at") or now)) // 60))
        back = time.strftime("%H:%M", time.localtime(now))
        return (f"夜间下线（{spec}）结束时微信没能自己登回来：退出登录几个小时后再「进入微信」，"
                f"微信要在手机上确认或扫码（{notice.get('why') or ''}）。{back} 才登上，比计划多离线了 {late} 分钟。\n"
                f"已自动关掉夜间下线，夜里不再退出登录。确实还要开：/设置 夜间下线 {spec}")
