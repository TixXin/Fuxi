"""收到的图片：找到 .dat → 解密 → 转成 JPEG，交给内核 /api/vision 看图。

微信 4 的图片在 <账号目录>/msg/attach/<md5(会话)>/<年-月>/Img/<名>[_t|_h].dat：
  <名>.dat 原图（多为 wxgf，也有 PNG）、_h.dat 高清（PNG）、_t.dat 缩略图（JPEG）。
<名> 在消息行的 packed_info_data 里（32 位十六进制）。原图要等微信下载完，缩略图几乎立刻就有。

V2 格式（头 07 08 'V2' 08 07）：
  [6 字节头][aes_n u32 LE][xor_n u32 LE][1 字节]
  然后 aes_n 字节明文按 AES-128-ECB + PKCS7 加密（密文长度 aes_n 向上取整到 16 的倍数，整除时多 16），
  中间一段是明文，最后 xor_n 字节逐字节异或一个单字节。
  AES 密钥 = md5(str(uin) + wxid) 的十六进制前 16 个字符，异或字节 = uin & 0xFF。
  uin 不在库里，用缩略图 JPEG 的结尾（FF D9）反推异或字节，再在 2^24 个候选里暴力找：
  能把两个不同文件的首块都解成完整图片头的才算（3 字节魔数会撞假阳性）。结果缓存进 state。
V1（头 'V1'）用固定密钥 cfcd208495d565ef；更老的无头格式整文件异或一个字节。

视频在 <账号目录>/msg/video/<年-月>/<名>.mp4，封面 <名>_thumb.jpg（明文 JPEG）。<名> 同样在
packed_info_data 里。Linux 微信只自动下封面，mp4 要有人在微信里点开视频才会下载。

wxgf 是微信自己的 HEVC 封装：「wxgf」+ 头（第 5 字节是头长）之后是一段或几段
[4 字节大端长度][裸 HEVC 码流（00 00 00 01 + VPS 开头）]，OpenCV 自带的 FFmpeg 能解出第一帧。
头长 19 的只有一段彩色图；头长 18 的是两段：先一小段透明度蒙版（灰度，不透明处 255），再是彩色图。
以前从第一个起始码解到结尾，解出来的是蒙版——纯白（12-07 漫天星河 14:39、Yunjl 15:55 的 FB-75 截图都是这样，
服务器上近 20 天 108 张 wxgf 里 38 张是两段的）。现在按段切开，取最大的一段当彩色图，另一段当蒙版叠白底。

原图不一定马上有：Linux 微信只给当前打开着的会话自动下原图，别的会话只有缩略图（12-07 Lucifer 15:14 的图，
原图 55 秒后浮汐回群里说话、打开了那个群才下下来）。所以等原图时先调一次 fetch（app 里接到「在微信里打开这个会话」）。
解出来是纯色、缩略图却有内容的，当原图解坏了，退回缩略图（宁可看不清，也不说「你的图是白的」）。
"""

from __future__ import annotations

import glob
import hashlib
import json
import logging
import multiprocessing as mp
import os
import re
import struct
import tempfile
import threading
import time
from typing import Callable

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

log = logging.getLogger(__name__)

V1_HEAD = b"\x07\x08V1\x08\x07"
V2_HEAD = b"\x07\x08V2\x08\x07"
V1_KEY = b"cfcd208495d565ef"
_NAME = re.compile(rb"[0-9a-f]{32}")
MAX_SIDE = 1600
MAX_VIDEO = 200 << 20   # 再大的视频不拷，只留封面


def image_name(packed_info: bytes | None) -> str:
    """消息行 packed_info_data 里的文件名（32 位十六进制）；没有返回空串。"""
    if not packed_info:
        return ""
    m = _NAME.search(bytes(packed_info))
    return m.group(0).decode() if m else ""


def is_full_header(d: bytes) -> bool:
    """解密出的首块像不像一张完整图片的开头（比 3 字节魔数严，避免暴力搜索撞假阳性）。"""
    return (d[:4] in (b"\xff\xd8\xff\xe0", b"\xff\xd8\xff\xe1", b"\xff\xd8\xff\xdb", b"\xff\xd8\xff\xe2")
            or d[:8] == b"\x89PNG\r\n\x1a\n" or d[:6] in (b"GIF89a", b"GIF87a") or d[:4] == b"wxgf")


def aes_key(uin: int, wxid: str) -> bytes:
    return hashlib.md5(str(uin).encode() + wxid.encode()).hexdigest()[:16].encode()


