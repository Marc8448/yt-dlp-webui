"""FastAPI application: JSON API + static web UI."""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import secrets
import shutil
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import yt_dlp
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from yt_dlp.version import __version__ as ytdlp_version

from . import __version__
from .config import Settings
from .jobs import Job, JobManager, clean
from .presets import DEFAULT_PRESET, PRESETS, build_info_opts, preset_list

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("yt-dlp-webui")

STATIC_DIR = Path(__file__).parent / "static"
HIDDEN_SUFFIXES = (".part", ".ytdl", ".tmp", ".temp")
INFO_TIMEOUT = 45


class JobRequest(BaseModel):
    url: str = Field(min_length=4, max_length=4096)
    preset: str = DEFAULT_PRESET
    playlist: bool = False
    subtitles: bool = False
    title: str = Field(default="", max_length=500)
    thumbnail: str = Field(default="", max_length=4096)

    @field_validator("url")
    @classmethod
    def _url(cls, value: str) -> str:
        value = value.strip()
        if not value.lower().startswith(("http://", "https://")):
            raise ValueError("URL must start with http:// or https://")
        return value

    @field_validator("preset")
    @classmethod
    def _preset(cls, value: str) -> str:
        if value not in PRESETS:
            raise ValueError(f"unknown preset '{value}'")
        return value


