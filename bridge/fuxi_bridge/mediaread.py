"""读懂群友发来的文件和录屏：反馈群里的日志 / 文本 / zip 文件读出报错行交模型总结，录屏抽 4 帧拼成一张图交看图模型。
结果以「（文件内容：…）」「（视频内容：…）」补写到反馈收件箱那条消息上，整理反馈、开 issue、自动驾驶分诊都看得到。

文件：微信会自动下载不太大的文件到 <账号目录>/msg/file/<YYYY-MM>/<文件名>（同名的加「(1)」）；按消息时间的月份
（和前一个月）找名字对得上、修改时间离消息最近的那个。只读文本类（.log .txt .json .md .csv .yaml .ini .toml .xml
.ips .crash）和 zip 里的文本文件，最多读 2 MB；摘录 = 含 error / warn / panic / 失败 这类词的行 + 结尾 40 行。
录屏：mp4 按时长取 15% / 40% / 65% / 90% 四帧，每帧缩到 640 宽，2×2 拼成一张 JPEG。
"""

from __future__ import annotations

import logging
import os
import re
import time
import zipfile

log = logging.getLogger("fuxi.mediaread")

TEXT_EXT = (".log", ".txt", ".json", ".md", ".csv", ".yaml", ".yml", ".ini", ".toml", ".xml", ".ips", ".crash", ".out")
MAX_READ = 2 << 20
EXCERPT_CHARS = 3500
TAIL_LINES = 40
_HOT = re.compile(r"error|err\]|warn|panic|exception|traceback|fatal|failed|failure|crash|denied|timeout|"
                  r"错误|失败|异常|崩溃|超时|拒绝", re.I)
_FILE_MSG = re.compile(r"^\[文件\] (.+?)(?:（\d+ KB）)?$")

FILE_PROMPT = ("下面是浮屿（桌面灵动岛软件）用户在群里发的文件「{name}」的内容摘录（报错行和结尾几十行）。"
               "用两三句话说清里面有什么报错或关键信息（浮屿版本、系统、出错的模块和报错原文的关键几个词），"
               "不要猜测；看不出明显报错就直说没看到明显报错。只输出这段话，不超过 150 字。")
VIDEO_PROMPT = ("这张图是一段屏幕录像按时间顺序截的 4 帧，排成 2×2：左上、右上、左下、右下依次是从早到晚。"
                "用户在反馈浮屿（屏幕顶部的桌面灵动岛软件）的问题。简要说每一帧里浮屿或相关窗口的样子和变化，"
                "抄下看得清的报错文字，最后一句总结看起来是什么问题。不猜测，看不清就说看不清。不超过 180 字。")


def file_title(text: str) -> str:
    """「[文件] fly-island.log（12 KB）」→ fly-island.log；不是文件消息返回空串。"""
    m = _FILE_MSG.match((text or "").strip().splitlines()[0] if text else "")
    return m.group(1).strip() if m else ""


def find_file(account_dir: str, title: str, ts: float) -> str | None:
    """微信自动下载的文件路径；没下载（太大或还没下完）返回 None。"""
    if not title or "/" in title or "\\" in title:
        return None
    stem, ext = os.path.splitext(title)
    pat = re.compile(re.escape(stem) + r"(?:\(\d+\))?" + re.escape(ext) + r"$")
    best: tuple[float, str] | None = None
    for month in {time.strftime("%Y-%m", time.localtime(ts)), time.strftime("%Y-%m", time.localtime(ts - 20 * 86400))}:
        d = os.path.join(account_dir, "msg", "file", month)
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for n in names:
            if n == title or pat.match(n):
                p = os.path.join(d, n)
                try:
                    gap = abs(os.path.getmtime(p) - ts)
                except OSError:
                    continue
                if best is None or gap < best[0]:
                    best = (gap, p)
    return best[1] if best else None


def _decode(data: bytes) -> str:
    for enc in ("utf-8", "gb18030", "utf-16"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def read_text(path: str) -> str:
    """文本类文件或 zip 里的文本文件内容（最多 MAX_READ 字节）；读不了返回空串。"""
    low = path.lower()
    try:
        if low.endswith(".zip"):
            out, budget = [], MAX_READ
            with zipfile.ZipFile(path) as z:
                for info in z.infolist():
                    if budget <= 0 or info.is_dir() or not info.filename.lower().endswith(TEXT_EXT):
                        continue
                    with z.open(info) as f:
                        data = f.read(min(budget, info.file_size))
                    budget -= len(data)
                    out.append(f"== {info.filename} ==\n{_decode(data)}")
            return "\n".join(out)
        if low.endswith(TEXT_EXT):
            with open(path, "rb") as f:
                size = os.path.getsize(path)
                if size > MAX_READ:
                    f.seek(size - MAX_READ)   # 日志看结尾
                return _decode(f.read(MAX_READ))
    except (OSError, zipfile.BadZipFile, RuntimeError) as e:
        log.info("读文件 %s 失败：%s", os.path.basename(path), e)
    return ""


def excerpt(text: str) -> str:
    """报错相关的行（去重、保持顺序）+ 结尾 TAIL_LINES 行，最多 EXCERPT_CHARS 字。"""
    lines = [ln.rstrip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    hot = [ln[:300] for ln in lines[:-TAIL_LINES] if _HOT.search(ln)]
    hot = list(dict.fromkeys(hot))[-60:]
    tail = [ln[:300] for ln in lines[-TAIL_LINES:]]
    out = "\n".join(hot + (["…"] if hot else []) + tail)
    return out[-EXCERPT_CHARS:]


def montage(path: str, width: int = 640) -> bytes:
    """mp4 抽 4 帧拼 2×2 的 JPEG；读不出帧抛 ValueError。"""
    import cv2
    import numpy as np

    cap = cv2.VideoCapture(path)
    try:
        n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if n <= 0:
            raise ValueError("视频没有帧")
        frames = []
        for frac in (0.15, 0.40, 0.65, 0.90):
            cap.set(cv2.CAP_PROP_POS_FRAMES, max(0, min(n - 1, int(n * frac))))
            ok, img = cap.read()
            if ok and img is not None:
                h, w = img.shape[:2]
                frames.append(cv2.resize(img, (width, max(1, int(h * width / w)))))
        if not frames:
            raise ValueError("视频读不出画面")
        while len(frames) < 4:
            frames.append(frames[-1])
        hgt = max(f.shape[0] for f in frames)
        frames = [cv2.copyMakeBorder(f, 0, hgt - f.shape[0], 0, 0, cv2.BORDER_CONSTANT, value=(0, 0, 0)) for f in frames]
        grid = np.vstack([np.hstack(frames[:2]), np.hstack(frames[2:])])
        ok, buf = cv2.imencode(".jpg", grid, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if not ok:
            raise ValueError("拼图编码失败")
        return buf.tobytes()
    finally:
        cap.release()


def clip_text(s: str, n: int = 300) -> str:
    s = re.sub(r"\s+", " ", (s or "").strip())
    return s if len(s) <= n else s[:n - 1] + "…"

