"""长文本 → 仿浮屿版本更新分享图的卡片图：纯 Pillow 绘制，服务器上不需要浏览器。

给私聊里主人助手（owner-agent）和遥控指令（/fb 等）的长回复用：≥600 字或 ≥8 个列表/标题行时画成一张图，
再配一句结论；画不出来（没字体、太长）就返回 None，调用方照旧发文字。胶囊上的标题跟内容走（「群反馈」「自动驾驶」…）。
结论只是引出列表的表头时不配（卡片里已经有了）。联网调研报告用 paginate 切成几张（research.py）。
"""

from __future__ import annotations

import io
import os
import re
import time

from PIL import Image, ImageDraw, ImageFilter, ImageFont

MIN_CHARS = 600
MIN_LINES = 8
SCALE = 2
WIDTH = 1080
MAX_HEIGHT = 7000            # 逻辑像素；再长的图微信里看不清，退回文字
SUMMARY_LIMIT = 120
FONT_PATHS = (
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "C:/Windows/Fonts/msyh.ttc",
)

BG = (3, 16, 31)
TEXT = (232, 244, 255)
MUTED = (143, 180, 217)
ACCENT = (111, 208, 255)
DOT = (108, 196, 255)
DOT2 = (127, 240, 192)
SOFT = (191, 216, 238)
CODE = (191, 230, 255)

LIST_RE = re.compile(r"^\s*(?:[-*•]\s|\d+[.、)]\s?|#{1,6}\s)")
MARKER_TAIL_RE = re.compile(r"\n\s*[↩⋯✓]\s*$")
MARKER_LINE_RE = re.compile(r"^\s*[↩⋯✓]\s*$")
TOKEN_RE = re.compile(r"[A-Za-z0-9_./:@#$%+\-=~]+|\s+|.")
# 不放在行首的标点：放不下也挂在上一行末尾（最多出界一个字，落在色块内边距里），免得「。」单独掉一行
NO_LINE_START = frozenset("，。、；：！？）」』》〉】…,.;:!?)]}%")


def strip_marker(text: str) -> str:
    return MARKER_TAIL_RE.sub("", (text or "").rstrip()).rstrip()


def worthy(text: str) -> bool:
    s = strip_marker(text)
    if not s:
        return False
    lines = sum(1 for ln in s.splitlines() if LIST_RE.match(ln))
    return len(s) >= MIN_CHARS or lines >= MIN_LINES


POINTER = "（详见上图）"   # replying._card_reply 在 summary 为空时的兜底；只剩这句就不用再发了


def nothing_more(text: str) -> bool:
    """发完卡片后剩下要发的那句是不是空的或只有「（详见上图）」——是就别再单发一条。"""
    s = (text or "").strip()
    return not s or s == POINTER


def summary(text: str, limit: int = SUMMARY_LIMIT) -> str:
    """配图的那句文字：第一句像结论的话，去掉 Markdown 记号。
    第一句只是引出列表的表头（以冒号结尾，如「最近 7 天的反馈（/fb 编号 看详情…）：」）就返回空串：
    卡片里已经有它了，单发出去就是一行孤零零的表头（12-07 13:22「看看群反馈」发完卡片又单发了这一行）。"""
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or MARKER_LINE_RE.match(line) or line.startswith(("```", "|")) or re.match(r"^:?-{3,}", line):
            continue
        line = re.sub(r"^(?:#{1,6}\s+|[-*•]\s+|\d+[.、)]\s*)", "", line)
        line = _plain(line)
        if not line:
            continue
        m = re.search(r"[。！？!?]", line)
        if m and m.end() < len(line):
            line = line[:m.end()]
        if line.endswith(("：", ":")):
            return ""
        return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"
    return ""


TITLE_MAX = 12
GENERIC_TITLES = {"结论", "总结", "小结", "概述", "摘要", "说明", "详情", "背景", "细节", "接下来", "下一步"}


