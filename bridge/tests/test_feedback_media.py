"""群反馈附件：视频收集、按发送人和时间补挂附件、缩略图后台换原图、附件下载接口。合成数据，不联网。"""

import hashlib
import http.client
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock

import cv2
import numpy as np

from fuxi_bridge import api, feedback as fb, images
from fuxi_bridge.messages import Message

from .test_feedback import DAY, FakeFuyu, FakeModel
from .test_images import UIN, WXID, jpeg, make_v2

T0 = DAY + 17 * 3600 + 27 * 60   # 17:27


def make(model=None):
    return fb.Feedback(tempfile.mkdtemp(), complete=model, fuyu=FakeFuyu())


def add(f, n, text, sender="wxid_l", name="Lucifer", ts=None, media="", chat="g@chatroom"):
    f.add(f"g:{n}", ts if ts is not None else T0 + n * 60, chat, sender, name, text, "", media=media)


def answer(*items):
    return json.dumps({"items": list(items)})


def bug(msgs, title="灵动岛闪烁", ref=None):
    return {"ref": ref, "category": "bug", "title": title, "messages": msgs, "answered": False}


class KindTest(unittest.TestCase):
    def test_kind_and_summary(self):
        self.assertEqual(fb.media_kind("a.jpg"), "image")
        self.assertEqual(fb.media_kind("a.mp4"), "video")
        self.assertEqual(fb.media_kind("a_vcover.jpg"), "cover")
        self.assertEqual(fb.media_summary(["a.jpg", "b.jpg", "c.mp4", "d_vcover.jpg"]), "图×2 视频×2")
        self.assertEqual(fb.media_summary([]), "")

    def test_image_paths_skip_videos(self):
        f = make()
        names = [f.save_media("a", jpeg()), f.save_media("b", jpeg(), suffix=fb.COVER_SUFFIX)]
        src = os.path.join(f.root, "v.mp4")
        with open(src, "wb") as fh:
            fh.write(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 100)
        names.append(f.save_media_file("c", src))
        it = {"images": names}
        self.assertEqual([k for _, _, k in f.media_files(it)], ["image", "cover", "video"])
        self.assertEqual([n for n, _ in f.image_paths(it)], ["a.jpg"], "开 issue 只传截图")


