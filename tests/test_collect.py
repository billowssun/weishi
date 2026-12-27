import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sphdl import collect
from sphdl.download import save_media
from sphdl.authors import Catalog
from sphdl.errors import Unavailable, SphError

A = "https://mp.weixin.qq.com/s/one"
B = "https://mp.weixin.qq.com/s/two"
V = "https://weixin.qq.com/sph/ABCDEFG"
PIC = "https://mmbiz.qpic.cn/mmbiz_png/example/640"


class CollectionTest(unittest.TestCase):
    def test_mixed(self):
        self.assertEqual(collect.links(f"{V}，{A}\n{V}?from=a\n{A}?scene=1"), [V, A])
        self.assertFalse(collect.links("https://mp.weixin.qq.com.example.com/s/abc"))

    def test_nested_export(self):
        info = json.dumps({"appmsgex":[{"link":A}, {"link":B}]})
        page = json.dumps({"publish_list":[{"publish_info": info}]})
        self.assertEqual(collect.links(json.dumps({"publish_page":page})), [A, B])

    @patch("sphdl.authors.request")
    def test_video_to_account_and_bound_articles(self, call):
        catalog = Catalog()
        binding = {"biz_info":{"info":[{"biz_username":"gh_test","biz_nickname":"作者"}]}}
        first = {"contact":{"username":"x@finder","bind_info":binding},
                 "object":[{"object_id":"123","title":"视频"}], "last_buffer":"A+/=", "continue_flag":1}
        articles = {"articles":[{"appMsg":{"detailInfo":[{"contentUrl":A},{"contentUrl":B}]}}]}
        call.side_effect = [{"data":{"nickname":"作者","v2_name":"x@finder"}}, first,
                            dict(first,object=[{"object_id":"123"},{"object_id":"456"}]),
                            articles, {"feedH5Url":V}]
        result = catalog.start("分享 "+V, "test")
        self.assertEqual([s["kind"] for s in result["sources"]], ["VIDEO","ARTICLE","IMAGE"])
        self.assertEqual(call.call_args.kwargs["v2Name"],"x@finder")
        second = catalog.page("test",0)
        self.assertEqual(call.call_args.kwargs["last_buffer"],"A+/=")
        self.assertTrue(second["sources"][0]["done"])
        self.assertEqual(len(second["rows"]),1)
        self.assertEqual([r["url"] for r in catalog.page("test",1)["rows"]],[A,B])
        self.assertEqual(catalog.video(result["rows"][0]["url"],"test"),V)

    @patch("sphdl.authors.request")
    def test_article_to_images_and_bound_video(self, call):
        catalog = Catalog()
        call.side_effect = [{"AccountInfo":{"UserName":"gh_test","NickName":"作者"},
                            "VideoFinderInfo":{"user_name":"abc@finder","nickname":"视频号"}},
                            {"articles":[]}, {"articles":[{"appMsg":{"detailInfo":[{"contentUrl":A}]}}]},
                            {"contact":{"username":"other@finder"}}]
        self.assertEqual(len(catalog.start(A,"test")["sources"]),3)
        self.assertEqual(catalog.page("test",1)["rows"][0]["url"], A)
        self.assertEqual(call.call_args.kwargs["itemShowType"],"IMAGE")
        with self.assertRaises(SphError):
            catalog.page("test",2)

    @patch("sphdl.authors.request")
    def test_no_name_matching(self, call):
        call.return_value={"data":{"nickname":"同名作者"}}
        with self.assertRaises(SphError):
            Catalog().start(V,"test")
        self.assertEqual(call.call_count,1)

    def test_no_key(self):
        with self.assertRaisesRegex(SphError,"密钥"):
            Catalog().start(V,"")

    def test_images(self):
        data = {"photos":[PIC, PIC, "https://example.com/ad", PIC+"/2"]}
        result = collect.resolve_article(A, data)
        self.assertEqual(result.images, [PIC, PIC+"/2"])
        with self.assertRaises(Unavailable):
            collect.resolve_article(B, {})

    @patch("sphdl.download.download_stream")
    def test_save(self, download):
        def write(url, part, headers, **kwargs):
            self.assertEqual(headers["Referer"], "https://mp.weixin.qq.com/")
            part.parent.mkdir(exist_ok=True)
            part.write_bytes(b"GIF89a" if url == PIC else b"<html>")
        download.side_effect = write
        with tempfile.TemporaryDirectory() as folder:
            item = collect.resolve_article(A, {"photos":[PIC, PIC+"/2"]})
            result = save_media(item, Path(folder))
            self.assertEqual([f["name"] for f in result["files"]], ["01.gif"])
            self.assertEqual(len(result["warnings"]), 1)
            self.assertFalse(list(Path(folder).rglob("*.part")))
