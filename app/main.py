"""FastAPI application: JSON API + static web UI."""

from __future__ import annotations

import asyncio
import logging
import shutil
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import yt_dlp
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from yt_dlp.version import __version__ as ytdlp_version

from . import __version__
from .auth import COOKIE, PUBLIC_PATHS, Auth
from .config import Settings
from .jobs import Job, JobManager, clean
from .presets import DEFAULT_PRESET, PRESETS, build_info_opts, preset_list
from .storage import StorageFull

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("yt-dlp-webui")

STATIC_DIR = Path(__file__).parent / "static"
INFO_TIMEOUT = 45


class LoginRequest(BaseModel):
    username: str = Field(max_length=200)
    password: str = Field(max_length=500)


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
    settings.validate()
    manager = manager or JobManager(settings)
    auth = Auth(settings)
    storage = manager.storage

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        for path in (settings.download_dir, settings.temp_dir, settings.config_dir):
            path.mkdir(parents=True, exist_ok=True)
        manager.load()
        storage.start()
        log.info("yt-dlp-webui %s (yt-dlp %s) – downloads: %s, parallel: %s, auth: %s",
                 __version__, ytdlp_version, settings.download_dir, settings.max_concurrent, settings.mode)
        if settings.mode == "password" and not settings.session_secret:
            log.info("SESSION_SECRET not set: logins are lost when the container restarts")
        if settings.mode == "proxy":
            log.warning("AUTH_MODE=proxy: the app trusts the reverse proxy completely – "
                        "never publish its port directly")
        log.info("retention: %s, storage limit: %s",
                 f"{settings.retention_minutes} min" if settings.retention_minutes else "off",
                 f"{settings.max_storage_gb:g} GB" if settings.max_storage_gb else "off")
        yield
        storage.stop()
        await asyncio.to_thread(manager.shutdown)

    app = FastAPI(title="yt-dlp-webui", version=__version__, lifespan=lifespan, docs_url="/api/docs",
                  redoc_url=None, openapi_url="/api/openapi.json")
    app.state.settings = settings
    app.state.manager = manager

    # ------------------------------------------------------------ auth
    @app.middleware("http")
    async def require_login(request: Request, call_next):
        path = request.url.path
        if settings.mode == "password" and path not in PUBLIC_PATHS and auth.user(request) is None:
            if path.startswith("/api/"):
                return JSONResponse({"detail": "Not logged in"}, status_code=401)
            return RedirectResponse("login", status_code=303)
        if settings.mode != "password" and path in {"/login", "/login.html"}:
            return RedirectResponse("./", status_code=303)
        return await call_next(request)

    @app.get("/api/me")
    def me(request: Request) -> dict[str, Any]:
        user = auth.user(request)
        return {
            "mode": settings.mode,
            "authenticated": user is not None,
            "user": user or "",
            "logout_url": settings.effective_logout_url if settings.mode == "proxy" else "",
        }

    @app.post("/api/login")
    async def login(req: LoginRequest, request: Request) -> Response:
        if settings.mode != "password":
            raise HTTPException(400, "Login is disabled (AUTH_MODE is not 'password')")
        client = request.client.host if request.client else "?"
        if auth.blocked(client):
            raise HTTPException(429, "Too many failed attempts – try again in 15 minutes")
        if not auth.check_password(req.username, req.password):
            auth.record_fail(client)
            await asyncio.sleep(1)  # slow down guessing
            raise HTTPException(401, "Wrong username or password")
        auth.reset_fails(client)
        res = JSONResponse({"ok": True})
        res.set_cookie(COOKIE, auth.make_token(req.username), max_age=settings.session_days * 86400,
                       httponly=True, samesite="lax", secure=request.url.scheme == "https", path="/")
        return res

    @app.post("/api/logout")
    def logout() -> Response:
        res = JSONResponse({"ok": True})
        res.delete_cookie(COOKIE, path="/")
        return res

    @app.get("/login", include_in_schema=False)
    def login_page() -> FileResponse:
        return FileResponse(STATIC_DIR / "login.html")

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
            "storage": {"used": storage.usage(max_age=0), "limit": settings.max_storage_bytes},
            "retention_minutes": settings.retention_minutes,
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
        try:
            storage.check_space()
        except StorageFull as exc:
            raise HTTPException(507, str(exc)) from None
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
        return storage.list_files()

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
        storage.remove_empty_parents(target)  # drop now-empty playlist folders
        storage.invalidate()
        return {"ok": True}

    @app.exception_handler(ValueError)
    async def value_error(_: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="ui")
    return app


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


app = create_app()
