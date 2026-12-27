"""Public WeChat pages, read in a fresh browser profile."""
from __future__ import annotations

import hashlib
import html
import json
import re
import shutil
from contextlib import contextmanager
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from . import cdp
from .errors import InvalidLink, Unavailable
from .resolve import Resolved, _find_id, share_url_of

MP = "mp.weixin.qq.com"
HOSTS = {MP, "channels.weixin.qq.com", "weixin.qq.com"}
LINK = re.compile(r'https?://[^\s<>"\'，。；、）]+', re.I)


def trusted(url):
    try:
        p = urlsplit(url)
        return p.scheme == "https" and p.netloc in HOSTS
    except ValueError:
        return False


def article(url):
    return trusted(url) and urlsplit(url).netloc == MP and (
        urlsplit(url).path in ("/s", "/mp/appmsg/show") or urlsplit(url).path.startswith("/s/")
    )


def export_urls(text):
    """Read plain lists or nested publish_page / publish_info JSON."""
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
            stack.extend((v, depth+1) for v in reversed(list(node.values())))
        elif isinstance(node, list):
            stack.extend((v, depth+1) for v in reversed(node))
        elif isinstance(node, str):
            if node.lstrip().startswith(("{", "[")):
                try:
                    stack.append((json.loads(node), depth+1))
                    continue
                except (ValueError, RecursionError):
                    pass
            yield node


def links(text):
    text = "\n".join(export_urls(text))
    found = {}
    for raw in LINK.findall(html.unescape(text.replace(r"\/", "/"))):
        url = raw.rstrip(".,);」』").replace("http://", "https://", 1).split("#")[0]
        if not trusted(url):
            continue
        if article(url):
            p = urlsplit(url)
            query = parse_qs(p.query)
            key = (p.path, *(query.get(k, [''])[0] for k in ('__biz','mid','idx','sn')))
            found.setdefault(key if p.path.startswith('/s/') or all(key[1:4]) else url, url)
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
 return {title:txt('#activity-name') || document.title, author:txt('#js_name'),
   biz:String(biz || ''), photos:photos.concat(imgs,css).filter(Boolean).slice(0,500)};
})()"""

@contextmanager
def browser_directory():
    tmp = tempfile.mkdtemp()
    try:
        yield Path(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def read_page(url):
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
            tab.send("Page.navigate", {"url":url})
            for _ in range(50):
                time.sleep(.3)
                if evaluate("location.href !== 'about:blank' && document.readyState !== 'loading'"):
                    break
            else:
                raise Unavailable("页面加载超时")
            if not trusted(evaluate("location.href") or ""):
                raise Unavailable("页面跳转到微信以外的地址")
            time.sleep(.6)
            return evaluate(READ) or {}
        finally:
            if tab:
                tab.close()
            cdp.stop_chrome(proc)


def resolve_article(url, data=None):
    data = read_page(url) if data is None else data
    images = {}
    for source in data.get("photos", []):
        if not isinstance(source, str):
            continue
        src = html.unescape(source).replace("http://", "https://", 1)
        if src.startswith("//"):
            src = "https:" + src
        if re.match(r"^https://(?:mmbiz(?:pic|video)?|mmbiz[0-9]+|mmbizpicnew)\.qpic\.cn/", src):
            images[src] = True
    if not images:
        raise Unavailable("没有读到正文配图或贴图。请检查文章是否可在浏览器打开，或是否需要微信验证。")
    key = hashlib.sha256(url.encode()).hexdigest()[:12]
    title = data.get("title") or "公众号图片"
    return Resolved(key, url, data.get("author") or title[:32], title, None, None,
                    None, list(images), None, None, {}, None, None, "mp")
