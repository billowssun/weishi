import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sphdl import collect
from sphdl.clipboard import ClipboardCollector
from sphdl.download import save_media
from sphdl.errors import Unavailable
from sphdl.mp_account import fetch_mp_articles
from sphdl.tasks import scan_library

A = "https://mp.weixin.qq.com/s/one"
B = "https://mp.weixin.qq.com/s/two"
V = "https://weixin.qq.com/sph/ABCDEFG"
V2 = "https://weixin.qq.com/sph/HIJKLMN"
PIC = "https://mmbiz.qpic.cn/mmbiz_png/example/640"


class CollectionAndV21Test(unittest.TestCase):
    def test_mixed_links_and_nested_export(self):
        self.assertEqual(collect.links(f"{V}，{A}\n{V}?from=a\n{A}?scene=1"), [V, A])
        self.assertFalse(collect.links("https://mp.weixin.qq.com.example.com/s/abc"))
        info = json.dumps({"appmsgex": [{"link": A}, {"link": B}]})
        page = json.dumps({"publish_list": [{"publish_info": info}]})
        self.assertEqual(collect.links(json.dumps({"publish_page": page})), [A, B])

    def test_images_and_save_with_min_bytes(self):
        data = {
            "photos": [PIC, PIC, "https://example.com/ad", PIC + "/2"],
            "author": "测试号",
            "title": "测试贴图",
            "is_album": True,
        }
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
                    part.write_bytes(b"GIF89a" + b"1" * 100)
            download.side_effect = write
            with tempfile.TemporaryDirectory() as folder:
                saved = save_media(result, Path(folder), min_image_bytes=1024)
                self.assertEqual([f["name"] for f in saved["files"]], ["01.png"])
                self.assertTrue(any("跳过" in w for w in saved["warnings"]))
                lib = scan_library(Path(folder))
                self.assertEqual(len(lib), 1)
                self.assertEqual(lib[0]["kind"], "mp_album")
                self.assertEqual(lib[0]["author"], "测试号")

    def test_clipboard_collector_dedup_and_auto_enqueue(self):
        queued = []
        def fake_enrich(url, kind, get_cookie):
            return {
                "title": "实测视频标题" if kind == "sph" else "实测文章标题",
                "author": "测试作者",
                "cover_url": PIC,
                "media_type": "sph_video" if kind == "sph" else "mp_album",
                "image_count": 0 if kind == "sph" else 6,
                "duration": 62 if kind == "sph" else 0,
                "interactions": {"like": 88} if kind == "sph" else {},
            }
        collector = ClipboardCollector(
            on_auto_enqueue=lambda items: queued.extend(items),
            reader=lambda: "",
            enricher=fake_enrich,
        )
        added1 = collector.ingest_text(f"看看这条视频 {V} 还有这篇 {A}")
        self.assertEqual(len(added1), 2)
        self.assertEqual(queued, [])
        collector._enrich_q.join()
        enriched = collector.get_item(V)
        self.assertEqual(enriched["meta_status"], "ready")
        self.assertEqual(enriched["title"], "实测视频标题")
        self.assertEqual(enriched["author"], "测试作者")
        self.assertEqual(enriched["duration"], 62)

        # 重复链接自动去重
        added_dup = collector.ingest_text(f"{V}")
        self.assertEqual(added_dup, [])

        # 开启自动下载后，新链接立即触发回调
        collector.set_auto_download(True)
        added2 = collector.ingest_text(f"新视频 {V2}")
        self.assertEqual(len(added2), 1)
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["url"], V2)
        self.assertTrue(queued[0]["enqueued"])

        collector.remove(A)
        self.assertEqual(collector.status()["count"], 2)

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
