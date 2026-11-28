"""异常恢复后补回：微信掉线又登回来、人工解除熔断之后，把这段时间里没回的私聊和群消息补处理一遍。

掉线期间微信收不到消息，登回来后同步下来的消息时间都是旧的，正常轮询会当过期消息跳过（反馈照样收集）；
熔断期间消息照收，但回复发不出去。补回复用重启补回（Bridge._boot_catchup）的规则：
私聊补 bot 最后一条之后的，群里只补被 @ / 回复她 / 产品助手群的提问和反馈，按消息去重。
"""

from __future__ import annotations

import logging
import math
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .app import Bridge

log = logging.getLogger(__name__)

MIN_OUTAGE = 60        # 短于这么多秒的掉线（比如定时重登）不用补：消息还没过期，正常轮询会回
MARGIN = 300           # 往前多看 5 分钟：掉线前一刻收到、还没来得及回的
SETTLE = 30            # 恢复后等 30 秒再补：让微信把消息同步完、正常轮询先回掉没过期的
MAX_MINUTES = 720      # 最多回看 12 小时


class OutageCatchup:
    def __init__(self):
        self.down_since: float | None = None   # 微信从什么时候开始不在线
        self.since: float | None = None        # 待补回的起点；None = 没有待补的
        self.after = 0.0                       # 不早于这个时间补
        self.why = ""

    def request(self, since: float, why: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        self.since = since if self.since is None else min(self.since, since)
        self.after = now + SETTLE
        self.why = why if not self.why or self.why == why else f"{self.why}、{why}"
        log.warning("%s：%d 秒后补回 %s 起没回的消息", why, SETTLE, time.strftime("%H:%M", time.localtime(self.since)))

    def note_state(self, state: str, now: float | None = None) -> None:
        """每次巡检微信窗口状态时调用；掉线超过 MIN_OUTAGE 后恢复就排一次补回。"""
        now = time.time() if now is None else now
        if state != "ok":
            if self.down_since is None:
                self.down_since = now
            return
        down, self.down_since = self.down_since, None
        if down is not None and now - down >= MIN_OUTAGE:
            self.request(down - MARGIN, f"微信掉线 {int((now - down) // 60)} 分钟后恢复", now)

    def tick(self, b: "Bridge", now: float | None = None) -> int:
        """到点且能回复时补回；暂停、静默时段、密钥还没好时先留着，下次再看。返回补了几批。"""
        now = time.time() if now is None else now
        if self.since is None or now < self.after or self.down_since is not None:
            return 0
        if b.paused or b.halted or b.in_quiet_hours() or "session/session.db" not in b.keyring.keys:
            return 0
        mins = min(MAX_MINUTES, math.ceil((now - self.since) / 60))
        why, self.since, self.why = self.why, None, ""
        n = b._boot_catchup(minutes=mins, label="异常补回")
        log.warning("异常补回（%s）：回看 %d 分钟，提交 %d 批", why, mins, n)
        return n
