"""微信公众号后台扫码登录与整号历史文章/贴图分页拉取（零第三方付费 API）。

原理（同 wechat-article-exporter）：
1. 通过本机 Chrome 引导用户微信扫码登录 mp.weixin.qq.com（任意免费个人订阅号即可）。
2. 保存 token 与 Cookie 到本机 ~/.config/sph-dl/mp.cookie.json（权限 600）。
3. 粘贴任意 1 篇公众号文章链接时，自动提取文章内的 biz（fakeid）与公众号名称，
   调用官方 appmsgpublish 接口分页拉取该号的全部历史文章与贴图相册。
"""

from __future__ import annotations

import base64
import datetime
import html
import json
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from sphdl.cdp import DevTools, free_port, launch_chrome, stop_chrome, wait_page
from sphdl.config import CONFIG_DIR
from sphdl.errors import LoginExpired, LoginRequired, SphError
from sphdl.net import USER_AGENT

MP_COOKIE_PATH = CONFIG_DIR / "mp.cookie.json"
MP_HOST = "https://mp.weixin.qq.com"
LOGIN_TIMEOUT = 180

# 公众号后台接口全局节流与短期缓存，防止触发微信 ret=200013 频控
_MP_API_LOCK = threading.Lock()
_MP_LAST_CALL = 0.0
_MP_MIN_INTERVAL = 3.5
_MP_COOLDOWN_UNTIL = 0.0
_MP_CACHE: dict[tuple, tuple[float, object]] = {}
_MP_CACHE_TTL = 600.0

_TOKEN_RE = re.compile(r"[?&]token=(\d+)")
_BIZ_PATTERNS = (
    re.compile(r'var\s+biz\s*=\s*["\']([A-Za-z0-9+/=_-]{6,64})["\']'),
    re.compile(r'__biz=([A-Za-z0-9+/=_%-]{6,80})'),
    re.compile(r'window\.biz\s*=\s*["\']([A-Za-z0-9+/=_-]{6,64})["\']'),
)
_NICK_PATTERNS = (
    re.compile(r'var\s+nickname\s*=\s*htmlDecode\(["\']([^"\']+)["\']\)'),
    re.compile(r'var\s+nickname\s*=\s*["\']([^"\']+)["\']'),
    re.compile(r'id=["\']js_name["\'][^>]*>\s*([^<]+?)\s*<'),
    re.compile(r'property=["\']og:article:author["\']\s+content=["\']([^"\']+)["\']'),
)
_TITLE_PATTERNS = (
    re.compile(r'var\s+msg_title\s*=\s*["\']([^"\']+)["\']'),
    re.compile(r'property=["\']og:title["\']\s+content=["\']([^"\']+)["\']'),
    re.compile(r'id=["\']activity-name["\'][^>]*>\s*([^<]+?)\s*<'),
)


def load_mp_auth() -> dict | None:
    if not MP_COOKIE_PATH.exists():
        return None
    try:
        data = json.loads(MP_COOKIE_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("token") and data.get("cookie"):
            return data
    except (OSError, ValueError):
        pass
    return None


def save_mp_auth(token: str, cookie: str, nickname: str = "") -> dict:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "token": str(token).strip(),
        "cookie": str(cookie).strip(),
        "nickname": str(nickname or "").strip(),
        "updated_at": int(time.time()),
    }
    MP_COOKIE_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(MP_COOKIE_PATH, 0o600)
    except OSError:
        pass
    return payload


def clear_mp_auth() -> None:
    global _MP_COOLDOWN_UNTIL
    _MP_COOLDOWN_UNTIL = 0.0
    if MP_COOKIE_PATH.exists():
        MP_COOKIE_PATH.unlink()


def mp_auth_status() -> dict:
    auth = load_mp_auth()
    if not auth:
        return {"configured": False, "nickname": ""}
    return {
        "configured": True,
        "nickname": auth.get("nickname") or "已登录公众号后台",
        "updated_at": auth.get("updated_at") or 0,
    }


