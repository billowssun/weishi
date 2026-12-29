"""微拾 2.1 本机 HTTP 服务（纯绿色免证书版，仅供本机桌面窗口与浏览器访问）。"""

from __future__ import annotations

import atexit
import json
import mimetypes
import os
import re
import signal
import subprocess
import sys
import threading
import urllib.parse
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from sphdl import __version__
from sphdl.auth import (
    default_cookie_file,
    load_cookie,
    missing_fields,
    save_cookie,
    validate_cookie,
)
from sphdl.clipboard import ClipboardCollector
from sphdl.collect import article, links, resolve_article
from sphdl.config import load_config, save_config
from sphdl.errors import LoginExpired, LoginRequired, SphError
from sphdl.mp_account import (
    MpQrLogin,
    clear_mp_auth,
    fetch_mp_articles,
    identify_mp_from_url,
    mp_auth_status,
    save_mp_auth,
    search_mp_accounts,
)
from sphdl.net import USER_AGENT
from sphdl.qr_login import QrLogin
from sphdl.resolve import resolve_link
from sphdl.tasks import TaskManager, scan_library

PAGE_PATH = Path(__file__).with_name("page.html")
RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)$")
_IMG_PROXY_HOSTS = (".qpic.cn", ".qq.com", ".gtimg.com", ".weixin.qq.com")


class App:
    def __init__(self, out_dir: Path, cookie_path: Path | None = None, port: int = 8765):
        self.cookie_path = cookie_path or default_cookie_file()
        self.port = port
        self._config_lock = threading.Lock()
        self.config = load_config(out_dir)
        self.out_dir = Path(self.config["download_dir"]).expanduser()
        self.cookie_memory: str | None = None

        self.qr = QrLogin(self._save_yuanbao_qr)
        self.mp_qr = MpQrLogin(self._save_mp_qr)
        self.tasks = TaskManager(self.get_config, self.current_cookie)
        self.clipboard = ClipboardCollector(
            on_auto_enqueue=self._auto_enqueue_clipboard,
            get_cookie=self.current_cookie,
        )

    def _auto_enqueue_clipboard(self, items: list[dict]) -> None:
        quality = self.get_config().get("quality", "h264")
        payload = [
            {
                "task_type": "mp_article" if it.get("kind") == "mp" else "link",
                "url": it["url"],
                "title": it.get("snippet") or it["url"],
                "quality": quality,
            }
            for it in items
        ]
        if payload:
            self.tasks.enqueue(payload)

    def get_config(self) -> dict:
        with self._config_lock:
            return dict(self.config)

    def update_config(self, updates: dict) -> dict:
        with self._config_lock:
            self.config = save_config(updates, self.config)
            self.out_dir = Path(self.config["download_dir"]).expanduser()
            return dict(self.config)

    def current_cookie(self) -> str | None:
        if self.cookie_memory is not None:
            return self.cookie_memory or None
        cookie, _ = load_cookie(str(self.cookie_path) if self.cookie_path else None)
        return cookie

    def clear_yuanbao_cookie(self) -> None:
        if self.cookie_path and self.cookie_path.exists():
            self.cookie_path.unlink()
        self.cookie_memory = ""

    def _save_yuanbao_qr(self, header: str) -> None:
        save_cookie(header, self.cookie_path)
        self.cookie_memory = None

    def _save_mp_qr(self, token: str, cookie: str, nickname: str) -> None:
        save_mp_auth(token, cookie, nickname)

    def yuanbao_status(self) -> dict:
        cookie = self.current_cookie()
        if not cookie:
            return {"configured": False, "missing": ["hy_user", "hy_token"]}
        lacking = missing_fields(cookie)
        return {"configured": not lacking, "missing": lacking}

    def shutdown(self) -> None:
        try:
            self.clipboard.stop()
        except Exception:
            pass
        try:
            self.qr.cancel()
        except Exception:
            pass
        try:
            self.mp_qr.cancel()
        except Exception:
            pass


def _pick_directory() -> str | None:
    if sys.platform == "darwin":
        res = subprocess.run(
            ["osascript", "-e", 'POSIX path of (choose folder with prompt "选择微拾下载保存目录")'],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            return res.stdout.strip()
        return None
    if os.name == "nt":
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$f = New-Object System.Windows.Forms.FolderBrowserDialog; "
            "$f.Description = '选择微拾下载保存目录'; "
            "if ($f.ShowDialog() -eq 'OK') { Write-Output $f.SelectedPath }"
        )
        res = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    return None


