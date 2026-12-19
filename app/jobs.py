"""Download queue: runs yt-dlp jobs in worker threads and keeps their state."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yt_dlp
from yt_dlp.utils import DownloadCancelled

from .config import Settings
from .presets import build_ydl_opts
from .storage import Storage

log = logging.getLogger("yt-dlp-webui.jobs")

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
ACTIVE = {"queued", "running", "processing"}
FINISHED = {"done", "error", "cancelled", "interrupted"}


def clean(message: str) -> str:
    message = ANSI_RE.sub("", str(message)).strip()
    return message.removeprefix("ERROR: ").strip()


@dataclass
class Job:
    url: str
    preset: str
    playlist: bool = False
    subtitles: bool = False
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    status: str = "queued"
    title: str = ""
    thumbnail: str = ""
    created: float = field(default_factory=time.time)
    started: float | None = None
    finished: float | None = None
    progress: float = 0.0
    speed: float | None = None
    eta: int | None = None
    downloaded_bytes: int = 0
    total_bytes: int | None = None
    item_index: int | None = None
    item_count: int | None = None
    stage: str = ""
    files: list[str] = field(default_factory=list)
    error: str = ""
    warning: str = ""
    log: list[str] = field(default_factory=list)

    def public(self) -> dict[str, Any]:
        return asdict(self)


class Cancelled(DownloadCancelled):
    msg = "Cancelled by user"


class OutOfSpace(DownloadCancelled):
    msg = "Storage limit reached"


class _JobLogger:
    """Collects yt-dlp messages into the job instead of printing them."""

    def __init__(self, manager: JobManager, job: Job) -> None:
        self.manager = manager
        self.job = job
        self.lines: deque[str] = deque(maxlen=40)

    def _add(self, level: str, msg: str) -> None:
        msg = clean(msg)
        if not msg or msg.startswith("[download]") and "%" in msg:
            return
        self.lines.append(f"{level}: {msg}" if level != "info" else msg)
        self.job.log = list(self.lines)

    def debug(self, msg: str) -> None:
        # yt-dlp routes normal output through debug() with a "[debug] " prefix for real debug lines.
        if not msg.startswith("[debug] "):
            self._add("info", msg)

    def info(self, msg: str) -> None:
        self._add("info", msg)

    def warning(self, msg: str) -> None:
        self._add("warning", msg)

    def error(self, msg: str) -> None:
        self._add("error", msg)
        self.job.error = clean(msg)


class JobManager:
    def __init__(self, settings: Settings, runner: Callable[[Job, dict[str, Any]], int] | None = None,
                 storage: Storage | None = None) -> None:
        self.settings = settings
        self.storage = storage or Storage(settings)
        self.jobs: dict[str, Job] = {}
        self.lock = threading.RLock()
        self.cancel_flags: set[str] = set()
        self.executor = ThreadPoolExecutor(max_workers=settings.max_concurrent, thread_name_prefix="dl")
        self._runner = runner or self._run_ytdlp
        self._last_save = 0.0
        self._closing = False

    # ---------------------------------------------------------------- persistence
    def load(self) -> None:
        path = self.settings.jobs_file
        if not path.is_file():
            self._clean_temp(keep=set())
            return
        try:
            data = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("could not read %s: %s", path, exc)
            return
        known = set(Job.__dataclass_fields__)
        requeue = []
        for raw in data:
            job = Job(**{k: v for k, v in raw.items() if k in known})
            if job.status in {"running", "processing"}:
                job.status = "interrupted"
                job.error = "Interrupted by a restart – press retry to start again."
                job.finished = time.time()
            elif job.status == "queued":
                requeue.append(job)
            self.jobs[job.id] = job
        self._clean_temp(keep={job.id for job in requeue})
        for job in requeue:
            self.executor.submit(self._execute, job.id)

    def save(self, force: bool = True) -> None:
        now = time.monotonic()
        if not force and now - self._last_save < 2:
            return
        self._last_save = now
        with self.lock:
            data = [job.public() for job in self.jobs.values()]
        path = self.settings.jobs_file
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=1), "utf-8")
            tmp.replace(path)
        except OSError as exc:
            log.warning("could not save jobs: %s", exc)

    # ---------------------------------------------------------------- public API
    def all(self) -> list[dict[str, Any]]:
        with self.lock:
            jobs = sorted(self.jobs.values(), key=lambda j: j.created, reverse=True)
            out = [job.public() for job in jobs]
        root = self.settings.download_dir
        for data in out:
            # Files may have been removed by the retention cleaner or by hand.
            data["available"] = [f for f in data["files"] if (root / f).is_file()]
            data["expired"] = data["status"] == "done" and bool(data["files"]) and not data["available"]
        return out

    def get(self, job_id: str) -> Job | None:
        return self.jobs.get(job_id)

    def submit(self, job: Job) -> Job:
        with self.lock:
            self.jobs[job.id] = job
            self._trim()
        self.save()
        self.executor.submit(self._execute, job.id)
        return job

    def cancel(self, job_id: str) -> bool:
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job.status not in ACTIVE:
                return False
            self.cancel_flags.add(job_id)
            if job.status == "queued":
                self._finish(job, "cancelled")
        return True

    def retry(self, job_id: str) -> Job | None:
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job.status not in FINISHED:
                return None
            new = Job(url=job.url, preset=job.preset, playlist=job.playlist, subtitles=job.subtitles,
                      title=job.title, thumbnail=job.thumbnail)
            del self.jobs[job_id]
        return self.submit(new)

    def remove(self, job_id: str) -> bool:
        with self.lock:
            job = self.jobs.get(job_id)
            if not job or job.status in ACTIVE:
                return False
            del self.jobs[job_id]
        self.save()
        return True

    def clear_finished(self) -> int:
        with self.lock:
            ids = [jid for jid, job in self.jobs.items() if job.status in FINISHED]
            for jid in ids:
                del self.jobs[jid]
        self.save()
        return len(ids)

    def shutdown(self) -> None:
        self._closing = True
        with self.lock:
            for job in self.jobs.values():
                if job.status in {"running", "processing"}:
                    self.cancel_flags.add(job.id)
        self.executor.shutdown(wait=True, cancel_futures=True)
        with self.lock:
            for job in self.jobs.values():
                if job.status in {"running", "processing"}:
                    job.status = "interrupted"
        self.save()

    # ---------------------------------------------------------------- internals
    def _trim(self) -> None:
        finished = sorted((j for j in self.jobs.values() if j.status in FINISHED), key=lambda j: j.created)
        excess = len(self.jobs) - self.settings.history_limit
        for job in finished[: max(0, excess)]:
            del self.jobs[job.id]

    def _finish(self, job: Job, status: str) -> None:
        job.status = status
        job.finished = time.time()
        job.speed = None
        job.eta = None
        job.stage = ""
        if status == "done":
            job.progress = 100.0
        self.cancel_flags.discard(job.id)
        shutil.rmtree(self.settings.temp_dir / job.id, ignore_errors=True)
        self.save()

    def _execute(self, job_id: str) -> None:
        job = self.jobs.get(job_id)
        if not job or job.status != "queued":
            return
        if job_id in self.cancel_flags or self._closing:
            self._finish(job, "cancelled")
            return
        job.status = "running"
        job.started = time.time()
        job.error = ""
        self.save()
        try:
            opts = build_ydl_opts(self.settings, job.preset, job.playlist, job.subtitles)
            # Own temp folder per job: parallel jobs for the same video must not share partial files.
            opts["paths"]["temp"] = str(self.settings.temp_dir / job.id)
            opts.update(self._hooks(job))
            failed = self._runner(job, opts)
        except OutOfSpace:
            job.error = self.storage.full_message()
            self._finish(job, "error")
            return
        except DownloadCancelled:
            self._finish(job, "interrupted" if self._closing else "cancelled")
            return
        except Exception as exc:  # yt-dlp raises DownloadError and friends
            job.error = clean(str(exc)) or job.error or exc.__class__.__name__
            self._finish(job, "error")
            return
        if failed and not job.files:
            job.error = job.error or "Download failed"
            self._finish(job, "error")
            return
        if failed:
            job.warning = "Some items could not be downloaded" + (f": {job.error}" if job.error else "")
            job.error = ""
        self._finish(job, "done")

    def _run_ytdlp(self, job: Job, opts: dict[str, Any]) -> int:
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.download([job.url])

    def _hooks(self, job: Job) -> dict[str, Any]:

        def check_cancel() -> None:
            if job.id in self.cancel_flags:
                raise Cancelled()

        limit = self.settings.max_storage_bytes

        def check_space() -> None:
            if limit and self.storage.usage() >= limit:
                raise OutOfSpace()

        def progress(d: dict[str, Any]) -> None:
            check_cancel()
            check_space()
            info = d.get("info_dict") or {}
            self._update_meta(job, info)
            if d.get("status") == "downloading":
                job.status = "running"
                item = info.get("title") if job.item_count else ""
                job.stage = f"Downloading {item}" if item else "Downloading"
                done = d.get("downloaded_bytes") or 0
                total = d.get("total_bytes") or d.get("total_bytes_estimate")
                job.downloaded_bytes = int(done)
                job.total_bytes = int(total) if total else None
                if total:
                    job.progress = round(min(100.0, done * 100 / total), 1)
                elif d.get("fragment_count"):
                    job.progress = round((d.get("fragment_index") or 0) * 100 / d["fragment_count"], 1)
                job.speed = d.get("speed")
                job.eta = int(d["eta"]) if d.get("eta") is not None else None
                self.save(force=False)
            elif d.get("status") == "finished":
                job.progress = 100.0
                job.stage = "Processing"
                job.speed = None
                job.eta = None

        def postprocess(d: dict[str, Any]) -> None:
            check_cancel()
            if d.get("status") == "started":
                job.status = "processing"
                name = re.sub(r"^FFmpeg|PP$", "", d.get("postprocessor") or "")
                job.stage = f"Processing ({name})" if name else "Processing"

        def finished_file(path: str) -> None:
            try:
                os.utime(path)  # the retention countdown starts when the file is finished
            except OSError:
                pass
            self.storage.invalidate()
            try:
                rel = str(Path(path).resolve().relative_to(self.settings.download_dir.resolve()))
            except ValueError:
                rel = Path(path).name
            if rel not in job.files:
                job.files.append(rel)
            self.save()

        return {
            "progress_hooks": [progress],
            "postprocessor_hooks": [postprocess],
            "post_hooks": [finished_file],
            "logger": _JobLogger(self, job),
        }

    @staticmethod
    def _update_meta(job: Job, info: dict[str, Any]) -> None:
        if not info:
            return
        if info.get("playlist_title") or info.get("playlist"):
            job.title = job.title or info.get("playlist_title") or info.get("playlist") or ""
            job.item_index = info.get("playlist_autonumber") or info.get("playlist_index")
            job.item_count = info.get("n_entries") or info.get("playlist_count")
        elif info.get("title"):
            job.title = info["title"]
        if not job.thumbnail and info.get("thumbnail"):
            job.thumbnail = info["thumbnail"]

    def _clean_temp(self, keep: set[str]) -> None:
        """Remove leftover temp folders of jobs that will not run again."""
        temp = self.settings.temp_dir
        if not temp.is_dir():
            return
        for entry in temp.iterdir():
            if entry.name in keep:
                continue
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