def _mp_get_json(path: str, params: dict, auth: dict) -> dict:
    global _MP_LAST_CALL, _MP_COOLDOWN_UNTIL
    cache_key = (path, tuple(sorted((k, str(v)) for k, v in params.items() if k != "token")))
    now = time.time()
    with _MP_API_LOCK:
        cached = _MP_CACHE.get(cache_key)
        if cached and now - cached[0] < _MP_CACHE_TTL:
            return cached[1]
        if now < _MP_COOLDOWN_UNTIL:
            wait_s = int(_MP_COOLDOWN_UNTIL - now) + 1
            raise SphError(f"微信公众号后台正在冷却防限流中，请 {wait_s} 秒后再试（避免连续点击延长限流）")
        # 全局节流：保证每次调用公众号后台接口至少间隔 3.5 秒
        elapsed = now - _MP_LAST_CALL
        if _MP_LAST_CALL > 0 and elapsed < _MP_MIN_INTERVAL:
            time.sleep(_MP_MIN_INTERVAL - elapsed)
        _MP_LAST_CALL = time.time()

    query = urllib.parse.urlencode(params)
    url = f"{MP_HOST}{path}?{query}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Cookie": auth["cookie"],
            "Referer": f"{MP_HOST}/cgi-bin/appmsg?t=media/appmsg_edit_v2&action=edit&isNew=1&type=10&token={auth['token']}&lang=zh_CN",
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "X-Requested-With": "XMLHttpRequest",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw = resp.read(16 * 1024 * 1024).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise SphError(f"公众号后台返回 HTTP {exc.code}") from None
    except OSError as exc:
        raise SphError(f"请求公众号后台失败：{exc}") from None

    try:
        data = json.loads(raw)
    except ValueError:
        raise LoginExpired("公众号后台登录已失效，请重新扫码登录") from None

    base_resp = data.get("base_resp") if isinstance(data, dict) else None
    if isinstance(base_resp, dict):
        ret = int(base_resp.get("ret", 0))
        if ret in (200003, 200040):
            raise LoginExpired("公众号后台登录已过期，请重新扫码登录")
        if ret == 200013:
            with _MP_API_LOCK:
                _MP_COOLDOWN_UNTIL = time.time() + 60.0
            raise SphError("微信触发了公众号后台频率限制（ret=200013）。已自动进入 60 秒防限流冷却，请稍等 1 分钟后再翻页（或切换另一个个人订阅号扫码）")
        if ret != 0:
            err_msg = base_resp.get("err_msg") or f"错误码 {ret}"
            raise SphError(f"公众号后台返回错误：{err_msg}")

    with _MP_API_LOCK:
        _MP_CACHE[cache_key] = (time.time(), data)
        if len(_MP_CACHE) > 200:
            _MP_CACHE.clear()
    return data


def identify_mp_from_url(url: str) -> dict:
    """从任意一篇公众号文章链接中提取 biz（fakeid）、公众号名称与文章标题。"""
    clean_url = url.strip()
    biz = ""
    nickname = ""
    title = ""

    parsed = urllib.parse.urlsplit(clean_url)
    qs = urllib.parse.parse_qs(parsed.query)
    if qs.get("__biz"):
        biz = urllib.parse.unquote(qs["__biz"][0])

    req = urllib.request.Request(
        clean_url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
        },
    )
    html_text = ""
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            html_text = resp.read(4 * 1024 * 1024).decode("utf-8", "replace")
    except OSError:
        pass

    if html_text:
        if not biz:
            for pat in _BIZ_PATTERNS:
                m = pat.search(html_text)
                if m:
                    biz = urllib.parse.unquote(m.group(1)).strip()
                    break
        for pat in _NICK_PATTERNS:
            m = pat.search(html_text)
            if m:
                nickname = html.unescape(m.group(1)).strip()
                break
        for pat in _TITLE_PATTERNS:
            m = pat.search(html_text)
            if m:
                title = html.unescape(m.group(1)).strip()
                break

    if not biz and not nickname:
        # 回退使用无头浏览器读取
        from sphdl.collect import read_page
        data = read_page(clean_url)
        biz = str(data.get("biz") or "").strip()
        nickname = str(data.get("author") or "").strip()
        title = str(data.get("title") or "").strip()

    if not biz and not nickname:
        raise SphError("未能从该文章中识别出公众号信息，请确认链接可在浏览器正常打开")

    return {
        "biz": biz,
        "nickname": nickname,
        "seed_url": clean_url,
        "seed_title": title,
    }


