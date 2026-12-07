"""读懂反馈文件和录屏、浮屿诊断信息：找微信下好的文件、摘报错行、zip、录屏拼图、补写原话。合成数据。"""

import os
import tempfile
import time
import unittest
import zipfile
from unittest import mock

from fuxi_bridge import feedback as fb
from fuxi_bridge import mediaread as mr
from fuxi_bridge import profiles as pf
from fuxi_bridge.messages import Message

CHAT = "g@chatroom"


class FileTest(unittest.TestCase):
    def setUp(self):
        self.acc = tempfile.mkdtemp()
        self.ts = time.time() - 120
        self.dir = os.path.join(self.acc, "msg", "file", time.strftime("%Y-%m", time.localtime(self.ts)))
        os.makedirs(self.dir)

    def put(self, name, data: bytes, mtime=None):
        p = os.path.join(self.dir, name)
        with open(p, "wb") as f:
            f.write(data)
        os.utime(p, (mtime or self.ts, mtime or self.ts))
        return p

    def test_title_and_find_closest_copy(self):
        self.assertEqual(mr.file_title("[文件] fly-island.log（12 KB）"), "fly-island.log")
        self.assertEqual(mr.file_title("[图片]"), "")
        self.put("fly-island.log", b"old", self.ts - 86400)
        newer = self.put("fly-island(1).log", b"new", self.ts + 5)
        self.assertEqual(mr.find_file(self.acc, "fly-island.log", self.ts), newer)
        self.assertIsNone(mr.find_file(self.acc, "../etc/passwd", self.ts))
        self.assertIsNone(mr.find_file(self.acc, "nope.log", self.ts))

    def test_read_excerpt_and_zip(self):
        body = "\n".join([f"INFO tick {i}" for i in range(200)] + ["ERROR island: window rect failed"]
                         + [f"INFO tail {i}" for i in range(60)])
        p = self.put("a.log", body.encode())
        ex = mr.excerpt(mr.read_text(p))
        self.assertIn("ERROR island: window rect failed", ex)
        self.assertIn("INFO tail 59", ex)
        self.assertNotIn("INFO tick 5\n", ex)
        z = os.path.join(self.dir, "logs.zip")
        with zipfile.ZipFile(z, "w") as zf:
            zf.writestr("fuyu.log", "panic at plugin_kernel\n")
            zf.writestr("shot.png", b"\x89PNG")
        self.assertIn("panic at plugin_kernel", mr.read_text(z))
        self.assertNotIn("PNG", mr.read_text(z))
        self.assertEqual(mr.read_text(self.put("x.exe", b"MZ")), "")
        self.assertEqual(mr.read_text(self.put("gbk.txt", "错误：找不到窗口".encode("gb18030"))), "错误：找不到窗口")

    def test_montage_from_video(self):
        import cv2
        import numpy as np
        p = os.path.join(self.dir, "rec.mp4")
        w = cv2.VideoWriter(p, cv2.VideoWriter_fourcc(*"mp4v"), 10, (320, 180))
        for i in range(30):
            w.write(np.full((180, 320, 3), i * 8, np.uint8))
        w.release()
        jpg = mr.montage(p, width=160)
        img = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(img.shape[1], 320)
        with self.assertRaises(ValueError):
            mr.montage(self.put("bad.mp4", b"nope"))


class DiagTest(unittest.TestCase):
    ZH = ("应用版本: Fuyu 0.3.16-beta.5\n操作系统: Windows build 26100.2314\n架构: x86_64\n"
          "更新通道: 测试版（beta）\n自动检查: 开启")
    EN = "App version: Fuyu 0.3.15\nOperating system: macOS 15.1\nArchitecture: aarch64\nUpdate channel: Stable"

    def test_parse(self):
        d = pf.parse_diag(fb.own_words(self.ZH))
        self.assertEqual((d["platform"], d["os"], d["version"], d["channel"]),
                         ("Windows", "Windows 11", "0.3.16-beta.5", "beta"))
        self.assertEqual(pf.parse_diag("App version: Fuyu 0.3.1\nOperating system: Windows build 19045")["os"],
                         "Windows 10")
        self.assertEqual(pf.parse_diag("Operating system: Windows build 19045"), {})
        d = pf.parse_diag(self.EN)
        self.assertEqual((d["os"], d["channel"]), ("macOS 15", "stable"))
        self.assertEqual(pf.parse_diag("应用版本是多少啊"), {})

    def test_diag_beats_chat(self):
        p = pf.Profiles(os.path.join(tempfile.mkdtemp(), "p.json"))
        p.learn("wxid_a", "a", fb.own_words(self.ZH))
        self.assertEqual(p.get("wxid_a")["src"]["os"], "diag")
        self.assertEqual(p.learn("wxid_a", "a", "我是 win10"), [])
        self.assertEqual(p.env("wxid_a"), "Windows 11 · 浮屿 0.3.16-beta.5 · 测试版")


class AnnotateTest(unittest.TestCase):
    def test_late_annotation_refreshes_item_quote(self):
        f = fb.Feedback(tempfile.mkdtemp())
        ts = time.time() - 300
        f.add(f"{CHAT}:m0:1", ts, CHAT, "wxid_a", "小俊", "[文件] fly-island.log（12 KB）")
        f.items.append({"id": 1, "category": "bug", "title": "岛贴不到顶", "detail": "", "platform": "未知",
                        "status": "new", "first_seen": ts, "last_seen": ts, "count": 1,
                        "reporters": [{"wxid": "wxid_a", "name": "小俊"}],
                        "quotes": [f"{fb._hm(ts)} 小俊：[文件] fly-island.log（12 KB）"],
                        "refs": [{"mid": f"{CHAT}:m0:1", "ts": ts, "chat": CHAT, "sender": "wxid_a"}],
                        "issue": None, "chats": [CHAT]})
        f.annotate(f"{CHAT}:m0:1", "[文件] fly-island.log（12 KB）（文件内容：窗口边界读取失败）")
        self.assertEqual(len(f.items[0]["quotes"]), 1)
        self.assertIn("窗口边界读取失败", f.items[0]["quotes"][0])
        self.assertEqual(fb.own_words("[文件] a.log（文件内容：报错）"), "a.log")


class BridgeHookTest(unittest.TestCase):
    def test_read_feedback_file_annotates(self):
        from fuxi_bridge.app import Bridge
        b = object.__new__(Bridge)
        acc = tempfile.mkdtemp()
        ts = time.time() - 60
        d = os.path.join(acc, "msg", "file", time.strftime("%Y-%m", time.localtime(ts)))
        os.makedirs(d)
        with open(os.path.join(d, "fly-island.log"), "w") as fh:
            fh.write("ERROR snap failed\n")
        b.images = mock.Mock(attach=os.path.join(acc, "msg", "attach"))
        b.kernel = mock.Mock(complete=mock.Mock(return_value="贴顶时读窗口边界失败（snap failed）"))
        b.feedback = fb.Feedback(tempfile.mkdtemp())
        m = Message(chat=CHAT, local_id=1, sort_seq=1, type="file", sender="wxid_a", is_self=False,
                    create_time=int(ts), text="[文件] fly-island.log（1 KB）", source="", shard="m0")
        b.feedback.add(m.msg_id, ts, CHAT, "wxid_a", "小俊", m.text)
        self.assertIn("snap failed", b._read_feedback_file(m, waits=(0,)))
        rec = b.feedback.records([m.msg_id])[0]
        self.assertIn("（文件内容：贴顶时读窗口边界失败", rec["text"])


if __name__ == "__main__":
    unittest.main()
