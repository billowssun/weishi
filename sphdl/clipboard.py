"""跨平台剪贴板自动收集器（零证书、零代理、零管理员权限）。

开启监听后，用户在微信里浏览视频号或公众号时，只需点「复制链接」
（或将多条作品转发给文件传输助手后整段复制），软件自动识别、去重，
并在后台异步解析封面、标题、作者、时长/图片数与互动数据，让每条作品一目了然。
"""

from __future__ import annotations

import hashlib
import os
import queue
import re
import subprocess
import sys
import threading
import time

from sphdl.collect import article, links, resolve_article
from sphdl.resolve import resolve_link


def read_clipboard_text() -> str:
    """读取本机系统剪贴板文本（macOS / Windows / Linux 零第三方依赖）。"""
    try:
        if sys.platform == "darwin":
            res = subprocess.run(["pbpaste"], capture_output=True, text=True, timeout=2)
            return res.stdout if res.returncode == 0 else ""
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"],
                capture_output=True,
                text=True,
                timeout=3,
                creationflags=flags,
            )
            return res.stdout if res.returncode == 0 else ""
        for cmd in (["xclip", "-o", "-selection", "clipboard"], ["xsel", "-ob"], ["wl-paste"]):
            try:
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=2)
                if res.returncode == 0:
                    return res.stdout
            except FileNotFoundError:
                continue
    except Exception:
        pass
    return ""


def _clean_snippet(raw_text: str, url: str) -> str:
    text = re.sub(r"https?://\S+", "", raw_text or "")
    text = re.sub(r"\s+", " ", text).strip(" ·-—:：")
    if text:
        return text[:90]
    return "公众号文章 / 贴图" if article(url) else "视频号作品"


def _default_enricher(url: str, kind: str, get_cookie):
    """后台拉取作品的标题、作者、封面、时长/图片数与互动数据。"""
    if kind == "mp":
        res = resolve_article(url)
        return {
            "title": res.title or "",
            "author": res.author or "",
            "cover_url": res.cover_url or "",
            "media_type": "mp_album" if res.source == "mp_album" else "mp_article",
            "image_count": len(res.images),
            "duration": 0,
            "interactions": {},
            "create_time": "",
            "notice": "",
        }
    cookie = get_cookie() if get_cookie else None
    res = resolve_link(url, cookie=cookie, quality="h264")
    return {
        "title": res.title or "",
        "author": res.author or "",
        "cover_url": res.cover_url or "",
        "media_type": "sph_video" if (res.video_url or not res.images) else "sph_images",
        "image_count": len(res.images),
        "duration": res.duration or 0,
        "interactions": dict(res.interactions or {}),
        "create_time": res.create_time or "",
        "notice": res.notice or "",
    }


