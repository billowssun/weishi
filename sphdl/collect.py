"""公众号文章配图与贴图相册提取器（快速 HTTP 解析 + 无头浏览器兜底）。"""

from __future__ import annotations

import hashlib
import html
import json
import re
import shutil
import tempfile
import threading
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import cdp
from .errors import InvalidLink, Unavailable
from .net import USER_AGENT
from .resolve import Resolved, _find_id, share_url_of

MP = "mp.weixin.qq.com"
HOSTS = {MP, "channels.weixin.qq.com", "weixin.qq.com"}
LINK = re.compile(r'https?://[^\s<>"\'，。；、）]+', re.I)
_QPIC_RE = re.compile(r"^https://(?:mmbiz(?:pic|video)?|mmbiz[0-9]+|mmbizpicnew)\.qpic\.cn/", re.I)
_ARTICLE_PACE_LOCK = threading.Lock()
_ARTICLE_LAST_FETCH = 0.0


def trusted(url: str) -> bool:
    try:
        p = urlsplit(url)
        return p.scheme == "https" and p.netloc in HOSTS
    except ValueError:
        return False


def article(url: str) -> bool:
    return trusted(url) and urlsplit(url).netloc == MP and (
        urlsplit(url).path in ("/s", "/mp/appmsg/show") or urlsplit(url).path.startswith("/s/")
    )