def _reveal_in_os(path: Path) -> bool:
    target = path.expanduser()
    if not target.exists():
        return False
    if sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(target)] if target.is_file() else ["open", str(target)])
        return True
    if os.name == "nt":
        if target.is_file():
            subprocess.Popen(["explorer", "/select,", str(target)])
        else:
            subprocess.Popen(["explorer", str(target)])
        return True
    return False


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            if path == "/":
                self._send_bytes(PAGE_PATH.read_bytes(), "text/html; charset=utf-8")
                return
            if path == "/api/state":
                clip = app.clipboard.status()
                self._send_json({
                    "version": __version__,
                    "config": app.get_config(),
                    "yuanbao": app.yuanbao_status(),
                    "mp": mp_auth_status(),
                    "clipboard": {
                        "running": clip["running"],
                        "auto_download": clip["auto_download"],
                        "count": clip["count"],
                    },
                    "task_stats": app.tasks.stats(),
                })
                return
            if path == "/api/auth/yuanbao/qr/status":
                self._send_json({"qr": app.qr.snapshot(), "auth": app.yuanbao_status()})
                return
            if path == "/api/auth/mp/qr/status":
                self._send_json({"qr": app.mp_qr.snapshot(), "auth": mp_auth_status()})
                return
            if path == "/api/clipboard/status":
                self._send_json(app.clipboard.status())
                return
            if path == "/api/tasks":
                self._send_json({
                    "stats": app.tasks.stats(),
                    "items": app.tasks.list_tasks(),
                })
                return
            if path == "/api/library":
                cfg = app.get_config()
                items = scan_library(Path(cfg["download_dir"]))
                self._send_json({"dir": cfg["download_dir"], "items": items})
                return
            if path == "/api/img-proxy":
                qs = urllib.parse.parse_qs(parsed.query)
                target = (qs.get("url") or [""])[0].strip()
                self._serve_img_proxy(target)
                return
            if path.startswith("/files/"):
                self._serve_file(path[len("/files/"):])
                return
            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self):
            path = urllib.parse.urlsplit(self.path).path
            if not self._same_origin():
                self._send_json({"ok": False, "error": "只接受本机页面发出的请求"}, HTTPStatus.FORBIDDEN)
                return
            try:
                body = self._read_json()
            except ValueError:
                self._send_json({"ok": False, "error": "请求内容格式不正确"}, HTTPStatus.BAD_REQUEST)
                return

            try:
                if path == "/api/config":
                    cfg = app.update_config(body)
                    self._send_json({"ok": True, "config": cfg})
                elif path == "/api/fs/pick-dir":
                    chosen = _pick_directory()
                    if chosen:
                        cfg = app.update_config({"download_dir": chosen})
                        self._send_json({"ok": True, "dir": chosen, "config": cfg})
                    else:
                        self._send_json({"ok": False, "cancelled": True})
                elif path == "/api/fs/reveal":
                    target = Path(str(body.get("path") or app.get_config()["download_dir"]))
                    ok = _reveal_in_os(target)
                    self._send_json({"ok": ok})
                elif path == "/api/preview":
                    self._handle_preview(body)
                elif path == "/api/tasks/enqueue":
                    items = body.get("items") or []
                    if not isinstance(items, list) or not items:
                        raise SphError("没有可加入队列的作品")
                    created = app.tasks.enqueue(items)
                    self._send_json({"ok": True, "tasks": created, "stats": app.tasks.stats()})
                elif path == "/api/tasks/retry":
                    count = app.tasks.retry(body.get("id"))
                    self._send_json({"ok": True, "retried": count, "stats": app.tasks.stats()})
                elif path == "/api/tasks/clear":
                    removed = app.tasks.clear_finished()
                    self._send_json({"ok": True, "removed": removed, "stats": app.tasks.stats()})
                # 元宝登录
                elif path == "/api/auth/yuanbao/qr/start":
                    app.qr.start()
                    self._send_json({"ok": True, "qr": app.qr.snapshot(), "auth": app.yuanbao_status()})
                elif path == "/api/auth/yuanbao/qr/cancel":
                    app.qr.cancel()
                    self._send_json({"ok": True, "qr": app.qr.snapshot()})
                elif path == "/api/auth/yuanbao/cookie":
                    header = validate_cookie(str(body.get("cookie") or ""))
                    if body.get("remember", True):
                        save_cookie(header, app.cookie_path)
                        app.cookie_memory = None
                    else:
                        app.cookie_memory = header
                    self._send_json({"ok": True, "auth": app.yuanbao_status()})
                elif path == "/api/auth/yuanbao/clear":
                    app.qr.cancel()
                    app.clear_yuanbao_cookie()
                    self._send_json({"ok": True, "auth": app.yuanbao_status()})
                # 公众号后台登录与整号拉取
                elif path == "/api/auth/mp/qr/start":
                    app.mp_qr.start()
                    self._send_json({"ok": True, "qr": app.mp_qr.snapshot(), "auth": mp_auth_status()})
                elif path == "/api/auth/mp/qr/cancel":
                    app.mp_qr.cancel()
                    self._send_json({"ok": True, "qr": app.mp_qr.snapshot()})
                elif path == "/api/auth/mp/clear":
                    app.mp_qr.cancel()
                    clear_mp_auth()
                    self._send_json({"ok": True, "auth": mp_auth_status()})
                elif path == "/api/mp/identify":
                    self._handle_mp_identify(body)
                elif path == "/api/mp/articles":
                    biz = str(body.get("biz") or "").strip()
                    begin = int(body.get("begin") or 0)
                    count = int(body.get("count") or 10)
                    res = fetch_mp_articles(biz, begin=begin, count=count)
                    self._send_json({"ok": True, **res})
                # 剪贴板批量收集器
                elif path == "/api/clipboard/start":
                    auto_dl = body.get("auto_download")
                    st = app.clipboard.start(auto_download=auto_dl if auto_dl is not None else None)
                    self._send_json({"ok": True, **st})
                elif path == "/api/clipboard/stop":
                    st = app.clipboard.stop()
                    self._send_json({"ok": True, **st})
                elif path == "/api/clipboard/auto":
                    st = app.clipboard.set_auto_download(bool(body.get("enabled", False)))
                    self._send_json({"ok": True, **st})
                elif path == "/api/clipboard/ingest":
                    added = app.clipboard.ingest_text(str(body.get("text") or ""))
                    self._send_json({"ok": True, "added": len(added), **app.clipboard.status()})
                elif path == "/api/clipboard/remove":
                    st = app.clipboard.remove(str(body.get("url") or ""))
                    self._send_json({"ok": True, **st})
                elif path == "/api/clipboard/clear":
                    st = app.clipboard.clear()
                    self._send_json({"ok": True, **st})
                elif path == "/api/clipboard/download":
                    urls = [str(u).strip() for u in (body.get("urls") or []) if str(u).strip()]
                    if not urls:
                        raise SphError("请先勾选要下载的链接")
                    quality = str(body.get("quality") or app.get_config().get("quality", "h264"))
                    items = []
                    for u in urls:
                        meta = app.clipboard.get_item(u) or {}
                        items.append({
                            "task_type": "mp_article" if article(u) else "link",
                            "url": u,
                            "title": meta.get("title") or meta.get("snippet") or u,
                            "author": meta.get("author") or "",
                            "cover_url": meta.get("cover_url") or "",
                            "quality": quality,
                        })
                    created = app.tasks.enqueue(items)
                    app.clipboard.mark_enqueued(urls)
                    self._send_json({"ok": True, "count": len(created), "stats": app.tasks.stats()})
                else:
                    self.send_error(HTTPStatus.NOT_FOUND)
            except (LoginRequired, LoginExpired) as exc:
                self._send_json({"ok": False, "need_login": True, "error": str(exc)}, HTTPStatus.UNAUTHORIZED)
            except SphError as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc) or "服务处理失败"}, HTTPStatus.INTERNAL_SERVER_ERROR)

        def _handle_preview(self, body: dict):
            text = str(body.get("text") or "")
            quality = str(body.get("quality") or app.get_config().get("quality", "h264"))
            found = links(text)
            if not found:
                raise SphError("未识别到有效的视频号（weixin.qq.com/sph/...）或公众号（mp.weixin.qq.com/s/...）链接")
            results = []
            cookie = app.current_cookie()
            for url in found[:30]:
                if article(url):
                    try:
                        res = resolve_article(url)
                        results.append({
                            "ok": True,
                            "kind": "mp_album" if res.source == "mp_album" else "mp_article",
                            "url": url,
                            "title": res.title,
                            "author": res.author,
                            "cover_url": res.cover_url or "",
                            "images": res.images,
                            "image_count": len(res.images),
                        })
                    except SphError as exc:
                        results.append({"ok": False, "kind": "mp_article", "url": url, "error": str(exc)})
                else:
                    try:
                        res = resolve_link(url, cookie=cookie, quality=quality)
                        results.append({
                            "ok": True,
                            "kind": "sph_video" if res.video_url or not res.images else "sph_images",
                            "url": url,
                            "short_id": res.short_id,
                            "title": res.title,
                            "author": res.author,
                            "cover_url": res.cover_url or "",
                            "has_video": bool(res.video_url),
                            "video_codec": res.video_codec,
                            "images": res.images,
                            "image_count": len(res.images),
                            "duration": res.duration or 0,
                            "interactions": res.interactions,
                            "notice": res.notice,
                        })
                    except (LoginExpired, LoginRequired) as exc:
                        results.append({"ok": False, "kind": "sph_video", "url": url, "need_login": True, "error": str(exc)})
                    except SphError as exc:
                        results.append({"ok": False, "kind": "sph_video", "url": url, "error": str(exc)})
            self._send_json({"ok": True, "items": results})

        def _handle_mp_identify(self, body: dict):
            raw = str(body.get("text") or "").strip()
            if not raw:
                raise SphError("请粘贴一篇公众号文章链接，或输入公众号名称")
            found = links(raw)
            mp_urls = [u for u in found if article(u)]
            if mp_urls:
                info = identify_mp_from_url(mp_urls[0])
                biz = info.get("biz") or ""
                if not biz and info.get("nickname"):
                    cands = search_mp_accounts(info["nickname"], count=5)
                    if cands:
                        biz = cands[0]["biz"]
                        info["biz"] = biz
                        info["avatar"] = cands[0].get("avatar") or ""
                if not biz:
                    raise SphError("已识别文章但未取得公众号标识（biz），请尝试直接输入公众号名称搜索")
                page = fetch_mp_articles(biz, begin=0, count=10)
                self._send_json({"ok": True, "mode": "account", "account": info, "page": page})
                return
            candidates = search_mp_accounts(raw, count=8)
            if not candidates:
                raise SphError("未搜索到匹配的公众号，请换个关键词或直接粘贴一篇该公众号的文章链接")
            self._send_json({"ok": True, "mode": "candidates", "candidates": candidates})

        def _serve_img_proxy(self, url: str):
            try:
                p = urllib.parse.urlsplit(url)
                if p.scheme not in ("http", "https") or not any(p.netloc.lower().endswith(h) for h in _IMG_PROXY_HOSTS):
                    self.send_error(HTTPStatus.FORBIDDEN)
                    return
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": USER_AGENT, "Referer": "https://mp.weixin.qq.com/"},
                )
                with urllib.request.urlopen(req, timeout=15) as resp:
                    data = resp.read(10 * 1024 * 1024)
                    ctype = resp.headers.get("Content-Type") or "image/jpeg"
                self._send_bytes(data, ctype)
            except Exception:
                self.send_error(HTTPStatus.BAD_GATEWAY)

        def _serve_file(self, raw_rel: str):
            rel = urllib.parse.unquote(raw_rel)
            root = Path(app.get_config()["download_dir"]).expanduser().resolve()
            target = (root / rel).resolve()
            try:
                target.relative_to(root)
            except ValueError:
                self.send_error(HTTPStatus.FORBIDDEN)
                return
            if not target.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            ctype, _ = mimetypes.guess_type(target.name)
            ctype = ctype or "application/octet-stream"
            size = target.stat().st_size
            start, end, partial = 0, size - 1, False
            range_hdr = self.headers.get("Range")
            if range_hdr and size > 0:
                m = RANGE_RE.match(range_hdr.strip())
                if m:
                    s_str, e_str = m.groups()
                    if s_str:
                        start = int(s_str)
                        end = int(e_str) if e_str else size - 1
                    elif e_str:
                        start = max(0, size - int(e_str))
                    if start >= size or start > end:
                        self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.end_headers()
                        return
                    end = min(end, size - 1)
                    partial = True

            length = max(0, end - start + 1) if size else 0
            self.send_response(HTTPStatus.PARTIAL_CONTENT if partial else HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            with target.open("rb") as f:
                f.seek(start)
                left = length
                while left > 0:
                    chunk = f.read(min(65536, left))
                    if not chunk:
                        break
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        break
                    left -= len(chunk)

        def _same_origin(self) -> bool:
            host = self.headers.get("Host") or ""
            origin = self.headers.get("Origin")
            if origin and urllib.parse.urlsplit(origin).netloc != host:
                return False
            sec_fetch = self.headers.get("Sec-Fetch-Site")
            if sec_fetch and sec_fetch not in ("same-origin", "same-site", "none"):
                return False
            return True

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or "0")
            if length > 2 * 1024 * 1024:
                raise ValueError("too large")
            raw = self.rfile.read(length) if length else b"{}"
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("not dict")
            return data

        def _send_json(self, data: dict, status: HTTPStatus = HTTPStatus.OK):
            self._send_bytes(json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", status)

        def _send_bytes(self, payload: bytes, ctype: str, status: HTTPStatus = HTTPStatus.OK):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

    return Handler


def serve(app: App, port: int = 8765, host: str = "127.0.0.1") -> None:
    app.port = port
    atexit.register(app.shutdown)

    def _on_sig(signum, frame):
        app.shutdown()
        raise SystemExit(0)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _on_sig)
        except (ValueError, OSError):
            pass

    server = ThreadingHTTPServer((host, port), make_handler(app))
    print(f"微拾 {__version__} 已启动：http://{host}:{port}/", flush=True)
    print(f"保存目录：{app.get_config()['download_dir']}", flush=True)
    try:
        server.serve_forever()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        app.shutdown()
        server.server_close()