class AttachNearbyTest(unittest.TestCase):
    def test_model_misses_image_same_sender_within_5_minutes(self):
        model = FakeModel(answer(bug([2])), json.dumps({"matches": []}))
        f = make(model)
        add(f, 1, "[图片]", media="p1.jpg")                              # 17:28，模型没列
        add(f, 2, "灵动岛一直闪")                                        # 17:29
        add(f, 3, "[视频12秒]", media="v1_vcover.jpg")                   # 17:30
        add(f, 4, "[图片]", media="far.jpg", ts=T0 + 2 * 60 + 301)        # 超过 5 分钟
        add(f, 5, "[图片]", sender="wxid_x", name="路人", media="x.jpg")  # 别人发的
        add(f, 6, "[图片]", media="other.jpg", chat="h@chatroom")        # 别的群
        msg = f.classify(now=T0 + 3600)
        self.assertIn("补挂附件 2 个", msg)
        self.assertEqual(f.items[0]["images"], ["p1.jpg", "v1_vcover.jpg"])
        self.assertEqual(f.items[0]["refs"][0]["mid"], "g:2")

    def test_cross_batch_and_late_capture(self):
        model = FakeModel(answer(bug([1])), answer(), json.dumps({"matches": []}))
        f = make(model)
        add(f, 1, "截图在下面，设置页打不开")
        add(f, 2, "[图片]")                                   # 还没解密落盘
        with mock.patch.object(fb, "BATCH", 1):
            f.classify(now=T0 + 3600)
        self.assertEqual(f.items[0].get("images") or [], [])
        f.annotate_media("g:2", "late.jpg")                   # 后台才存好
        self.assertEqual(f.classify(now=T0 + 3700), "没有新消息")
        self.assertEqual(f.items[0]["images"], ["late.jpg"], "没有新消息时也补挂")

    def test_nearest_item_wins_and_model_choice_kept(self):
        model = FakeModel(answer(bug([1], "问题甲"), bug([4], "问题乙"), {**bug([3], "问题丙")}),
                          json.dumps({"matches": []}))
        f = make(model)
        add(f, 1, "第一个问题")                       # 17:28
        add(f, 2, "[图片]", media="a.jpg", ts=T0 + 70)   # 离 1 近
        add(f, 3, "[图片]", media="c.jpg")           # 17:30：模型自己归给丙
        add(f, 4, "第二个问题")                       # 17:31
        f.classify(now=T0 + 3600)
        got = {i["title"]: i.get("images") for i in f.items}
        self.assertEqual(got, {"问题甲": ["a.jpg"], "问题乙": None, "问题丙": ["c.jpg"]})

    def test_back_reference_to_earlier_video(self):
        """「我上面发的视频」：20 多分钟前同一人发的视频挂到这条，不被时间上更近的别的反馈抢走。"""
        model = FakeModel(answer(bug([4], "想内置 Everything"), bug([5], "图标溢出")), json.dumps({"matches": []}))
        f = make(model)
        add(f, 1, "[视频 14秒]", ts=T0, media="v1_vcover.jpg")
        add(f, 2, "[视频 18秒]", ts=T0 + 760, media="v2_vcover.jpg")
        add(f, 3, "[图片]", ts=T0 + 770, media="p.jpg")
        add(f, 4, "文件搜索能不能直接内置 everything", ts=T0 + 1000)
        add(f, 5, "我上面发的视频的问题 图标会溢出", ts=T0 + 2000)
        f.classify(now=T0 + 3600)
        got = {i["title"]: i.get("images") for i in f.items}
        self.assertEqual(got, {"想内置 Everything": ["p.jpg"], "图标溢出": ["v1_vcover.jpg", "v2_vcover.jpg"]})

    def test_cap_six(self):
        model = FakeModel(answer(bug([1])), json.dumps({"matches": []}))
        f = make(model)
        add(f, 1, "一堆截图", ts=T0)
        for k in range(8):
            add(f, 10 + k, "[图片]", ts=T0 + 5 + k, media=f"p{k}.jpg")
        f.classify(now=T0 + 3600)
        self.assertEqual(len(f.items[0]["images"]), fb.MAX_MEDIA)

    def test_legacy_item_without_refs_uses_quotes(self):
        f = make()
        add(f, 1, "灵动岛一直闪")
        add(f, 2, "[视频8秒]", media="v_vcover.jpg")
        f.items.append({"id": 30, "category": "bug", "title": "闪", "status": "new", "first_seen": T0 + 60,
                        "last_seen": T0 + 60, "count": 1, "reporters": [], "issue": None, "chats": ["g@chatroom"],
                        "quotes": [f"{fb._hm(T0 + 60)} Lucifer：灵动岛一直闪"]})
        self.assertEqual(f.attach_nearby(now=T0 + 3600), 1)
        self.assertEqual(f.items[0]["images"], ["v_vcover.jpg"])

    def test_trim_keeps_media_updates(self):
        f = make()
        add(f, 1, "[图片]", ts=T0)
        f.annotate_media("g:1", "p.jpg")
        add(f, 2, "老消息", ts=T0 - 30 * 86400)
        with open(f._path("inbox.jsonl"), "a") as fh:     # 撑过 4MB 才会清理
            fh.write((json.dumps({"mid": "old", "ts": 1, "text": "x" * 1000}) + "\n") * 4500)
        f._trim_inbox(T0 - 86400)
        recs = f._inbox(0)
        self.assertEqual([(r["mid"], r.get("media")) for r in recs], [("g:1", "p.jpg")])


class Bridgeish:
    """只带收集和换原图用到的部分。"""

    def __init__(self, acct):
        from fuxi_bridge.app import Bridge
        self.b = object.__new__(Bridge)
        self.b.feedback = make()
        self.b.images = images.Images(acct, WXID, os.path.join(acct, "k.json"))
        self.b.images.uin = UIN


class CaptureTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.acct = self.tmp.name
        self.chat = "g@chatroom"
        self.img_dir = os.path.join(self.acct, "msg", "attach", hashlib.md5(self.chat.encode()).hexdigest(),
                                    "2026-11", "Img")
        self.vid_dir = os.path.join(self.acct, "msg", "video", "2026-11")
        os.makedirs(self.img_dir)
        os.makedirs(self.vid_dir)
        self.b = Bridgeish(self.acct).b
        self.f = self.b.feedback

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, d, name, data):
        with open(os.path.join(d, name), "wb") as fh:
            fh.write(data)

    def msg(self, n, typ, media, text):
        return Message(chat=self.chat, local_id=n, sort_seq=n, type=typ, sender="wxid_l", is_self=False,
                       create_time=int(T0 + n), text=text, source="", shard="s", media=media)

    def test_video_cover_then_mp4(self):
        name = "f" * 32
        self.put(self.vid_dir, f"{name}_thumb.jpg", jpeg(20, 30))
        m = self.msg(1, "video", name, "[视频12秒]")
        self.f.add(m.msg_id, T0 + 1, self.chat, "wxid_l", "Lucifer", "[视频12秒]")
        fname = self.b._capture_feedback_media(m, wait=0, tries=1)
        self.assertEqual(fname, f"{name}_vcover.jpg")
        self.assertIn(fname, self.f.meta["media_pending"])
        self.f.items.append({"id": 1, "images": [fname], "status": "new", "last_seen": T0})
        self.b._upgrade_feedback_media(T0 + 10 ** 9)            # 到点了但 mp4 还没下
        self.assertEqual(self.f.meta["media_pending"][fname]["tries"], 1)
        mp4 = b"\x00\x00\x00\x18ftypmp42" + os.urandom(2000)
        self.put(self.vid_dir, f"{name}.mp4", mp4)
        self.b._upgrade_feedback_media(T0 + 10 ** 9)
        self.assertEqual(self.f.items[0]["images"], [f"{name}.mp4"])
        self.assertEqual(self.f._inbox(0)[0]["media"], f"{name}.mp4")
        self.assertNotIn(fname, self.f.meta["media_pending"])
        with open(self.f.media_path(f"{name}.mp4"), "rb") as fh:
            self.assertEqual(fh.read(), mp4)

    def test_video_already_downloaded(self):
        name = "e" * 32
        self.put(self.vid_dir, f"{name}.mp4", b"\x00\x00\x00\x18ftypisom" + b"\x01" * 50)
        self.put(self.vid_dir, f"{name}_thumb.jpg", jpeg())
        fname = self.b._capture_feedback_media(self.msg(2, "video", name, "[视频3秒]"), wait=0, tries=1)
        self.assertEqual(fname, f"{name}.mp4")
        self.assertFalse(self.f.meta.get("media_pending"))

    def test_not_mp4_falls_back_to_cover(self):
        name = "d" * 32
        self.put(self.vid_dir, f"{name}.mp4", b"half-downloaded")
        self.put(self.vid_dir, f"{name}_thumb.jpg", jpeg())
        self.assertIsNone(self.b.images.video_file(name))
        self.assertEqual(self.b._capture_feedback_media(self.msg(3, "video", name, "[视频]"), wait=0, tries=1),
                         f"{name}_vcover.jpg")

    def test_thumbnail_upgraded_to_full(self):
        name = "c" * 32
        self.put(self.img_dir, f"{name}_t.dat", make_v2(jpeg(12, 8)))
        m = self.msg(4, "image", name, "[图片]")
        fname = self.b._capture_feedback_media(m, wait=0, tries=1)
        self.assertEqual(fname, f"{name}.jpg")
        p = self.f.meta["media_pending"][fname]
        self.assertEqual((p["kind"], p["next_at"] - p["since"]), ("image", fb.UPGRADE_AFTER[0]))
        self.b._upgrade_feedback_media(p["since"] + 30)          # 还没到点：不动
        self.assertEqual(self.f.meta["media_pending"][fname]["tries"], 0)
        big = cv2.imencode(".png", np.zeros((900, 1200, 3), np.uint8))[1].tobytes()
        self.put(self.img_dir, f"{name}.dat", make_v2(big))
        self.b._upgrade_feedback_media(p["since"] + 61)
        self.assertNotIn(fname, self.f.meta["media_pending"])
        with open(self.f.media_path(fname), "rb") as fh:
            img = cv2.imdecode(np.frombuffer(fh.read(), np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(img.shape[:2], (900, 1200), "同名文件换成了原图")

    def test_give_up_after_schedule(self):
        name = "b" * 32
        self.put(self.img_dir, f"{name}_t.dat", make_v2(jpeg(12, 8)))
        fname = self.b._capture_feedback_media(self.msg(5, "image", name, "[图片]"), wait=0, tries=1)
        since = self.f.meta["media_pending"][fname]["since"]
        for delay in fb.UPGRADE_AFTER:
            self.b._upgrade_feedback_media(since + delay + 1)
        self.assertNotIn(fname, self.f.meta["media_pending"])
        self.assertTrue(self.f.media_path(fname), "留着缩略图")

    def test_backfill_saves_old_video_and_attaches(self):
        name = "a" * 32
        self.put(self.vid_dir, f"{name}_thumb.jpg", jpeg())
        b, f = self.b, self.f
        from fuxi_bridge import settings
        b.cfg = settings.Settings(os.path.join(self.acct, "s.json"), {})
        b.cfg.set("feedback_groups", self.chat)
        text = self.msg(6, "text", "", "上面发的视频就是这个问题")
        vid = self.msg(7, "video", name, "[视频20秒]")
        now = time.time()
        for m in (text, vid):
            f.add(m.msg_id, now - 600 + m.local_id, self.chat, "wxid_l", "Lucifer", m.text)
        f.items.append({"id": 32, "category": "bug", "title": "x", "status": "new", "last_seen": now - 590,
                        "refs": [{"mid": text.msg_id, "ts": now - 594, "chat": self.chat, "sender": "wxid_l"}]})
        b.reader = mock.Mock()
        b.reader.history.return_value = [text, vid]
        b._backfill_feedback_media()
        self.assertEqual(f.items[0]["images"], [f"{name}_vcover.jpg"])


    def test_backfill_upgrades_old_thumbnail(self):
        name = "9" * 32
        self.put(self.img_dir, f"{name}_t.dat", make_v2(jpeg(12, 8)))
        b, f = self.b, self.f
        from fuxi_bridge import settings
        b.cfg = settings.Settings(os.path.join(self.acct, "s.json"), {})
        b.cfg.set("feedback_groups", self.chat)
        m = self.msg(8, "image", name, "[图片]")
        f.add(m.msg_id, time.time() - 600, self.chat, "wxid_l", "Lucifer", "[图片]")
        fname = f.save_media(name, b"\xff\xd8\xff" + b"0" * 500)   # 旧版存的小缩略图
        f.annotate_media(m.msg_id, fname)
        b.reader = mock.Mock()
        b.reader.history.return_value = [m]
        b._backfill_feedback_media()
        self.assertIn(fname, f.meta["media_pending"], "还没原图：排进重试")
        rng = np.random.default_rng(1)
        big = cv2.imencode(".png", rng.integers(0, 255, (300, 400, 3), dtype=np.uint8))[1].tobytes()
        self.put(self.img_dir, f"{name}.dat", make_v2(big))
        b._backfill_feedback_media()
        with open(f.media_path(fname), "rb") as fh:
            self.assertEqual(cv2.imdecode(np.frombuffer(fh.read(), np.uint8), cv2.IMREAD_COLOR).shape[:2], (300, 400))


class MediaApiTest(unittest.TestCase):
    def test_content_type_and_listing(self):
        from fuxi_bridge import events, handlers, settings
        d = tempfile.mkdtemp()
        b = mock.Mock()
        b.work = d
        b.events = events.Events()
        b.cfg = settings.Settings(os.path.join(d, "s.json"), {})
        b.feedback = make()
        f = b.feedback
        src = os.path.join(d, "v.mp4")
        mp4 = b"\x00\x00\x00\x18ftypmp42" + os.urandom(3 << 20)
        with open(src, "wb") as fh:
            fh.write(mp4)
        names = [f.save_media("p", jpeg()), f.save_media_file("v", src), f.save_media("w", jpeg(), suffix=fb.COVER_SUFFIX)]
        f.items.append({"id": 7, "category": "bug", "title": "t", "status": "new", "first_seen": 1,
                        "last_seen": time.time(), "count": 1, "reporters": [], "quotes": [], "issue": None,
                        "chats": [], "images": names})
        row = handlers._feedback_row(f, f.items[0])
        self.assertEqual((row["image_count"], row["video_count"], row["media_summary"]), (1, 2, "图×1 视频×2"))
        self.assertEqual(row["images"], ["p.jpg"])
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        env = {"FUXI_API_TOKEN": "t", "FUXI_API_HOST": "127.0.0.1", "FUXI_API_PORT": str(port)}
        with mock.patch.dict(os.environ, env):
            threading.Thread(target=api.serve, args=(b,), daemon=True).start()
            for _ in range(100):
                try:
                    socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
                    break
                except OSError:
                    time.sleep(0.02)

        def get(path):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request("GET", path, headers={"Authorization": "Bearer t"})
            r = c.getresponse()
            return r.status, r.getheader("Content-Type"), r.read()

        self.assertEqual(get("/feedback/7/media/v.mp4"), (200, "video/mp4", mp4))
        self.assertEqual(get("/feedback/7/media/p.jpg")[:2], (200, "image/jpeg"))
        self.assertEqual(get("/feedback/7/media/nope.jpg")[0], 404)


if __name__ == "__main__":
    unittest.main()
