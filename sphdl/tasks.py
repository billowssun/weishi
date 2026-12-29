"""后台下载任务队列与本地素材库扫描器。"""

from __future__ import annotations

import json
import queue
import threading
import time
import uuid
from pathlib import Path

from sphdl.collect import article, resolve_article
from sphdl.download import save_media
from sphdl.resolve import resolve_link


class TaskManager:
    """并发后台下载队列，支持进度追踪、失败重试。"""

    def __init__(self, get_config, get_yuanbao_cookie):
        self.get_config = get_config
        self.get_yuanbao_cookie = get_yuanbao_cookie
        self._lock = threading.Lock()
        self._tasks: list[dict] = []
        self._by_id: dict[str, dict] = {}
        self._queue: queue.Queue[str] = queue.Queue()
        self._started = False

    def start_workers(self, count: int = 2) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
        for i in range(max(1, min(4, count))):
            t = threading.Thread(target=self._worker, name=f"weishi-dl-{i}", daemon=True)
            t.start()

    def enqueue(self, items: list[dict]) -> list[dict]:
        self.start_workers(int(self.get_config().get("concurrency", 2)))
        created = []
        with self._lock:
            for raw in items:
                tid = uuid.uuid4().hex[:12]
                kind = str(raw.get("task_type") or "link")
                title = str(raw.get("title") or raw.get("url") or "未命名任务").strip()[:120]
                task = {
                    "id": tid,
                    "task_type": kind,  # "link" | "mp_article"
                    "title": title,
                    "author": str(raw.get("author") or "").strip(),
                    "cover_url": str(raw.get("cover_url") or "").strip(),
                    "url": str(raw.get("url") or "").strip(),
                    "quality": str(raw.get("quality") or self.get_config().get("quality", "h264")),
                    "payload": dict(raw),
                    "status": "queued",  # queued | running | done | failed
                    "stage": "等待下载",
                    "progress": 0,
                    "done_bytes": 0,
                    "total_bytes": 0,
                    "directory": "",
                    "files": [],
                    "warnings": [],
                    "error": "",
                    "created_at": int(time.time()),
                    "finished_at": 0,
                }
                self._tasks.insert(0, task)
                self._by_id[tid] = task
                self._queue.put(tid)
                created.append(self._public(task))
            if len(self._tasks) > 300:
                removed = self._tasks[300:]
                self._tasks = self._tasks[:300]
                for r in removed:
                    self._by_id.pop(r["id"], None)
        return created

    def list_tasks(self) -> list[dict]:
        with self._lock:
            return [self._public(t) for t in self._tasks]

    def stats(self) -> dict:
        with self._lock:
            queued = sum(1 for t in self._tasks if t["status"] == "queued")
            running = sum(1 for t in self._tasks if t["status"] == "running")
            done = sum(1 for t in self._tasks if t["status"] == "done")
            failed = sum(1 for t in self._tasks if t["status"] == "failed")
            return {"total": len(self._tasks), "queued": queued, "running": running, "done": done, "failed": failed}

    def retry(self, task_id: str | None = None) -> int:
        count = 0
        with self._lock:
            targets = [self._by_id[task_id]] if (task_id and task_id in self._by_id) else [
                t for t in self._tasks if t["status"] == "failed"
            ]
            for task in targets:
                if task["status"] != "failed":
                    continue
                task["status"] = "queued"
                task["stage"] = "等待重试"
                task["progress"] = 0
                task["error"] = ""
                task["warnings"] = []
                self._queue.put(task["id"])
                count += 1
        return count

    def clear_finished(self) -> int:
        with self._lock:
            kept = [t for t in self._tasks if t["status"] in ("queued", "running")]
            removed = len(self._tasks) - len(kept)
            self._tasks = kept
            self._by_id = {t["id"]: t for t in kept}
            return removed

    @staticmethod
    def _public(t: dict) -> dict:
        return {k: v for k, v in t.items() if k != "payload"}

    def _update(self, tid: str, **fields) -> None:
        with self._lock:
            task = self._by_id.get(tid)
            if task:
                task.update(fields)

    def _worker(self) -> None:
        while True:
            tid = self._queue.get()
            try:
                with self._lock:
                    task = self._by_id.get(tid)
                    if not task or task["status"] != "queued":
                        continue
                    task["status"] = "running"
                    task["stage"] = "准备中"
                    payload = dict(task["payload"])
                    task_type = task["task_type"]
                    quality = task["quality"]
                self._run_task(tid, task_type, payload, quality)
            except Exception as exc:
                self._update(tid, status="failed", stage="失败", error=str(exc) or "下载失败", finished_at=int(time.time()))
            finally:
                self._queue.task_done()

    def _run_task(self, tid: str, task_type: str, payload: dict, quality: str) -> None:
        cfg = self.get_config()
        dest_root = Path(cfg["download_dir"]).expanduser()
        dest_root.mkdir(parents=True, exist_ok=True)
        min_img = int(cfg.get("min_image_bytes", 4096))

        def on_progress(label: str, done: int, total: int):
            pct = int(done * 100 / total) if total > 0 else 0
            self._update(tid, stage=f"下载{label}", done_bytes=done, total_bytes=total, progress=min(99, pct))

        url = str(payload.get("url") or "").strip()
        if task_type == "mp_article" or article(url):
            self._update(tid, stage="解析公众号文章")
            resolved = resolve_article(url)
            selected = payload.get("selected_images")
            if isinstance(selected, list) and selected:
                allowed = set(selected)
                filtered = [img for img in resolved.images if img in allowed]
                if filtered:
                    resolved.images = filtered
            if payload.get("author") and not resolved.author:
                resolved.author = str(payload["author"])
        else:
            self._update(tid, stage="解析视频号链接")
            resolved = resolve_link(url, cookie=self.get_yuanbao_cookie(), quality=quality)

        self._update(
            tid,
            title=resolved.title or resolved.short_id,
            author=resolved.author or "",
            cover_url=resolved.cover_url or "",
            stage="开始下载",
        )
        result = save_media(resolved, dest_root, on_progress=on_progress, min_image_bytes=min_img)

        self._update(
            tid,
            status="done",
            stage="已完成",
            progress=100,
            directory=result["directory"],
            files=result["files"],
            warnings=result.get("warnings") or [],
            finished_at=int(time.time()),
        )