def export_urls(text: str):
    """支持纯文本链接列表或嵌套 JSON 清单。"""
    if not text.lstrip().startswith(("{", "[")):
        yield text
        return
    try:
        root = json.loads(text)
    except (ValueError, RecursionError):
        yield text
        return
    stack = [(root, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > 20:
            continue
        if isinstance(node, dict):
            stack.extend((v, depth + 1) for v in reversed(list(node.values())))
        elif isinstance(node, list):
            stack.extend((v, depth + 1) for v in reversed(node))
        elif isinstance(node, str):
            if node.lstrip().startswith(("{", "[")):
                try:
                    stack.append((json.loads(node), depth + 1))
                    continue
                except (ValueError, RecursionError):
                    pass
            yield node


def links(text: str) -> list[str]:
    text = "\n".join(export_urls(text))
    found = {}
    for raw in LINK.findall(html.unescape(text.replace(r"\/", "/"))):
        url = raw.rstrip(".,);」』").replace("http://", "https://", 1).split("#")[0]
        if not trusted(url):
            continue
        if article(url):
            p = urlsplit(url)
            query = parse_qs(p.query)
            key = (p.path, *(query.get(k, [""])[0] for k in ("__biz", "mid", "idx", "sn")))
            found.setdefault(key if p.path.startswith("/s/") or all(key[1:4]) else url, url)
        elif _find_id(url):
            found[_find_id(url)] = share_url_of(_find_id(url))
    return list(found.values())


READ = r"""(() => {
 const root = document.querySelector('#js_content');
 const txt = sel => document.querySelector(sel)?.textContent.trim();
 const photos = Array.from(window.picture_page_info_list || [], x=>x?.cdn_url);
 const imgs = Array.from(root?.querySelectorAll('img') || [], x=>x.dataset.src || x.dataset.original || x.src);
 const css = Array.from(root?.querySelectorAll('[style*=background]') || [],
   x=>x.style.backgroundImage.match(/url\(["']?([^"')]+)/)?.[1]);
 const biz = window.biz || document.documentElement.innerHTML.match(/var\s+biz\s*=\s*["']?([\w+=/-]{4,128})/)?.[1];
 return {
   title: txt('#activity-name') || document.title,
   author: txt('#js_name'),
   biz: String(biz || ''),
   is_album: photos.length > 0,
   photos: photos.concat(imgs, css).filter(Boolean).slice(0, 500)
 };
})()"""


@contextmanager
def browser_directory():
    tmp = tempfile.mkdtemp()
    try:
        yield Path(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _fast_parse_article_html(url: str) -> dict | None:
    """优先直接 HTTP 抓取公众号文章源码，速度比启动浏览器快 10 倍，并自动节流防风控。"""
    global _ARTICLE_LAST_FETCH
    with _ARTICLE_PACE_LOCK:
        now = time.time()
        if _ARTICLE_LAST_FETCH > 0 and now - _ARTICLE_LAST_FETCH < 1.5:
            time.sleep(1.5 - (now - _ARTICLE_LAST_FETCH))
        _ARTICLE_LAST_FETCH = time.time()
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=18) as resp:
            raw = resp.read(5 * 1024 * 1024).decode("utf-8", "replace")
    except OSError:
        return None

    if "环境异常" in raw or "去验证" in raw:
        return None

    photos: list[str] = []
    # 1. 贴图相册（小绿书 picture_page_info_list）
    album_urls = re.findall(r"cdn_url\s*:\s*JsDecode\(['\"]([^'\"]+)['\"]\)", raw)
    if not album_urls:
        album_urls = re.findall(r"['\"]cdn_url['\"]\s*:\s*['\"](https?://[^'\"]+)['\"]", raw)
    is_album = bool(album_urls)
    for u in album_urls:
        photos.append(u.replace(r"\x26amp;", "&").replace(r"\x26", "&").replace(r"\/", "/"))

    # 2. 正文 img data-src / src
    content_match = re.search(r'id=["\']js_content["\'][^>]*>(.*?)</div>\s*(?:<script|<div\s+class="rich_media_tool)', raw, re.S)
    scope = content_match.group(1) if content_match else raw
    for m in re.finditer(r'(?:data-src|data-original)=["\'](https?://[^"\']+)["\']', scope):
        photos.append(m.group(1))
    for m in re.finditer(r'url\(["\']?(https?://mmbiz[^"\')]+)["\']?\)', scope):
        photos.append(m.group(1))

    if not photos:
        return None

    title_m = (
        re.search(r'property=["\']og:title["\']\s+content=["\']([^"\']+)["\']', raw)
        or re.search(r'var\s+msg_title\s*=\s*["\']([^"\']+)["\']', raw)
        or re.search(r'id=["\']activity-name["\'][^>]*>\s*([^<]+?)\s*<', raw)
    )
    author_m = (
        re.search(r'var\s+nickname\s*=\s*htmlDecode\(["\']([^"\']+)["\']\)', raw)
        or re.search(r'id=["\']js_name["\'][^>]*>\s*([^<]+?)\s*<', raw)
    )
    biz_m = re.search(r'var\s+biz\s*=\s*["\']([A-Za-z0-9+/=_-]{6,64})["\']', raw)
    return {
        "title": html.unescape(title_m.group(1)).strip() if title_m else "",
        "author": html.unescape(author_m.group(1)).strip() if author_m else "",
        "biz": biz_m.group(1).strip() if biz_m else "",
        "is_album": is_album,
        "photos": photos[:500],
    }


def read_page(url: str) -> dict:
    if not trusted(url):
        raise InvalidLink("请提供公众号文章的 HTTPS 链接")
    with browser_directory() as tmp:
        port = cdp.free_port()
        proc = cdp.launch_chrome(Path(tmp), port)
        tab = None
        try:
            tab = cdp.DevTools(cdp.wait_page(port))

            def evaluate(js):
                result = tab.send("Runtime.evaluate", {"expression": js, "returnByValue": True})
                return result.get("result", {}).get("value")

            tab.send("Page.navigate", {"url": url})
            for _ in range(50):
                time.sleep(0.3)
                if evaluate("location.href !== 'about:blank' && document.readyState !== 'loading'"):
                    break
            else:
                raise Unavailable("页面加载超时")
            if not trusted(evaluate("location.href") or ""):
                raise Unavailable("页面跳转到微信以外的地址")
            time.sleep(0.6)
            return evaluate(READ) or {}
        finally:
            if tab:
                tab.close()
            cdp.stop_chrome(proc)


def resolve_article(url: str, data: dict | None = None) -> Resolved:
    if data is None:
        data = _fast_parse_article_html(url)
        if data is None:
            data = read_page(url)
    images: dict[str, bool] = {}
    for source in data.get("photos", []):
        if not isinstance(source, str):
            continue
        src = html.unescape(source).replace("http://", "https://", 1).strip()
        if src.startswith("//"):
            src = "https:" + src
        if _QPIC_RE.match(src):
            images[src] = True
    if not images:
        raise Unavailable("没有读到正文配图或贴图。请检查文章是否可在浏览器打开，或是否需要微信验证。")
    key = hashlib.sha256(url.encode()).hexdigest()[:12]
    title = data.get("title") or "公众号图片"
    source_tag = "mp_album" if data.get("is_album") else "mp"
    return Resolved(
        key, url, data.get("author") or title[:32], title,
        next(iter(images)), None, None, list(images),
        None, None, {}, None, None, source_tag,
    )