def create_app(settings: Settings | None = None, manager: JobManager | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    manager = manager or JobManager(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        for path in (settings.download_dir, settings.temp_dir, settings.config_dir):
            path.mkdir(parents=True, exist_ok=True)
        manager.load()
        log.info("yt-dlp-webui %s (yt-dlp %s) – downloads: %s, parallel: %s, auth: %s",
                 __version__, ytdlp_version, settings.download_dir, settings.max_concurrent,
                 "on" if settings.auth_enabled else "off")
        yield
        await asyncio.to_thread(manager.shutdown)

    app = FastAPI(title="yt-dlp-webui", version=__version__, lifespan=lifespan, docs_url="/api/docs",
                  redoc_url=None, openapi_url="/api/openapi.json")
    app.state.settings = settings
    app.state.manager = manager

    # ------------------------------------------------------------ optional basic auth
    @app.middleware("http")
    async def basic_auth(request: Request, call_next):
        if settings.auth_enabled and request.url.path != "/api/health":
            if not _auth_ok(request.headers.get("authorization", ""), settings):
                return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="yt-dlp-webui"'})
        return await call_next(request)

    # ------------------------------------------------------------ meta
    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/meta")
    def meta() -> dict[str, Any]:
        usage = shutil.disk_usage(settings.download_dir)
        return {
            "version": __version__,
            "ytdlp_version": ytdlp_version,
            "presets": preset_list(),
            "default_preset": DEFAULT_PRESET,
            "max_concurrent": settings.max_concurrent,
            "cookies": bool(settings.cookies_file and settings.cookies_file.is_file()),
            "disk": {"total": usage.total, "used": usage.used, "free": usage.free},
        }

    # ------------------------------------------------------------ info / preview
    @app.get("/api/info")
    async def info(url: str = Query(min_length=4, max_length=4096), playlist: bool = False) -> dict[str, Any]:
        url = url.strip()
        if not url.lower().startswith(("http://", "https://")):
            raise HTTPException(400, "URL must start with http:// or https://")
        try:
            data = await asyncio.wait_for(asyncio.to_thread(_extract_info, settings, url, playlist), INFO_TIMEOUT)
        except TimeoutError:
            raise HTTPException(504, "Timed out while reading the video information") from None
        except yt_dlp.utils.YoutubeDLError as exc:
            raise HTTPException(422, clean(str(exc)) or "Could not read this URL") from None
        return data

    # ------------------------------------------------------------ jobs
    @app.get("/api/jobs")
    def list_jobs() -> list[dict[str, Any]]:
        return manager.all()

    @app.post("/api/jobs", status_code=201)
    def create_job(req: JobRequest) -> dict[str, Any]:
        job = Job(url=req.url, preset=req.preset, playlist=req.playlist, subtitles=req.subtitles,
                  title=req.title.strip(), thumbnail=req.thumbnail.strip())
        return manager.submit(job).public()

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(job_id: str) -> dict[str, bool]:
        if not manager.cancel(job_id):
            raise HTTPException(409, "Job is not running")
        return {"ok": True}

    @app.post("/api/jobs/{job_id}/retry", status_code=201)
    def retry_job(job_id: str) -> dict[str, Any]:
        job = manager.retry(job_id)
        if not job:
            raise HTTPException(409, "Only finished jobs can be retried")
        return job.public()

    @app.delete("/api/jobs/{job_id}")
    def delete_job(job_id: str) -> dict[str, bool]:
        if not manager.remove(job_id):
            raise HTTPException(409, "Job not found or still active")
        return {"ok": True}

    @app.post("/api/jobs/clear")
    def clear_jobs() -> dict[str, int]:
        return {"removed": manager.clear_finished()}

    # ------------------------------------------------------------ files
    @app.get("/api/files")
    def list_files() -> list[dict[str, Any]]:
        return _list_files(settings.download_dir)

    @app.get("/api/files/download")
    def download_file(path: str, inline: bool = False) -> FileResponse:
        target = _safe_path(settings.download_dir, path)
        if not target.is_file():
            raise HTTPException(404, "File not found")
        disposition = "inline" if inline else "attachment"
        return FileResponse(target, filename=target.name, content_disposition_type=disposition)

    @app.delete("/api/files")
    def delete_file(path: str) -> dict[str, bool]:
        target = _safe_path(settings.download_dir, path)
        if not target.is_file():
            raise HTTPException(404, "File not found")
        target.unlink()
        root = settings.download_dir.resolve()
        parent = target.parent
        while parent != root and root in parent.parents:  # drop now-empty playlist folders
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
        return {"ok": True}

    @app.exception_handler(ValueError)
    async def value_error(_: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="ui")
    return app


def _auth_ok(header: str, settings: Settings) -> bool:
    scheme, _, encoded = header.partition(" ")
    if scheme.lower() != "basic" or not encoded:
        return False
    try:
        user, _, password = base64.b64decode(encoded).decode("utf-8").partition(":")
    except (binascii.Error, UnicodeDecodeError):
        return False
    return secrets.compare_digest(user, settings.auth_username) & secrets.compare_digest(
        password, settings.auth_password)


def _extract_info(settings: Settings, url: str, playlist: bool) -> dict[str, Any]:
    with yt_dlp.YoutubeDL(build_info_opts(settings, playlist)) as ydl:
        info = ydl.extract_info(url, download=False, process=True) or {}
    entries = info.get("entries")
    is_playlist = info.get("_type") == "playlist" or entries is not None
    thumbnail = info.get("thumbnail")
    if not thumbnail and info.get("thumbnails"):
        thumbnail = info["thumbnails"][-1].get("url")
    if not thumbnail and entries:
        first = next(iter(entries), None) or {}
        thumbs = first.get("thumbnails") or []
        thumbnail = first.get("thumbnail") or (thumbs[-1].get("url") if thumbs else None)
    return {
        "title": info.get("title") or info.get("id") or url,
        "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": info.get("duration"),
        "thumbnail": thumbnail or "",
        "webpage_url": info.get("webpage_url") or url,
        "extractor": info.get("extractor_key") or info.get("ie_key") or "",
        "is_playlist": is_playlist,
        "playlist_count": info.get("playlist_count") or (len(list(entries)) if entries is not None else None),
        "is_live": bool(info.get("is_live")),
    }


def _safe_path(root: Path, rel: str) -> Path:
    root = root.resolve()
    target = (root / rel).resolve()
    if target == root or root not in target.parents:
        raise HTTPException(400, "Invalid path")
    if any(part.startswith(".") for part in target.relative_to(root).parts):
        raise HTTPException(400, "Invalid path")
    return target


def _list_files(root: Path) -> list[dict[str, Any]]:
    root = root.resolve()
    files: list[dict[str, Any]] = []
    if not root.is_dir():
        return files
    for path in root.rglob("*"):
        rel = path.relative_to(root)
        if any(part.startswith(".") for part in rel.parts) or not path.is_file():
            continue
        if path.name.endswith(HIDDEN_SUFFIXES):
            continue
        stat = path.stat()
        files.append({"path": str(rel), "name": path.name, "folder": str(rel.parent) if rel.parent != Path(".") else "",
                      "size": stat.st_size, "modified": stat.st_mtime})
    files.sort(key=lambda f: f["modified"], reverse=True)
    return files[:5000]


app = create_app()