def title(text: str, fallback: str = "浮汐") -> str:
    """卡片胶囊上的标题（调用方没给时）：第一个不泛泛的 Markdown 标题，
    或前几行里冒号 / 括号前那几个字（「最近 7 天的反馈（…）：」→「最近 7 天的反馈」）；都不像就用 fallback。"""
    lines = [ln.strip() for ln in strip_marker(text).splitlines() if ln.strip()]
    for ln in lines:
        m = re.match(r"^#{1,6}\s+(.*)$", ln)
        if m:
            t = _plain(m.group(1))
            if t and t not in GENERIC_TITLES and len(t) <= TITLE_MAX:
                return t
    for ln in lines[:3]:
        first = _plain(re.sub(r"^(?:#{1,6}\s+|[-*•]\s+|\d+[.、)]\s*)", "", ln))
        head = re.split(r"[：:（(，,。；;！!？?\[【]", first, maxsplit=1)[0].strip()
        if 2 <= len(head) <= TITLE_MAX and head not in GENERIC_TITLES:
            return head
    return fallback


def _plain(s: str) -> str:
    parts = re.split(r"(`[^`]+`)", re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1", s))
    return "".join(p[1:-1] if p.startswith("`") and p.endswith("`") and len(p) > 1 else p.replace("**", "")
                   for p in parts).replace("`", "").strip()


def sections(text: str) -> list[dict]:
    """把 Markdown 粗分成块：标题开一块，列表、段落、代码、表格行收进当前块。"""
    out: list[dict] = [{"title": "", "body": []}]
    in_code = False
    code: list[str] = []
    for raw in strip_marker(text).splitlines():
        line = raw.rstrip()
        if line.strip().startswith("```"):
            if in_code:
                out[-1]["body"].append(("pre", "\n".join(code)))
                code = []
            in_code = not in_code
            continue
        if in_code:
            code.append(line)
            continue
        if not line.strip():
            continue
        m = re.match(r"^\s*#{1,6}\s+(.*)$", line)
        if m:
            out.append({"title": _plain(m.group(1)), "body": []})
            continue
        if re.match(r"^\s*\|?\s*:?-{3,}", line):
            continue
        if line.lstrip().startswith("|"):
            cells = [_plain(c) for c in line.strip().strip("|").split("|")]
            out[-1]["body"].append(("row", " · ".join(c for c in cells if c)))
            continue
        m = re.match(r"^\s*\*\*([^*]+)\*\*[:：]?\s*$", line)
        if m:
            out[-1]["body"].append(("h4", _plain(m.group(1))))
            continue
        m = re.match(r"^(\s*)(?:[-*•]\s+|(\d+)[.、)]\s*)(.*)$", line)
        if m:
            depth = 1 if len(m.group(1).replace("\t", "  ")) >= 2 else 0
            out[-1]["body"].append((f"li{depth}", (f"{m.group(2)}. " if m.group(2) else "") + _plain(m.group(3))))
            continue
        out[-1]["body"].append(("p", _plain(line)))
    if in_code and code:
        out[-1]["body"].append(("pre", "\n".join(code)))
    return [s for s in out if s["body"] or s["title"]]


_fonts: dict[int, ImageFont.FreeTypeFont] = {}


def _font_path() -> str:
    return next((p for p in FONT_PATHS if os.path.exists(p)), "")


def _font(size: int) -> ImageFont.FreeTypeFont:
    if size not in _fonts:
        _fonts[size] = ImageFont.truetype(_font_path(), size * SCALE)
    return _fonts[size]


def _px(v: float) -> int:
    return int(round(v * SCALE))


def _wrap(text: str, size: int, width: int) -> list[str]:
    font = _font(size)
    lines: list[str] = []
    cur = ""
    for tok in TOKEN_RE.findall(text or ""):
        if font.getlength(cur + tok) <= width or (tok in NO_LINE_START and cur.strip()):
            cur += tok
            continue
        if cur.strip():
            lines.append(cur.rstrip())
        cur = tok.lstrip()
        while cur and font.getlength(cur) > width:
            cut = len(cur)
            while cut > 1 and font.getlength(cur[:cut]) > width:
                cut -= 1
            lines.append(cur[:cut])
            cur = cur[cut:]
    if cur.strip():
        lines.append(cur.rstrip())
    return lines or [""]


def _text_block(ops: list, x: float, y: float, text: str, size: int, color, width: float,
                lh: float = 1.5, bold: bool = False) -> float:
    step = size * lh
    for line in _wrap(text, size, _px(width)):
        ops.append(("text", x, y + step / 2, line, size, color, bold))
        y += step
    return y


def _tile_ops(sec: dict, inner_w: float) -> tuple[list, float]:
    ops: list = []
    y = 30.0
    if sec["title"]:
        y = _text_block(ops, 0, y, sec["title"], 22, ACCENT, inner_w, lh=1.3, bold=True) + 12
    prev = ""
    for kind, val in sec["body"]:
        if prev and (kind != prev or kind in ("p", "pre")) and not (prev.startswith("li") and kind.startswith("li")):
            y += 10
        if kind == "h4":
            y = _text_block(ops, 0, y + (6 if prev else 0), val, 26, TEXT, inner_w, lh=1.4, bold=True) + 4
        elif kind == "li0":
            ops.append(("dot", 6, y + 27 * 0.75, 5, DOT))
            y = _text_block(ops, 26, y, val, 27, TEXT, inner_w - 26) + 6
        elif kind == "li1":
            ops.append(("dot", 36, y + 24 * 0.75, 4, DOT2))
            y = _text_block(ops, 56, y, val, 24, SOFT, inner_w - 56) + 4
        elif kind == "row":
            y = _text_block(ops, 0, y + 4, val, 23, SOFT, inner_w) + 6
            ops.append(("line", 0, y, inner_w, (255, 255, 255, 22)))
            y += 2
        elif kind == "pre":
            box: list = []
            by = 18.0
            for line in val.splitlines() or [""]:
                by = _text_block(box, 22, by, line, 21, CODE, inner_w - 44, lh=1.45)
            h = by + 18
            ops.append(("box", 0, y, inner_w, h, 18, (0, 0, 0, 90)))
            ops.extend((op[0], op[1], op[2] + y, *op[3:]) for op in box)
            y += h
        else:
            y = _text_block(ops, 0, y, val, 27, TEXT, inner_w)
        prev = kind
    return ops, y + 26


def _background(w: int, h: int) -> Image.Image:
    sw, sh = max(8, w // 8), max(8, h // 8)
    base = Image.new("RGB", (sw, sh), BG)
    glows = (((0.0, 1.0), (900, 700), (0, 194, 255), 0.30), ((1.0, 0.55), (800, 700), (45, 91, 255), 0.26),
             ((0.9, 0.0), (700, 600), (122, 61, 255), 0.34), ((0.0, 0.0), (500, 400), (0, 255, 200), 0.10))
    for (fx, fy), (rx, ry), color, alpha in glows:
        mask = Image.new("L", (sw, sh), 0)
        cx, cy = fx * sw, fy * sh
        ex, ey = rx * SCALE / 8 * 0.7, ry * SCALE / 8 * 0.7
        ImageDraw.Draw(mask).ellipse((cx - ex, cy - ey, cx + ex, cy + ey), fill=int(255 * alpha))
        mask = mask.filter(ImageFilter.GaussianBlur(max(ex, ey) * 0.45))
        base = Image.composite(Image.new("RGB", (sw, sh), color), base, mask)
    return base.resize((w, h), Image.BICUBIC)


PAD = 56.0
TILE_PAD = 32.0
TILE_GAP = 22.0
ISLAND_H = 22 + 24 * 1.3 + 52 * 1.15 + 22
TILES_TOP = 64 + ISLAND_H + 22 + 24 * 1.4 + 44     # 第一块的上沿
FOOT_H = 4 + 26 + 22 * 1.4 + 56                     # 最后一块下沿到图底


def _tiles(text: str) -> list:
    return [_tile_ops(s, WIDTH - PAD * 2 - TILE_PAD * 2) for s in sections(text)]


def _height(tiles: list) -> float:
    return TILES_TOP + sum(th + TILE_GAP for _, th in tiles) + FOOT_H


def height(text: str) -> float | None:
    """画成卡片有多高（逻辑像素，不画）；没字体返回 None。"""
    return _height(_tiles(text)) if _font_path() else None


def _blocks(text: str, max_chars: int = 1200) -> list[str]:
    """Markdown 按空行切块：代码块整块不拆，标题单独起一块；太长的块按行再切（一块不至于一张卡片放不下）。"""
    out: list[str] = []
    cur: list[str] = []
    fence = False

    def flush():
        if cur:
            out.append("\n".join(cur))
            cur.clear()

    for line in strip_marker(text).splitlines():
        if line.strip().startswith("```"):
            fence = not fence
        elif not fence and (not line.strip() or re.match(r"^\s*#{1,6}\s", line)):
            flush()
            if not line.strip():
                continue
        cur.append(line)
        if not fence and sum(len(x) + 1 for x in cur) > max_chars:
            flush()
    flush()
    return out


def paginate(text: str, max_pages: int = 3, limit: float = MAX_HEIGHT) -> tuple[list[str], str]:
    """长 Markdown 切成几张卡片的内容，每张画出来不超过 limit 高，最多 max_pages 张；
    放不下的剩余原文放在第二项（空串 = 全放下了）。从小节中间接着的那张，开头补「小节标题（续）」。
    没有中文字体返回 ([], 原文)。"""
    if not _font_path():
        return [], text
    blocks = _blocks(text)
    pages: list[str] = []
    heading = ""
    i = 0
    while i < len(blocks) and len(pages) < max_pages:
        lead = f"## {heading}（续）\n\n" if pages and heading and not blocks[i].lstrip().startswith("#") else ""
        lo, hi = i, len(blocks)          # 找最多能放几块：高度随块数单调不减，二分
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _height(_tiles(lead + "\n\n".join(blocks[i:mid]))) <= limit:
                lo = mid
            else:
                hi = mid - 1
        if lo == i:                      # 一块都放不下（超长的单行）：只能截断
            return pages, "\n\n".join(blocks[i:])
        pages.append(lead + "\n\n".join(blocks[i:lo]))
        for b in blocks[i:lo]:
            m = re.match(r"^\s*#{1,6}\s+(.*)$", b.splitlines()[0])
            if m:
                heading = _plain(m.group(1))[:30]
        i = lo
    return pages, "\n\n".join(blocks[i:])


def render(text: str, head: str, sub: str = "", foot_left: str = "", foot_right: str = "",
           kicker: str = "浮汐") -> bytes | None:
    if not _font_path():
        return None
    pad = PAD
    tile_pad = TILE_PAD
    tiles = _tiles(text)
    if not tiles:
        return None

    t_w = _font(24).getlength(kicker) / SCALE
    v_w = _font(52).getlength(head) / SCALE
    island_w = min(WIDTH - pad * 2, max(t_w, v_w) + 40 + 56 + 60)
    island_h = ISLAND_H
    y = TILES_TOP
    tile_tops = []
    for _, th in tiles:
        tile_tops.append(y)
        y += th + TILE_GAP
    foot_y = y + 4
    card_h = _height(tiles)
    if card_h > MAX_HEIGHT:
        return None

    img = _background(WIDTH * SCALE, _px(card_h))
    d = ImageDraw.Draw(img, "RGBA")

    ix = (WIDTH - island_w) / 2
    d.rounded_rectangle((_px(ix - 2), _px(62), _px(ix + island_w + 2), _px(66 + island_h)), radius=_px(island_h / 2 + 2),
                        fill=(108, 196, 255, 40))
    d.rounded_rectangle((_px(ix), _px(64), _px(ix + island_w), _px(64 + island_h)), radius=_px(island_h / 2),
                        fill=(0, 0, 0, 255), outline=(255, 255, 255, 36), width=_px(1))
    d.text((_px(ix + 40), _px(64 + 22 + 24 * 0.65)), kicker, font=_font(24), fill=MUTED, anchor="lm")
    d.text((_px(ix + 40), _px(64 + 22 + 24 * 1.3 + 52 * 0.58)), head, font=_font(52), fill=(255, 255, 255),
           anchor="lm", stroke_width=_px(0.8), stroke_fill=(255, 255, 255))
    dcx, dcy = ix + island_w - 56 - 10, 64 + island_h / 2
    d.ellipse((_px(dcx - 16), _px(dcy - 16), _px(dcx + 16), _px(dcy + 16)), fill=(57, 224, 143, 50))
    d.ellipse((_px(dcx - 10), _px(dcy - 10), _px(dcx + 10), _px(dcy + 10)), fill=(57, 224, 143, 255))
    if sub:
        d.text((_px(WIDTH / 2), _px(64 + island_h + 22 + 24 * 0.7)), sub, font=_font(24), fill=MUTED, anchor="mm")

    for (ops, th), top in zip(tiles, tile_tops):
        d.rounded_rectangle((_px(pad), _px(top), _px(WIDTH - pad), _px(top + th)), radius=_px(32),
                            fill=(255, 255, 255, 15), outline=(255, 255, 255, 31), width=_px(1))
        ox, oy = pad + tile_pad, top
        for op in ops:
            kind = op[0]
            if kind == "text":
                _, x, yy, s, size, color, bold = op
                extra = {"stroke_width": _px(0.6), "stroke_fill": color} if bold else {}
                d.text((_px(ox + x), _px(oy + yy)), s, font=_font(size), fill=color, anchor="lm", **extra)
            elif kind == "dot":
                _, cx, cy, r, color = op
                d.ellipse((_px(ox + cx - r * 2), _px(oy + cy - r * 2), _px(ox + cx + r * 2), _px(oy + cy + r * 2)),
                          fill=(*color, 45))
                d.ellipse((_px(ox + cx - r), _px(oy + cy - r), _px(ox + cx + r), _px(oy + cy + r)), fill=(*color, 255))
            elif kind == "line":
                _, x, yy, w, color = op
                d.line((_px(ox + x), _px(oy + yy), _px(ox + x + w), _px(oy + yy)), fill=color, width=_px(1))
            elif kind == "box":
                _, x, yy, w, h, r, color = op
                d.rounded_rectangle((_px(ox + x), _px(oy + yy), _px(ox + x + w), _px(oy + yy + h)), radius=_px(r),
                                    fill=color)

    d.line((_px(pad), _px(foot_y), _px(WIDTH - pad), _px(foot_y)), fill=(255, 255, 255, 31), width=_px(1))
    fy = foot_y + 26 + 22 * 0.7
    if foot_left:
        d.text((_px(pad + 8), _px(fy)), foot_left, font=_font(22), fill=MUTED, anchor="lm")
    if foot_right:
        d.text((_px(WIDTH - pad - 8), _px(fy)), foot_right, font=_font(22), fill=TEXT, anchor="rm")

    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def save(root: str, name: str, data: bytes, keep: int = 30) -> str:
    os.makedirs(root, mode=0o700, exist_ok=True)
    path = os.path.join(root, f"{re.sub(r'[^A-Za-z0-9_-]', '_', name)}-{int(time.time() * 1000)}.png")
    with open(path, "wb") as f:
        f.write(data)
    try:
        old = sorted((os.path.join(root, n) for n in os.listdir(root) if n.endswith(".png")), key=os.path.getmtime)
        for p in old[:-keep]:
            os.remove(p)
    except OSError:
        pass
    return path
