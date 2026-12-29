import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sphdl import collect
from sphdl.download import save_media
from sphdl.errors import Unavailable
from sphdl.isaac64 import decrypt_file_inplace, generate_keystream, xor_bytes
from sphdl.mp_account import fetch_mp_articles, identify_mp_from_url
from sphdl.proxy import _extract_from_json_payload
from sphdl.tasks import TaskManager, scan_library

A = "https://mp.weixin.qq.com/s/one"
B = "https://mp.weixin.qq.com/s/two"
V = "https://weixin.qq.com/sph/ABCDEFG"
PIC = "https://mmbiz.qpic.cn/mmbiz_png/example/640"


class CollectionAndV2Test(unittest.TestCase):
    def test_mixed_links_and_nested_export(self):
        self.assertEqual(collect.links(f"{V}，{A}\n{V}?from=a\n{A}?scene=1"), [V, A])
        self.assertFalse(collect.links("https://mp.weixin.qq.com.example.com/s/abc"))
        info = json.dumps({"appmsgex": [{"link": A}, {"link": B}]})
        page = json.dumps({"publish_list": [{"publish_info": info}]})
        self.assertEqual(collect.links(json.dumps({"publish_page": page})), [A, B])

    def test_images_and_save_with_min_bytes(self):
        data = {"photos": [PIC, PIC, "https://example.com/ad", PIC + "/2"], "author": "测试号", "title": "测试贴图", "is_album": True}
        result = collect.resolve_article(A, data)
        self.assertEqual(result.images, [PIC, PIC + "/2"])
        self.assertEqual(result.source, "mp_album")
        with self.assertRaises(Unavailable):
            collect.resolve_article(B, {})

        with patch("sphdl.download.download_stream") as download:
            def write(url, part, headers, **kwargs):
                self.assertEqual(headers["Referer"], "https://mp.weixin.qq.com/")
                part.parent.mkdir(parents=True, exist_ok=True)
                if url == PIC:
                    part.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 5000)
                else:
                    part.write_bytes(b"GIF89a" + b"1" * 100)  # 太小，会被 min_image_bytes 跳过
            download.side_effect = write
            with tempfile.TemporaryDirectory() as folder:
                saved = save_media(result, Path(folder), min_image_bytes=1024)
                self.assertEqual([f["name"] for f in saved["files"]], ["01.png"])
                self.assertTrue(any("跳过" in w for w in saved["warnings"]))
                lib = scan_library(Path(folder))
                self.assertEqual(len(lib), 1)
                self.assertEqual(lib[0]["kind"], "mp_album")
                self.assertEqual(lib[0]["author"], "测试号")

    def test_isaac64_encrypt_decrypt_roundtrip(self):
        fake_mp4 = b"\x00\x00\x00\x18ftypmp42" + b"A" * 140000
        key = "1234567890123456789"
        ks = generate_keystream(key, 131072, endian=">")
        encrypted = xor_bytes(fake_mp4[:131072], ks) + fake_mp4[131072:]
        self.assertNotIn(b"ftyp", encrypted[:32])
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "enc.mp4"
            p.write_bytes(encrypted)
            ok = decrypt_file_inplace(p, key)
            self.assertTrue(ok)
            self.assertEqual(p.read_bytes(), fake_mp4)

    def test_proxy_json_extractor(self):
        sample = {
            "data": {
                "object": [
                    {
                        "id": "99887766",
                        "nickname": "博主甲",
                        "username": "v2_abc@finder",
                        "likeCount": 120,
                        "objectDesc": {
                            "description": "一条精彩视频",
                            "media": [{
                                "url": "https://finder.video.qq.com/251/video.mp4",
                                "urlToken": "?token=xyz",
                                "decodeKey": "987654321",
                                "coverUrl": "https://mmbiz.qpic.cn/cover.jpg",
                                "videoPlayLen": 45,
                            }],
                        },
                    }
                ]
            }
        }
        items = _extract_from_json_payload(sample)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["author"], "博主甲")
        self.assertEqual(items[0]["decode_key"], "987654321")
        self.assertTrue(items[0]["video_url"].endswith("?token=xyz"))

    def test_mp_account_fetch_articles_parsing(self):
        publish_info = json.dumps({
            "appmsgex": [
                {"title": "第一篇贴图", "link": A, "cover": PIC, "item_show_type": 8, "update_time": 1700000000},
                {"title": "第二篇图文", "link": B, "cover": PIC, "item_show_type": 0, "update_time": 1700001000},
            ]
        })
        fake_resp = {
            "base_resp": {"ret": 0},
            "publish_page": json.dumps({
                "total_count": 20,
                "publish_list": [{"publish_info": publish_info}],
            }),
        }
        with patch("sphdl.mp_account.load_mp_auth", return_value={"token": "123", "cookie": "a=b"}), \
             patch("sphdl.mp_account._mp_get_json", return_value=fake_resp):
            res = fetch_mp_articles("MjM5TestBiz==", begin=0, count=10)
            self.assertEqual(res["total_count"], 20)
            self.assertTrue(res["has_more"])
            self.assertEqual(len(res["items"]), 2)
            self.assertEqual(res["items"][0]["kind"], "album")
            self.assertEqual(res["items"][1]["kind"], "article")

    def test_task_manager_captured_video_decryption(self):
        fake_mp4 = b"\x00\x00\x00\x18ftypmp42" + b"Z" * 20000
        key = "42424242"
        enc = xor_bytes(fake_mp4, generate_keystream(key, len(fake_mp4), endian=">"))
        with tempfile.TemporaryDirectory() as tmp:
            cfg = {"download_dir": tmp, "quality": "h264", "concurrency": 1, "min_image_bytes": 0}
            tm = TaskManager(lambda: cfg, lambda: None)
            with patch("sphdl.tasks.download_stream") as dl:
                def fake_dl(url, part, headers, **kwargs):
                    part.parent.mkdir(parents=True, exist_ok=True)
                    part.write_bytes(enc)
                dl.side_effect = fake_dl
                tasks = tm.enqueue([{
                    "task_type": "captured_video",
                    "id": "vid001",
                    "author": "测试博主",
                    "title": "加密视频测试",
                    "video_url": "https://finder.video.qq.com/test.mp4",
                    "decode_key": key,
                }])
                self.assertEqual(len(tasks), 1)
                tm._queue.join()
                listed = tm.list_tasks()
                self.assertEqual(listed[0]["status"], "done")
                saved_mp4 = Path(listed[0]["directory"]) / "video.mp4"
                self.assertEqual(saved_mp4.read_bytes(), fake_mp4)
