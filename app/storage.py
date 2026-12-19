"""Download folder: listing, size accounting and the retention cleaner."""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from .config import Settings

log = logging.getLogger("yt-dlp-webui.storage")

HIDDEN_SUFFIXES = (".part", ".ytdl", ".tmp", ".temp")


class StorageFull(Exception):
    pass


class Storage:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._usage_cache: tuple[float, int] = (0.0, 0)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---------------------------------------------------------------- listing
    def visible_files(self) -> list[Path]:
        root = self.settings.download_dir.resolve()
        if not root.is_dir():
            return []
        out = []
        for path in root.rglob("*"):
            rel = path.relative_to(root)
            if any(part.startswith(".") for part in rel.parts) or not path.is_file():
                continue
            if path.name.endswith(HIDDEN_SUFFIXES):
                continue
            out.append(path)
        return out

    def expires_at(self, mtime: float) -> float | None:
        if not self.settings.retention_minutes:
            return None
        return mtime + self.settings.retention_minutes * 60

    def list_files(self) -> list[dict[str, Any]]:
        root = self.settings.download_dir.resolve()
        files = []
        for path in self.visible_files():
            try:
                stat = path.stat()
            except OSError:
                continue
            rel = path.relative_to(root)
            files.append({
                "path": str(rel),
                "name": path.name,
                "folder": str(rel.parent) if rel.parent != Path(".") else "",
                "size": stat.st_size,
                "modified": stat.st_mtime,
                "expires": self.expires_at(stat.st_mtime),
            })
        files.sort(key=lambda f: f["modified"], reverse=True)
        return files[:5000]

    # ---------------------------------------------------------------- size limit
    def usage(self, max_age: float = 3.0) -> int:
        """Bytes used in the download folder, including partial downloads (cached briefly)."""
        checked, value = self._usage_cache
        now = time.monotonic()
        if now - checked < max_age:
            return value
        total = 0
        root = self.settings.download_dir
        if root.is_dir():
            for dirpath, _, names in os.walk(root):
                for name in names:
                    try:
                        total += os.lstat(os.path.join(dirpath, name)).st_blocks * 512
                    except OSError:
                        pass
        self._usage_cache = (now, total)
        return total

    def check_space(self) -> None:
        limit = self.settings.max_storage_bytes
        if limit and self.usage() >= limit:
            raise StorageFull(self.full_message())

    def full_message(self) -> str:
        msg = f"Storage limit of {self.settings.max_storage_gb:g} GB reached."
        if self.settings.retention_minutes:
            msg += f" Files are deleted {self.settings.retention_minutes} min after download – try again later."
        else:
            msg += " Delete some files first."
        return msg

    def invalidate(self) -> None:
        self._usage_cache = (0.0, 0)

    # ---------------------------------------------------------------- retention
    def cleanup(self, now: float | None = None) -> int:
        """Delete finished files older than the retention time. Returns the number deleted."""
        minutes = self.settings.retention_minutes
        if not minutes:
            return 0
        cutoff = (now or time.time()) - minutes * 60
        removed = 0
        for path in self.visible_files():
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
                    self.remove_empty_parents(path)
            except OSError as exc:
                log.warning("could not delete %s: %s", path, exc)
        if removed:
            log.info("retention: deleted %d file(s) older than %d min", removed, minutes)
            self.invalidate()
        return removed

    def remove_empty_parents(self, path: Path) -> None:
        root = self.settings.download_dir.resolve()
        parent = path.parent
        while parent != root and root in parent.parents:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent

    def start(self, interval: float = 60.0) -> None:
        if not self.settings.retention_minutes or self._thread:
            return

        def loop() -> None:
            while not self._stop.wait(interval):
                try:
                    self.cleanup()
                except Exception:  # never let the cleaner die
                    log.exception("retention cleanup failed")

        self.cleanup()
        self._thread = threading.Thread(target=loop, name="retention", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