def search_mp_accounts(query: str, count: int = 8) -> list[dict]:
    """按公众号名称/微信号搜索，返回含 fakeid 的候选公众号列表。"""
    auth = load_mp_auth()
    if not auth:
        raise LoginRequired("请先扫码登录微信公众号后台（任意个人订阅号即可）")
    data = _mp_get_json(
        "/cgi-bin/searchbiz",
        {
            "action": "search_biz",
            "begin": 0,
            "count": max(1, min(10, count)),
            "query": query.strip(),
            "token": auth["token"],
            "lang": "zh_CN",
            "f": "json",
            "ajax": 1,
        },
        auth,
    )
    results = []
    for item in data.get("list") or []:
        if not isinstance(item, dict) or not item.get("fakeid"):
            continue
        results.append({
            "biz": str(item["fakeid"]),
            "nickname": str(item.get("nickname") or ""),
            "alias": str(item.get("alias") or ""),
            "avatar": str(item.get("round_head_img") or ""),
            "signature": str(item.get("signature") or ""),
        })
    return results


def fetch_mp_articles(biz: str, begin: int = 0, count: int = 5) -> dict:
    """分页拉取指定公众号（fakeid/biz）的历史文章与贴图相册列表。"""
    auth = load_mp_auth()
    if not auth:
        raise LoginRequired("请先扫码登录微信公众号后台（任意个人订阅号即可）")
    if not biz or not biz.strip():
        raise SphError("缺少公众号标识（biz）")

    data = _mp_get_json(
        "/cgi-bin/appmsgpublish",
        {
            "sub": "list",
            "search_field": "null",
            "begin": max(0, int(begin)),
            "count": max(1, min(20, int(count))),
            "query": "",
            "fakeid": biz.strip(),
            "type": "101_1",
            "free_publish_type": 1,
            "sub_action": "list_ex",
            "token": auth["token"],
            "lang": "zh_CN",
            "f": "json",
            "ajax": 1,
        },
        auth,
    )

    raw_page = data.get("publish_page")
    if isinstance(raw_page, str):
        try:
            page = json.loads(raw_page)
        except ValueError:
            page = {}
    elif isinstance(raw_page, dict):
        page = raw_page
    else:
        page = {}

    total_count = int(page.get("total_count") or 0)
    publish_list = page.get("publish_list") or []
    items: list[dict] = []
    seen_links: set[str] = set()

    for entry in publish_list:
        if not isinstance(entry, dict):
            continue
        raw_info = entry.get("publish_info")
        if isinstance(raw_info, str):
            try:
                info = json.loads(raw_info)
            except ValueError:
                continue
        elif isinstance(raw_info, dict):
            info = raw_info
        else:
            continue

        for art in info.get("appmsgex") or []:
            if not isinstance(art, dict):
                continue
            link = html.unescape(str(art.get("link") or "")).split("#")[0].strip()
            if not link or link in seen_links:
                continue
            seen_links.add(link)
            show_type = int(art.get("item_show_type") or 0)
            kind = "album" if show_type == 8 else "article"
            ts = int(art.get("update_time") or art.get("create_time") or 0)
            date_str = ""
            if ts > 0:
                date_str = datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
            items.append({
                "title": html.unescape(str(art.get("title") or "未命名文章")).strip(),
                "url": link,
                "cover": html.unescape(str(art.get("cover") or "")).strip(),
                "digest": html.unescape(str(art.get("digest") or "")).strip(),
                "kind": kind,
                "item_show_type": show_type,
                "create_time": date_str,
                "timestamp": ts,
            })

    next_begin = begin + len(publish_list)
    has_more = bool(publish_list) and (total_count == 0 or next_begin < total_count)
    return {
        "biz": biz.strip(),
        "total_count": total_count,
        "items": items,
        "has_more": has_more,
        "next_begin": next_begin,
    }


