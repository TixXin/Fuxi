"""定时重登：每隔几小时（随机）在微信里退出登录，等几秒再点「进入微信」登回来。

界面路径（Linux 微信 4）：主窗口左下角 ≡ → 设置 → 账号与存储 → 退出登录 → 确认框「确定」
→ 登录小窗「进入微信」。只有本机「登录方式」是「自动」（进入微信不用手机确认）且「保留聊天记录」
开着时才退出，否则什么都不点、关掉设置窗口。界面任务排在发送队列里，和发消息串行。
"""

from __future__ import annotations

import logging
import random
import re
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
            return _logout_relogin(s, wait, login_timeout)
        finally:
            s._current_chat = None


def _logout_relogin(s: "Sender", wait: float, login_timeout: float) -> str:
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
    log.warning("定时重登：已退出登录，%g 秒后进入微信", wait)
    time.sleep(wait)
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
        if b.paused or b.halted or b.sender.window_state() != "ok":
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