def scan_library(dest_root: Path, limit: int = 300) -> list[dict]:
    """扫描本地保存目录，返回结构化素材库列表（按修改时间倒序）。"""
    root = dest_root.expanduser()
    if not root.exists():
        return []
    entries: list[dict] = []
    for meta_path in root.rglob("meta.json"):
        try:
            folder = meta_path.parent
            rel_folder = folder.relative_to(root).as_posix()
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if not isinstance(meta, dict):
                continue
        except (OSError, ValueError):
            continue

        video_rel = ""
        cover_rel = ""
        images_rel: list[str] = []
        total_bytes = 0

        for child in sorted(folder.rglob("*")):
            if not child.is_file() or child.name == "meta.json" or child.name.endswith(".part"):
                continue
            rel = child.relative_to(root).as_posix()
            size = child.stat().st_size
            total_bytes += size
            ext = child.suffix.lower()
            if ext in (".mp4", ".mov", ".m4v") and not video_rel:
                video_rel = rel
            elif child.stem == "cover" and ext in (".jpg", ".jpeg", ".png", ".webp"):
                cover_rel = rel
            elif ext in (".jpg", ".jpeg", ".png", ".gif", ".webp"):
                images_rel.append(rel)

        if not cover_rel and images_rel:
            cover_rel = images_rel[0]

        source = str(meta.get("source") or "")
        if video_rel:
            kind = "video"
        elif source == "mp_album":
            kind = "mp_album"
        elif source == "mp":
            kind = "mp_article"
        else:
            kind = "images"

        entries.append({
            "id": rel_folder,
            "title": str(meta.get("title") or folder.name),
            "author": str(meta.get("author") or "未分类"),
            "kind": kind,
            "source": source,
            "video_rel": video_rel,
            "cover_rel": cover_rel,
            "images_rel": images_rel,
            "image_count": len(images_rel),
            "total_bytes": total_bytes,
            "duration": meta.get("duration") or 0,
            "directory": str(folder),
            "mtime": int(meta_path.stat().st_mtime),
        })

    entries.sort(key=lambda x: x["mtime"], reverse=True)
    return entries[:limit]
