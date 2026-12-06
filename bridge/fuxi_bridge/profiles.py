"""反馈人档案：按 wxid 记住群友用的平台、系统、浮屿版本、更新通道和显示器情况。

来源（越靠后越可信，同等可信时新的覆盖旧的）：
  chat   群友在反馈群里自己说的话里提到（「win11」「0.3.15」「我用的测试版」「双屏」）
  item   整理反馈时模型判断出的平台（只有一个反馈人时才记到他名下）
  diag   浮屿「复制诊断信息」生成的诊断码，原样贴进群里（见 diag.py）

用途：新反馈条目缺平台时用档案补上，开 issue / 自动驾驶分诊时带上环境；第一次报 bug 又没有档案时，
产品助手可以顺口问一句平台（每人只问一次，asked_at 记着）。

存在 /state/feedback/profiles.json：{wxid: {name, platform, os, version, channel, display[], updated_at,
  src{字段: 来源}, asked_at}}
"""

from __future__ import annotations

import json
import os
import re
import threading
import time

RANK = {"chat": 1, "item": 1, "diag": 2, "owner": 3}

_WIN = re.compile(r"(?<![a-z])win(?:dows)?\s*(7|8|10|11)?(?![a-z])", re.I)
_MAC = re.compile(r"mac\s*os\s*(\d{2})|macos(\d{2})|(?<![a-z])(sonoma|sequoia|tahoe|ventura)(?![a-z])|"
                  r"(?<![a-z])(mac(?:book|mini)?|imac|m[1-4]\s*(?:pro|max|芯片)?)(?![a-z])|苹果电脑", re.I)
_MAC_NAMES = {"sonoma": "14", "sequoia": "15", "tahoe": "26", "ventura": "13"}
_VER = re.compile(r"(?<![\d.])v?(0\.\d{1,2}\.\d{1,2}(?:-beta\.\d{1,2})?)(?![\d.])", re.I)
_BETA = re.compile(r"(?:用|是|装|切|在)(?:的)?(?:测试版|测试通道|beta)", re.I)
_STABLE = re.compile(r"(?:用|是|装|切|在)(?:的)?(?:正式版|稳定版|正式通道)")
_DISPLAY = (
    (re.compile(r"双屏|多屏|两个显示器|两块屏|副屏|外接屏|扩展屏|多显示器"), "多显示器"),
    (re.compile(r"带鱼屏"), "带鱼屏"),
    (re.compile(r"(?<![\d])4k(?![a-z])", re.I), "4K"),
    (re.compile(r"(?<![\d])2k(?![a-z])", re.I), "2K"),
)
_SCALE = re.compile(r"缩放\s*(?:是|为|到|开了)?\s*(\d{3})\s*%|(\d{3})\s*%\s*(?:的)?缩放")


def parse_env(text: str) -> dict:
    """从一句话里认出平台、系统、浮屿版本、通道和显示器；认不出的字段不出现。"""
    s = text or ""
    out: dict = {}
    mac = _MAC.search(s)
    win = _WIN.search(s)
    if win and not mac:
        out["platform"] = "Windows"
        if win.group(1):
            out["os"] = f"Windows {win.group(1)}"
    elif mac and not win:
        out["platform"] = "macOS"
        num = mac.group(1) or mac.group(2) or _MAC_NAMES.get((mac.group(3) or "").lower(), "")
        if num:
            out["os"] = f"macOS {num}"
    v = _VER.search(s)
    if v:
        out["version"] = v.group(1).lower()
        if "-beta" in out["version"]:
            out["channel"] = "beta"
    if "channel" not in out:
        if _BETA.search(s):
            out["channel"] = "beta"
        elif _STABLE.search(s):
            out["channel"] = "stable"
    disp = [name for rx, name in _DISPLAY if rx.search(s)]
    sc = _SCALE.search(s)
    if sc:
        disp.append(f"缩放 {sc.group(1) or sc.group(2)}%")
    if disp:
        out["display"] = disp
    return out


