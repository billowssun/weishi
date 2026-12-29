"""跨平台剪贴板自动收集器（零证书、零代理、零管理员权限）。

开启监听后，用户在微信里浏览视频号或公众号时，只需点「复制链接」
（或将多条作品转发给文件传输助手后整段复制），软件自动识别、去重并收集，
可选直接进入后台并发下载队列。
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import threading
import time

from sphdl.collect import article, links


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


class ClipboardCollector:
    """后台剪贴板监听器，自动捕获并去重视频号与公众号分享链接。"""

    def __init__(self, on_auto_enqueue=None, reader=None):
        self.on_auto_enqueue = on_auto_enqueue
        self._reader = reader or read_clipboard_text
        self._lock = threading.Lock()
        self._running = False
        self._auto_download = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_hash = ""
        self._items: list[dict] = []
        self._seen: set[str] = set()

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
            # 记录启动瞬间剪贴板内容哈希，避免刚一开启就把旧内容误收进来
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
            self._seen.clear()
        return self.status()

    def remove(self, url: str) -> dict:
        with self._lock:
            self._items = [it for it in self._items if it["url"] != url]
            self._seen.discard(url)
        return self.status()

    def ingest_text(self, raw_text: str) -> list[dict]:
        """从任意文本中提取微信链接并加入收集列表（自动去重）。"""
        found = links(raw_text or "")
        if not found:
            return []
        now = int(time.time())
        added: list[dict] = []
        auto_dl = False
        with self._lock:
            auto_dl = self._auto_download
            for url in found:
                if url in self._seen:
                    continue
                self._seen.add(url)
                kind = "mp" if article(url) else "sph"
                entry = {
                    "url": url,
                    "kind": kind,
                    "snippet": _clean_snippet(raw_text, url),
                    "collected_at": now,
                    "enqueued": auto_dl,
                }
                self._items.insert(0, entry)
                added.append(entry)
            if len(self._items) > 500:
                removed = self._items[500:]
                self._items = self._items[:500]
                for r in removed:
                    self._seen.discard(r["url"])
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

    def status(self) -> dict:
        with self._lock:
            return {
                "running": self._running,
                "auto_download": self._auto_download,
                "count": len(self._items),
                "items": list(self._items),
            }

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