class ClipboardCollector:
    """后台剪贴板监听器，自动捕获、去重并异步补全作品元数据。"""

    def __init__(self, on_auto_enqueue=None, reader=None, get_cookie=None, enricher=None):
        self.on_auto_enqueue = on_auto_enqueue
        self._reader = reader or read_clipboard_text
        self._get_cookie = get_cookie
        self._enricher = enricher or _default_enricher
        self._lock = threading.Lock()
        self._running = False
        self._auto_download = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_hash = ""
        self._items: list[dict] = []
        self._by_url: dict[str, dict] = {}
        self._enrich_q: queue.Queue[tuple[str, str]] = queue.Queue()
        self._enrich_started = False

    def _ensure_enrich_worker(self) -> None:
        with self._lock:
            if self._enrich_started:
                return
            self._enrich_started = True
        for i in range(2):
            threading.Thread(target=self._enrich_loop, name=f"weishi-meta-{i}", daemon=True).start()

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running

    def start(self, auto_download: bool | None = None) -> dict:
        with self._lock:
            if auto_download is not None:
                self._auto_download = bool(auto_download)
            if self._running:
                return self.status()
            self._running = True
            self._stop_event.clear()
            initial = self._reader() or ""
            self._last_hash = hashlib.sha1(initial.encode("utf-8", "ignore")).hexdigest()
            self._thread = threading.Thread(target=self._loop, name="weishi-clip", daemon=True)
            self._thread.start()
        return self.status()

    def stop(self) -> dict:
        with self._lock:
            self._running = False
            self._stop_event.set()
        return self.status()

    def set_auto_download(self, enabled: bool) -> dict:
        with self._lock:
            self._auto_download = bool(enabled)
        return self.status()

    def clear(self) -> dict:
        with self._lock:
            self._items.clear()
            self._by_url.clear()
        return self.status()

    def remove(self, url: str) -> dict:
        with self._lock:
            self._items = [it for it in self._items if it["url"] != url]
            self._by_url.pop(url, None)
        return self.status()

    def ingest_text(self, raw_text: str) -> list[dict]:
        """从任意文本中提取微信链接并加入收集列表（自动去重 + 后台异步补全封面标题作者）。"""
        found = links(raw_text or "")
        if not found:
            return []
        self._ensure_enrich_worker()
        now = int(time.time())
        added: list[dict] = []
        auto_dl = False
        with self._lock:
            auto_dl = self._auto_download
            for url in found:
                if url in self._by_url:
                    continue
                kind = "mp" if article(url) else "sph"
                entry = {
                    "url": url,
                    "kind": kind,
                    "media_type": "mp_article" if kind == "mp" else "sph_video",
                    "snippet": _clean_snippet(raw_text, url),
                    "title": "",
                    "author": "",
                    "cover_url": "",
                    "duration": 0,
                    "image_count": 0,
                    "interactions": {},
                    "create_time": "",
                    "notice": "",
                    "meta_status": "loading",  # loading | ready | error
                    "meta_error": "",
                    "collected_at": now,
                    "enqueued": auto_dl,
                }
                self._items.insert(0, entry)
                self._by_url[url] = entry
                added.append(dict(entry))
                self._enrich_q.put((url, kind))
            if len(self._items) > 500:
                removed = self._items[500:]
                self._items = self._items[:500]
                for r in removed:
                    self._by_url.pop(r["url"], None)
        if added and auto_dl and self.on_auto_enqueue:
            try:
                self.on_auto_enqueue(added)
            except Exception:
                pass
        return added

    def mark_enqueued(self, urls: list[str]) -> None:
        target = set(urls)
        with self._lock:
            for it in self._items:
                if it["url"] in target:
                    it["enqueued"] = True

    def get_item(self, url: str) -> dict | None:
        with self._lock:
            it = self._by_url.get(url)
            return dict(it) if it else None

    def status(self) -> dict:
        with self._lock:
            return {
                "running": self._running,
                "auto_download": self._auto_download,
                "count": len(self._items),
                "items": [dict(it) for it in self._items],
            }

    def _enrich_loop(self) -> None:
        while True:
            url, kind = self._enrich_q.get()
            try:
                info = self._enricher(url, kind, self._get_cookie)
                with self._lock:
                    item = self._by_url.get(url)
                    if item and isinstance(info, dict):
                        item["title"] = str(info.get("title") or item["snippet"] or "")
                        item["author"] = str(info.get("author") or "")
                        item["cover_url"] = str(info.get("cover_url") or "")
                        item["media_type"] = str(info.get("media_type") or item["media_type"])
                        item["image_count"] = int(info.get("image_count") or 0)
                        item["duration"] = int(info.get("duration") or 0)
                        item["interactions"] = dict(info.get("interactions") or {})
                        item["create_time"] = str(info.get("create_time") or "")
                        item["notice"] = str(info.get("notice") or "")
                        item["meta_status"] = "ready"
                        item["meta_error"] = ""
            except Exception as exc:
                with self._lock:
                    item = self._by_url.get(url)
                    if item:
                        item["meta_status"] = "error"
                        item["meta_error"] = str(exc)[:100]
            finally:
                self._enrich_q.task_done()

    def _loop(self) -> None:
        while not self._stop_event.wait(0.8):
            try:
                text = self._reader() or ""
            except Exception:
                continue
            if not text.strip():
                continue
            digest = hashlib.sha1(text.encode("utf-8", "ignore")).hexdigest()
            with self._lock:
                if digest == self._last_hash:
                    continue
                self._last_hash = digest
            self.ingest_text(text)