_DIAG_VER = re.compile(r"(?:应用版本|App version)\s*[:：]\s*Fuyu\s+v?([\w.-]+)", re.I)
_DIAG_OS = re.compile(r"(?:操作系统|Operating system)\s*[:：]\s*(Windows build (\d+)[\d.]*|macOS (\d+)[\d.]*)", re.I)
_DIAG_CH = re.compile(r"(?:更新通道|Update channel)\s*[:：]\s*(\S+)", re.I)


def parse_diag(text: str) -> dict:
    """浮屿 设置 → 关于 →「诊断信息」复制出来的那段（中英文都认）；不是诊断信息返回空 dict。
    至少要有应用版本和操作系统两行，免得把聊天里随口说的「应用版本」当成诊断信息。"""
    s = text or ""
    ver, osm = _DIAG_VER.search(s), _DIAG_OS.search(s)
    if not ver or not osm:
        return {}
    out: dict = {"version": ver.group(1).lower()}
    if osm.group(2):
        build = int(osm.group(2))
        out.update(platform="Windows", os="Windows 11" if build >= 22000 else "Windows 10", build=build)
    else:
        out.update(platform="macOS", os=f"macOS {osm.group(3)}")
    ch = _DIAG_CH.search(s)
    if ch:
        out["channel"] = "beta" if re.search(r"测试|beta", ch.group(1), re.I) else "stable"
    elif "-beta" in out["version"]:
        out["channel"] = "beta"
    return out


def env_text(p: dict | None) -> str:
    """「Windows 11 · 浮屿 0.3.15 · 测试版 · 多显示器」；什么都不知道返回空串。"""
    if not p:
        return ""
    parts = [p.get("os") or p.get("platform") or ""]
    if p.get("version"):
        parts.append(f"浮屿 {p['version']}")
    if p.get("channel"):
        parts.append({"beta": "测试版", "stable": "正式版"}.get(p["channel"], p["channel"]))
    parts += p.get("display") or []
    return " · ".join(x for x in parts if x)