def _aes_ecb(key: bytes, data: bytes) -> bytes:
    return Cipher(algorithms.AES(key), modes.ECB()).decryptor().update(data)


def decrypt(data: bytes, key: bytes | None, xor: int | None) -> bytes:
    """解出 .dat 里的原始图片字节；格式不认识或缺密钥时抛 ValueError。"""
    if data[:6] in (V1_HEAD, V2_HEAD):
        k = V1_KEY if data[:6] == V1_HEAD else key
        if k is None or xor is None:
            raise ValueError("还没有图片密钥")
        aes_n, xor_n = struct.unpack_from("<II", data, 6)
        body = data[15:]
        an = (aes_n // 16 + 1) * 16
        if an > len(body) or xor_n > len(body) - an:
            raise ValueError("长度字段不对")
        head = _aes_ecb(k, body[:an])
        pad = head[-1]
        if not 1 <= pad <= 16:
            raise ValueError("解密失败（密钥不对？）")
        tail = bytes(c ^ xor for c in body[len(body) - xor_n:]) if xor_n else b""
        return head[:-pad] + body[an:len(body) - xor_n] + tail
    # 老格式：整文件异或一个字节，从魔数反推
    for magic in (b"\xff\xd8\xff", b"\x89PN", b"GIF"):
        x = data[0] ^ magic[0]
        if all(data[i] ^ x == magic[i] for i in range(3)):
            return bytes(c ^ x for c in data)
    raise ValueError("不认识的图片格式")


_START = b"\x00\x00\x00\x01"
FLAT_STD = 2.0     # 灰度标准差低于这个算纯色图（纯白蒙版是 0）
THUMB_STD = 8.0    # 缩略图标准差高于这个算有内容


def wxgf_parts(raw: bytes) -> list[bytes]:
    """wxgf 头后面的各段 HEVC 码流（按「4 字节大端长度 + 以 VPS 开头的码流」一段接一段）；认不出返回空表。"""
    if raw[:4] != b"wxgf" or len(raw) < 5:
        return []
    out: list[bytes] = []
    i = raw[4]
    while i < len(raw):
        j = raw.find(_START, max(i, 4))
        if j < 0 or j + 4 >= len(raw):
            break
        n = struct.unpack(">I", raw[j - 4:j])[0]
        if 0 < n <= len(raw) - j and (raw[j + 4] >> 1) & 0x3F == 32:   # NAL 类型 32 = VPS
            out.append(raw[j:j + n])
            i = j + n
        else:
            i = j + 1
    return out


def _hevc_frame(stream: bytes):
    """裸 HEVC 码流的第一帧（BGR）；解不出返回 None。"""
    import cv2

    fd, path = tempfile.mkstemp(suffix=".hevc")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(stream)
        cap = cv2.VideoCapture(path)
        ok, img = cap.read()
        cap.release()
    finally:
        os.unlink(path)
    return img if ok else None


def _over_white(img, alpha):
    """按透明度（0~1 浮点，形状 h×w×1）叠到白底上；全不透明原样返回。"""
    import numpy as np

    if float(alpha.min()) >= 0.98:
        return img
    return (img.astype(np.float32) * alpha + 255.0 * (1.0 - alpha)).clip(0, 255).astype(np.uint8)


def _wxgf_image(raw: bytes):
    parts = wxgf_parts(raw)
    if not parts:   # 认不出分段：照老办法从第一个起始码解到结尾
        i = raw.find(_START)
        if i < 0:
            raise ValueError("wxgf 里没有 HEVC 码流")
        parts = [raw[i:]]
    main = max(parts, key=len)   # 彩色图最大；蒙版对不透明图只有一两百字节
    img = _hevc_frame(main)
    if img is None:
        raise ValueError("wxgf 解码失败")
    if len(parts) == 2:
        mask = _hevc_frame(parts[0] if parts[1] is main else parts[1])
        if mask is not None and mask.shape[:2] == img.shape[:2]:
            img = _over_white(img, mask[:, :, :1].astype("float32") / 255.0)
    return img


def _decode(raw: bytes):
    import cv2
    import numpy as np

    if raw[:4] == b"wxgf":
        return _wxgf_image(raw)
    buf = np.frombuffer(raw, np.uint8)
    img = cv2.imdecode(buf, cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError("图片解码失败")
    if raw[:8] == b"\x89PNG\r\n\x1a\n":   # 带透明度的 PNG：透明处的颜色是随便填的，叠白底再看
        full = cv2.imdecode(buf, cv2.IMREAD_UNCHANGED)
        if full is not None and full.ndim == 3 and full.shape[2] == 4 and full.shape[:2] == img.shape[:2]:
            top = 65535.0 if full.dtype == np.uint16 else 255.0
            img = _over_white(img, full[:, :, 3:4].astype(np.float32) / top)
    return img


def flatness(jpeg: bytes) -> float:
    """JPEG 灰度的标准差（纯色图接近 0）；解不开返回 -1。"""
    import cv2
    import numpy as np

    img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_GRAYSCALE)
    return -1.0 if img is None else float(img.std())


def is_flat(jpeg: bytes) -> bool:
    """是不是一张纯色图（纯白、纯黑）。"""
    return 0 <= flatness(jpeg) < FLAT_STD


def to_jpeg(raw: bytes) -> bytes:
    """任意格式（wxgf/PNG/JPEG/GIF）→ 长边不超过 MAX_SIDE 的 JPEG；透明处叠白底。"""
    import cv2  # 延迟导入：只有看图时才需要

    img = _decode(raw)
    h, w = img.shape[:2]
    if max(h, w) > MAX_SIDE:
        s = MAX_SIDE / max(h, w)
        img = cv2.resize(img, (max(1, int(w * s)), max(1, int(h * s))), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    if not ok:
        raise ValueError("JPEG 编码失败")
    return buf.tobytes()


# ---- 暴力找 uin（子进程里跑） ----
def _search(args: tuple[int, int, int, str, list[bytes]]) -> int | None:
    start, stop, xor, wxid, blocks = args
    w = wxid.encode()
    for mid in range(start, stop):
        uin = (mid << 8) | xor
        k = hashlib.md5(str(uin).encode() + w).hexdigest()[:16].encode()
        if is_full_header(_aes_ecb(k, blocks[0])) and all(is_full_header(_aes_ecb(k, b)) for b in blocks[1:]):
            return uin
    return None


def find_uin(wxid: str, xor: int, blocks: list[bytes], procs: int | None = None) -> int | None:
    procs = procs or max(1, min(os.cpu_count() or 1, 16))
    step = 1 << 14
    jobs = [(s, s + step, xor, wxid, blocks) for s in range(0, 1 << 24, step)]
    with mp.get_context("spawn").Pool(procs) as pool:
        for r in pool.imap_unordered(_search, jobs):
            if r is not None:
                pool.terminate()
                return r
    return None


class Images:
    def __init__(self, account_dir: str, wxid: str, state_path: str):
        self.attach = os.path.join(account_dir, "msg", "attach")
        self.video = os.path.join(account_dir, "msg", "video")
        self.wxid = wxid
        self.path = state_path
        self.uin: int | None = None
        self._deriving = threading.Lock()
        self._failed_at = 0.0
        # 只有缩略图、要等原图时调一次 fetch(chat)：app 里接到「在微信里打开这个会话」，让微信去下原图
        self.fetch: Callable[[str], None] | None = None
        try:
            with open(state_path) as f:
                self.uin = int(json.load(f)["uin"])
        except (OSError, ValueError, KeyError, TypeError):
            pass

    @property
    def key(self) -> bytes | None:
        return aes_key(self.uin, self.wxid) if self.uin is not None else None

    @property
    def xor(self) -> int | None:
        return self.uin & 0xFF if self.uin is not None else None

    def _samples(self) -> tuple[int | None, list[bytes]]:
        """从现有的 V2 缩略图推异或字节，并取几个文件的首个密文块做验证。"""
        xor = None
        blocks: list[bytes] = []
        files = sorted(glob.glob(os.path.join(self.attach, "*", "*", "Img", "*.dat")),
                       key=os.path.getmtime, reverse=True)[:200]
        for f in files:
            try:
                with open(f, "rb") as fh:
                    d = fh.read()
            except OSError:
                continue
            if d[:6] != V2_HEAD or len(d) < 31:
                continue
            xor_n = struct.unpack_from("<I", d, 10)[0]
            if xor is None and xor_n >= 2 and f.endswith("_t.dat"):
                x = d[-1] ^ 0xD9
                if d[-2] ^ x == 0xFF:
                    xor = x
            if len(blocks) < 3:
                blocks.append(d[15:31])
        return xor, blocks

    def ensure_key(self) -> bool:
        """有密钥返回 True；没有就（最多每 10 分钟一次）现场推一遍。"""
        if self.uin is not None:
            return True
        if time.time() - self._failed_at < 600 or not self._deriving.acquire(blocking=False):
            return False
        try:
            t0 = time.monotonic()
            xor, blocks = self._samples()
            if xor is None or len(blocks) < 2:
                log.info("图片密钥：样本不够（需要至少两张收到的图片），稍后再试")
                self._failed_at = time.time()
                return False
            uin = find_uin(self.wxid, xor, blocks)
            if uin is None:
                log.warning("图片密钥：没找到（%.0f 秒）", time.monotonic() - t0)
                self._failed_at = time.time()
                return False
            self.uin = uin
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"uin": uin}, f)
            os.replace(tmp, self.path)
            log.info("图片密钥已推出并保存（%.1f 秒）", time.monotonic() - t0)
            return True
        finally:
            self._deriving.release()

    def locate(self, chat: str, name: str) -> dict[str, str]:
        """{'full'|'h'|'t': 路径}，只列已存在的。"""
        d = os.path.join(self.attach, hashlib.md5(chat.encode()).hexdigest())
        out = {}
        for tag, suffix in (("full", ""), ("h", "_h"), ("t", "_t")):
            hits = glob.glob(os.path.join(d, "*", "Img", f"{name}{suffix}.dat"))
            if hits:
                out[tag] = max(hits, key=os.path.getmtime)
        return out

    def load(self, chat: str, name: str, wait: float = 5.0) -> tuple[bytes, str]:
        """等原图/高清下好（最多 wait 秒，否则用缩略图），返回 (JPEG, 来源 full|h|t)。
        wait > 0 且原图还没有时，先叫 fetch 让微信去下（wait=0 的补扫、换原图不叫，免得反复点界面）。"""
        if not self.ensure_key():
            raise ValueError("还没有图片密钥")
        deadline = time.monotonic() + wait
        asked = False
        while True:
            found = self.locate(chat, name)
            if "full" in found or "h" in found or time.monotonic() >= deadline:
                break
            if not asked and self.fetch is not None:
                asked = True
                try:
                    self.fetch(chat)
                except Exception as e:
                    log.info("叫微信下原图失败 %s：%s", name[:8], e)
            time.sleep(0.5)
        flat = b""
        for tag in ("full", "h", "t"):
            if tag not in found:
                continue
            try:
                with open(found[tag], "rb") as f:
                    raw = decrypt(f.read(), self.key, self.xor)
                jpg = to_jpeg(raw)
            except (OSError, ValueError) as e:
                log.info("图片 %s（%s）解不开：%s", name[:8], tag, e)
                continue
            if tag != "t" and "t" in found and is_flat(jpg) and self._thumb_has_content(found["t"]):
                # 原图解出纯色、缩略图却有内容：多半是又遇到没见过的封装，别拿纯白图去看（12-07 白图）
                log.warning("图片 %s（%s）解出来是纯色、缩略图有内容，改用缩略图", name[:8], tag)
                flat = flat or jpg
                continue
            return jpg, tag
        if flat:
            return flat, "full"
        raise ValueError("没找到可用的图片文件")

    def _thumb_has_content(self, path: str) -> bool:
        try:
            with open(path, "rb") as f:
                return flatness(to_jpeg(decrypt(f.read(), self.key, self.xor))) >= THUMB_STD
        except (OSError, ValueError):
            return False

    # ---- 视频 ----
    def _video_hit(self, name: str, suffix: str) -> str | None:
        hits = glob.glob(os.path.join(self.video, "*", f"{name}{suffix}"))
        return max(hits, key=os.path.getmtime) if hits else None

    def video_file(self, name: str) -> str | None:
        """已下载好的视频 mp4 路径；没下载、不像 mp4 或太大返回 None。"""
        p = self._video_hit(name, ".mp4") if name else None
        if not p:
            return None
        try:
            size = os.path.getsize(p)
            with open(p, "rb") as f:
                head = f.read(12)
        except OSError:
            return None
        if head[4:8] != b"ftyp" or not 0 < size <= MAX_VIDEO:
            log.info("视频 %s 不是完整的 mp4（或太大），先不拷", name[:8])
            return None
        return p

    def video_cover(self, name: str) -> bytes:
        """视频封面 JPEG（微信收到视频消息就会下封面）；没有抛 ValueError。"""
        p = self._video_hit(name, "_thumb.jpg") if name else None
        if not p:
            raise ValueError("没找到视频封面")
        with open(p, "rb") as f:
            raw = f.read()
        if raw[:3] == b"\xff\xd8\xff":
            return raw
        return to_jpeg(decrypt(raw, self.key, self.xor))   # 万一哪天封面也加密了
