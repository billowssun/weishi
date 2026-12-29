"""微拾 2.0 本地配置管理（保存目录、画质、代理端口、并发数与图片过滤）。"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

CONFIG_DIR = Path.home() / ".config" / "sph-dl"
CONFIG_PATH = CONFIG_DIR / "config.json"


def default_download_dir() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Movies" / "微拾下载"
    if os.name == "nt":
        return Path.home() / "Videos" / "微拾下载"
    return Path.cwd() / "downloads"


def _defaults(override_dir: Path | None = None) -> dict:
    return {
        "download_dir": str((override_dir or default_download_dir()).expanduser()),
        "quality": "h264",
        "proxy_port": 8899,
        "concurrency": 2,
        "min_image_bytes": 4096,
    }


def load_config(override_dir: Path | None = None) -> dict:
    data = _defaults(override_dir)
    if CONFIG_PATH.exists():
        try:
            saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                for key in ("download_dir", "quality", "proxy_port", "concurrency", "min_image_bytes"):
                    if key in saved and saved[key] not in (None, ""):
                        data[key] = saved[key]
        except (OSError, ValueError):
            pass
    if override_dir is not None and not CONFIG_PATH.exists():
        data["download_dir"] = str(override_dir.expanduser())
    data["quality"] = "h265" if str(data.get("quality")).lower() == "h265" else "h264"
    try:
        port = int(data.get("proxy_port", 8899))
        data["proxy_port"] = port if 1024 <= port <= 65535 else 8899
    except (TypeError, ValueError):
        data["proxy_port"] = 8899
    try:
        conc = int(data.get("concurrency", 2))
        data["concurrency"] = max(1, min(6, conc))
    except (TypeError, ValueError):
        data["concurrency"] = 2
    try:
        min_b = int(data.get("min_image_bytes", 4096))
        data["min_image_bytes"] = max(0, min(5_000_000, min_b))
    except (TypeError, ValueError):
        data["min_image_bytes"] = 4096
    return data


def save_config(updates: dict, current: dict | None = None) -> dict:
    merged = dict(current or load_config())
    for key in ("download_dir", "quality", "proxy_port", "concurrency", "min_image_bytes"):
        if key in updates and updates[key] is not None:
            merged[key] = updates[key]
    if "download_dir" in merged:
        p = Path(str(merged["download_dir"])).expanduser()
        p.mkdir(parents=True, exist_ok=True)
        merged["download_dir"] = str(p)
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return load_config()