class Profiles:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        try:
            with open(path, encoding="utf-8") as f:
                self.data: dict[str, dict] = json.load(f)
        except (OSError, ValueError):
            self.data = {}

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        with open(self.path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=1)
        os.replace(self.path + ".tmp", self.path)

    def get(self, wxid: str) -> dict:
        with self._lock:
            return dict(self.data.get(wxid) or {})

    def update(self, wxid: str, name: str, env: dict, source: str = "chat", ts: float | None = None) -> list[str]:
        """把认出的字段写进档案，来源不比原来的低才覆盖；返回改了哪些字段。"""
        if not wxid or not env:
            return []
        ts = ts or time.time()
        rank = RANK.get(source, 1)
        changed: list[str] = []
        with self._lock:
            p = self.data.setdefault(wxid, {})
            src = p.setdefault("src", {})
            if name:
                p["name"] = name
            for k in ("platform", "os", "version", "channel"):
                v = env.get(k)
                if not v or p.get(k) == v:
                    continue
                if p.get(k) and RANK.get(src.get(k, "chat"), 1) > rank:
                    continue
                if k == "platform" and p.get("platform") and p["platform"] != v:
                    p.pop("os", None)   # 换了平台，旧系统版本作废
                p[k] = v
                src[k] = source
                changed.append(k)
            if env.get("display"):
                old = p.get("display") or []
                scaled = any(x.startswith("缩放") for x in env["display"])
                keep = [d for d in old if not (scaled and d.startswith("缩放"))]
                new = list(dict.fromkeys([*env["display"], *keep]))[:4]
                if new != old:
                    p["display"] = new
                    src["display"] = source
                    changed.append("display")
            if changed:
                p["updated_at"] = ts
                self._save()
            elif not p.get("updated_at") and len(p) <= 2 and not p.get("asked_at"):
                self.data.pop(wxid, None)
        return changed

    def learn(self, wxid: str, name: str, text: str, ts: float | None = None) -> list[str]:
        """群友自己说的话（只看本人打的字）里认出的环境写进档案；贴的是浮屿诊断信息就按诊断码记（更可信）。"""
        diag = parse_diag(text)
        if diag:
            return self.update(wxid, name, diag, "diag", ts)
        return self.update(wxid, name, parse_env(text), "chat", ts)

    def platform(self, wxid: str) -> str:
        return self.get(wxid).get("platform") or ""

    def env(self, wxid: str) -> str:
        return env_text(self.get(wxid))

    def should_ask(self, wxid: str) -> bool:
        """没有平台、也没问过：可以顺口问一句。"""
        p = self.get(wxid)
        return bool(wxid) and not p.get("platform") and not p.get("asked_at")

    def mark_asked(self, wxid: str, name: str = "", ts: float | None = None) -> None:
        with self._lock:
            p = self.data.setdefault(wxid, {})
            p["asked_at"] = ts or time.time()
            if name and not p.get("name"):
                p["name"] = name
            self._save()

    # ---- 测试员 ----
    def set_tester(self, wxid: str, name: str = "", on: bool = True, by: str = "self", chat: str = "",
                   ts: float | None = None) -> bool:
        """报名 / 退出测试员；返回状态有没有变。chat：在哪个群报的名（点名实测发到那个群）。"""
        if not wxid:
            return False
        with self._lock:
            p = self.data.setdefault(wxid, {})
            if name:
                p["name"] = name
            if chat:
                p["chat"] = chat
            was = bool(p.get("tester"))
            if on:
                p["tester"] = p.get("tester") or (ts or time.time())
                p["tester_by"] = p.get("tester_by") or by
            else:
                p.pop("tester", None)
                p.pop("tester_by", None)
            self._save()
            return was != on

    def testers(self, platform: str = "") -> list[tuple[str, dict]]:
        """测试员（可按平台筛）：测试版通道的排前面，其次最近没被点过名的。"""
        with self._lock:
            rows = [(w, dict(p)) for w, p in self.data.items() if p.get("tester")]
        if platform:
            rows = [(w, p) for w, p in rows if p.get("platform") == platform]
        rows.sort(key=lambda r: (r[1].get("channel") != "beta", float(r[1].get("called_at") or 0)))
        return rows

    def mark_called(self, wxids: list[str], ts: float | None = None) -> None:
        with self._lock:
            for w in wxids:
                if w in self.data:
                    self.data[w]["called_at"] = ts or time.time()
            self._save()

    def stats(self) -> dict:
        with self._lock:
            ps = list(self.data.values())
        known = [p for p in ps if p.get("platform")]
        return {"total": len(ps), "platform": len(known),
                "windows": sum(1 for p in known if p["platform"] == "Windows"),
                "macos": sum(1 for p in known if p["platform"] == "macOS"),
                "version": sum(1 for p in ps if p.get("version")),
                "beta": sum(1 for p in ps if p.get("channel") == "beta"),
                "testers": sum(1 for p in ps if p.get("tester"))}

    def brief(self) -> str:
        s = self.stats()
        if not s["total"]:
            return "还没有反馈人档案"
        return (f"档案 {s['total']} 人：知道平台 {s['platform']}（Windows {s['windows']}、macOS {s['macos']}），"
                f"知道版本 {s['version']}，测试版 {s['beta']}，测试员 {s['testers']}")

    def find(self, query: str) -> list[tuple[str, dict]]:
        q = (query or "").strip()
        with self._lock:
            return [(w, dict(p)) for w, p in self.data.items() if q and (q == w or q in (p.get("name") or ""))]

    def listing(self, limit: int = 40) -> str:
        with self._lock:
            rows = sorted(self.data.items(), key=lambda kv: -float(kv[1].get("updated_at") or kv[1].get("asked_at") or 0))
        lines = [self.brief()]
        for w, p in rows[:limit]:
            env = env_text(p) or ("问过平台，还没回" if p.get("asked_at") else "未知")
            lines.append(f"- {p.get('name') or w}：{env}")
        return "\n".join(lines)

    def owner_set(self, wxid: str, name: str, text: str) -> list[str]:
        """主人手动补（/档案 名字 win11 0.3.15）：来源最高。"""
        return self.update(wxid, name, parse_env(text), "owner")
