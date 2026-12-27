"""Resolve an individual work to its publisher and page through explicit bindings."""
from __future__ import annotations

import html
import json
import re
import urllib.error
import urllib.request
import uuid
from urllib.parse import parse_qsl, urlencode, urlsplit

from .collect import article, links
from .errors import SphError
from .net import _NoRedirect
from .resolve import Resolved

BASE = "https://api.justoneapi.com/api/"
CHANNEL = "weixin-channels/"
HISTORY = "weixin/get-account-history-articles/v1"


def request(token, route, form=False, **fields):
    if not token or not token.strip():
        raise SphError("请先在作者采集区填写 JustOneAPI 密钥。单条保存无需此密钥。")
    body = urlencode(dict(fields, token=token.strip()))
    url = BASE + route + ("" if form else "?" + body)
    req = urllib.request.Request(url, data=body.encode() if form else None)
    try:
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=40) as response:
            result = json.loads(response.read(12 * 1024 * 1024))
    except urllib.error.HTTPError as exc:
        raise SphError(f"作者服务返回 HTTP {exc.code}，请检查密钥、接口权限和额度") from None
    except (OSError, ValueError):
        raise SphError("作者服务连接失败或响应不完整，请稍后重试") from None
    if not isinstance(result, dict) or str(result.get("code")) != "0":
        code = str(result.get("code")) if isinstance(result, dict) else ""
        raise SphError("作者服务查询失败，请检查密钥、权限和余额" + (" · " + code if code.isdecimal() else ""))
    if not isinstance(result.get("data"), dict):
        raise SphError("作者服务没有返回可用数据")
    return result["data"]


def public_media(value):
    if not isinstance(value, str):
        return None
    host = urlsplit(value).netloc.lower()
    if value.startswith("https://") and host.endswith((".video.qq.com", ".video.gtimg.com", ".qpic.cn", ".finder.video.qq.com")):
        return value
    return None


class Catalog:
    def __init__(self):
        self.sources = {}
        self.works = {}
        self.seen = set()
        self.name = ""
        self.seed = ""

    def add(self, kind, uid, name):
        if uid and (kind, uid) not in self.sources:
            self.sources[kind, uid] = dict(kind=kind, uid=uid, name=name or uid,
                                           cursor="", done=False, history=set())

    def bind_mp(self, uid, name):
        for kind in ("ARTICLE", "IMAGE"):
            self.add(kind, uid, name)

    def start(self, text, token):
        seeds = links(text)
        if len(seeds) != 1:
            raise SphError("请粘贴同一位作者的一条作品分享链接")
        self.seed = seeds[0]
        if article(self.seed):
            parts = urlsplit(self.seed)
            query = [(k,v) for k,v in parse_qsl(parts.query) if k in {"__biz","mid","idx","sn","chksm"}]
            clean = parts._replace(query=urlencode(query), fragment="").geturl()
            data = request(token, CHANNEL+"get-bound-channel/v1", url=clean)
            account = data.get("AccountInfo") or {}
            self.name = account.get("NickName")
            self.bind_mp(account.get("UserName"), self.name)
            bound = data.get("VideoFinderInfo") or {}
            self.add("VIDEO", bound.get("user_name"), bound.get("nickname"))
        else:
            data = request(token, CHANNEL+"get-video-basic-info/v1", feedInfo=self.seed)
            info = data.get("data") or data
            self.name = info.get("nickname")
            self.add("VIDEO", info.get("v2_name"), self.name)
        if not self.sources:
            raise SphError("未取得该作品的作者标识，无法确认其他作品归属")
        return self.page(token, 0)

    def page(self, token, index):
        if type(index) is not int or not 0 <= index < len(self.sources):
            raise SphError("作品分类已失效，请重新查询作者")
        source = list(self.sources.values())[index]
        if source["done"]:
            raise SphError("该分类已加载完毕")
        kind, uid, cursor = source["kind"], source["uid"], source["cursor"]
        rows = []
        if kind == "VIDEO":
            data = request(token, CHANNEL+"get-account-videos/v1", True, v2Name=uid, last_buffer=cursor)
            contact = data.get("contact") or {}
            if contact.get("username") and contact["username"] != uid:
                raise SphError("返回的视频号与作品作者不符，已停止")
            binding = contact.get("bind_info") or {}
            for field in ("profile_biz_info", "biz_info"):
                for biz in (binding.get(field) or {}).get("info") or []:
                    self.bind_mp(biz.get("biz_username"), biz.get("biz_nickname"))
            for item in data.get("object") or []:
                oid = str(item.get("object_id") or "")
                if not re.fullmatch("[0-9]{1,32}", oid):
                    continue
                rows.append((oid, item.get("title"), item))
            more = data.get("last_buffer") if str(data.get("continue_flag")) != "0" else ""
        else:
            data = request(token, HISTORY, True, username=uid, itemShowType=kind, offset=cursor)
            if data.get("biz_username") and data["biz_username"] != uid:
                raise SphError("返回的公众号与作品作者不符，已停止")
            for message in data.get("articles") or []:
                for item in (message.get("appMsg") or {}).get("detailInfo") or []:
                    url = html.unescape(item.get("contentUrl") or "").split("#")[0]
                    if article(url):
                        rows.append((url, item.get("title") or item.get("showDesc"), item))
            more = data.get("next_offset") if str(data.get("is_end")) != "1" else ""
        result = []
        for key, title, item in rows:
            identity = (uid, key)
            if identity in self.seen:
                continue
            self.seen.add(identity)
            name = str(title or "未命名作品")[:160]
            url = key
            if kind == "VIDEO":
                url = "work:" + uuid.uuid4().hex
                self.works[url] = (key, name, source["name"], item)
            result.append(dict(url=url, title=name, kind=kind, account=source["name"]))
        source["history"].add(cursor)
        source["done"] = not more or more in source["history"]
        source["cursor"] = more
        return dict(author=self.name or source["name"], rows=result,
                    sources=[dict(kind=s["kind"], name=s["name"], done=s["done"])
                             for s in self.sources.values()])

    def video(self, key, token, share_only=False):
        if key not in self.works:
            raise SphError("作品列表已失效，请重新查询作者")
        oid, title, author, item = self.works[key]
        url = public_media(item.get("download_url"))
        if url and not share_only:
            return Resolved(oid, "", author, title, public_media(item.get("cover_url")), url,
                            "generic", [], None, item.get("video_play_len"), {}, None, None, "catalog")
        urls = links(item.get("openurl") or "")
        if not urls:
            data = request(token, CHANNEL+"get-video-share-url/v1", objectId=oid)
            urls = links(data.get("feedH5Url") or "")
            for match in data.get("urlList") or []:
                if not urls and str(match.get("objectId")) == oid:
                    urls = links(match.get("feedH5Url") or "")
            if urls:
                item["openurl"] = urls[0]
        if not urls or article(urls[0]):
            raise SphError("服务未提供可用的作品分享地址")
        return urls[0]