class MpQrLogin:
    """微信公众号后台（mp.weixin.qq.com）扫码登录控制器。"""

    def __init__(self, on_success):
        self.on_success = on_success
        self._lock = threading.Lock()
        self._status = "idle"
        self._message = "尚未开始"
        self._image: str | None = None
        self._thread: threading.Thread | None = None
        self._cancel = threading.Event()
        self._proc = None
        self._profile: Path | None = None

    def start(self) -> None:
        with self._lock:
            running = self._thread is not None and self._thread.is_alive()
        if running:
            return
        self._cancel.clear()
        self._set(status="starting", message="正在获取公众号后台登录二维码", image=None)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def snapshot(self) -> dict:
        with self._lock:
            data = {"status": self._status, "message": self._message}
            if self._image and self._status in {"starting", "waiting"}:
                data["image"] = self._image
            return data

    def cancel(self) -> None:
        self._cancel.set()
        stop_chrome(self._proc)
        self._proc = None

    def _set(self, **fields) -> None:
        with self._lock:
            if "status" in fields:
                self._status = fields["status"]
            if "message" in fields:
                self._message = fields["message"]
            if "image" in fields:
                self._image = fields["image"]

    def _run(self) -> None:
        try:
            self._drive()
        except Exception as exc:
            if not self._cancel.is_set():
                msg = re.sub(r"\s+", " ", str(exc)).strip()[:160]
                self._set(status="error", message=msg or "公众号扫码登录失败", image=None)
        finally:
            stop_chrome(self._proc)
            self._proc = None
            if self._profile is not None:
                shutil.rmtree(self._profile, ignore_errors=True)
                self._profile = None

    def _drive(self) -> None:
        profile = Path(tempfile.mkdtemp(prefix="weishi-mp-"))
        self._profile = profile
        port = free_port()
        self._proc = launch_chrome(profile, port)
        devtools = DevTools(wait_page(port))
        try:
            devtools.send("Fetch.enable", {"patterns": [
                {"urlPattern": "*mp.weixin.qq.com/cgi-bin/scanloginqrcode*action=getqrcode*", "requestStage": "Response"},
            ]})
            devtools.send("Network.enable")
            devtools.send("Page.enable")
            devtools.send("Page.navigate", {"url": "https://mp.weixin.qq.com/"})

            deadline = time.time() + LOGIN_TIMEOUT
            got_qr = False
            last_check = 0.0

            while time.time() < deadline:
                if self._cancel.is_set():
                    return
                event = devtools.next_event(1.0)
                if event and event.get("method") == "Fetch.requestPaused":
                    params = event.get("params") or {}
                    req_id = params.get("requestId")
                    try:
                        if req_id:
                            body = devtools.send("Fetch.getResponseBody", {"requestId": req_id})
                            raw_b64 = body.get("body") or ""
                            if body.get("base64Encoded") and raw_b64:
                                raw_bytes = base64.b64decode(raw_b64)
                                if len(raw_bytes) > 500:
                                    mime = "image/png" if raw_bytes.startswith(b"\x89PNG") else "image/jpeg"
                                    self._set(
                                        status="waiting",
                                        message="请用微信扫码并选择你的公众号（个人订阅号即可）确认登录",
                                        image=f"data:{mime};base64,{raw_b64}",
                                    )
                                    got_qr = True
                    finally:
                        if req_id:
                            try:
                                devtools.send("Fetch.continueRequest", {"requestId": req_id})
                            except SphError:
                                pass

                if got_qr and time.time() - last_check >= 1.2:
                    last_check = time.time()
                    href_res = devtools.send("Runtime.evaluate", {"expression": "location.href", "returnByValue": True})
                    href = str((href_res.get("result") or {}).get("value") or "")
                    m = _TOKEN_RE.search(href)
                    if m:
                        token = m.group(1)
                        cookies = devtools.send("Network.getAllCookies").get("cookies") or []
                        mp_cookies = [
                            f"{c['name']}={c['value']}"
                            for c in cookies
                            if "weixin.qq.com" in str(c.get("domain") or "") and c.get("name") and c.get("value")
                        ]
                        cookie_header = "; ".join(mp_cookies)
                        nick_res = devtools.send(
                            "Runtime.evaluate",
                            {
                                "expression": "(document.querySelector('.weui-desktop-account__nickname')?.textContent || '').trim()",
                                "returnByValue": True,
                            },
                        )
                        nickname = str((nick_res.get("result") or {}).get("value") or "")
                        if cookie_header:
                            self.on_success(token, cookie_header, nickname)
                            self._set(status="success", message="公众号后台已登录", image=None)
                            return

            self._set(status="expired", message="二维码已超时，请重新获取", image=None)
        finally:
            devtools.close()
