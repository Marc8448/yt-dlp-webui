import base64
import time

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.jobs import JobManager
from app.main import create_app
from app.presets import PRESETS, build_args, build_ydl_opts


@pytest.fixture
def settings(tmp_path):
    return Settings(download_dir=tmp_path / "dl", config_dir=tmp_path / "cfg", max_concurrent=1,
                    retention_minutes=30, max_storage_gb=10)


def fake_runner(job, opts):
    """Pretend to download: fire the hooks yt-dlp would fire and write a file."""
    info = {"title": "Fake video", "thumbnail": "https://example.com/t.jpg"}
    for hook in opts["progress_hooks"]:
        hook({"status": "downloading", "downloaded_bytes": 50, "total_bytes": 100, "info_dict": info})
        hook({"status": "finished", "info_dict": info})
    target = opts["paths"]["home"] + "/Fake video [abc].mp4"
    with open(target, "wb") as fh:
        fh.write(b"x" * 10)
    for hook in opts["post_hooks"]:
        hook(target)
    return 0


def failing_runner(job, opts):
    raise RuntimeError("ERROR: [youtube] abc: Video unavailable")


def make_client(settings, runner=fake_runner):
    manager = JobManager(settings, runner=runner)
    return TestClient(create_app(settings, manager)), manager


def wait_for(client, job_id, statuses=("done", "error", "cancelled"), timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        job = next(j for j in client.get("/api/jobs").json() if j["id"] == job_id)
        if job["status"] in statuses:
            return job
        time.sleep(0.05)
    raise AssertionError(f"job did not finish: {job}")


def test_health_and_meta(settings):
    client, _ = make_client(settings)
    with client:
        assert client.get("/api/health").json() == {"status": "ok"}
        meta = client.get("/api/meta").json()
        assert {p["id"] for p in meta["presets"]} == set(PRESETS)
        assert meta["disk"]["free"] > 0
        assert "<title>" in client.get("/").text


def test_job_lifecycle_and_files(settings):
    client, _ = make_client(settings)
    with client:
        res = client.post("/api/jobs", json={"url": "https://www.youtube.com/watch?v=abc", "preset": "video-720"})
        assert res.status_code == 201
        job = wait_for(client, res.json()["id"])
        assert job["status"] == "done", job
        assert job["title"] == "Fake video"
        assert job["files"] == ["Fake video [abc].mp4"]

        files = client.get("/api/files").json()
        assert [f["path"] for f in files] == ["Fake video [abc].mp4"]
        dl = client.get("/api/files/download", params={"path": "Fake video [abc].mp4"})
        assert dl.status_code == 200 and dl.content == b"x" * 10
        assert "attachment" in dl.headers["content-disposition"]

        assert client.delete("/api/files", params={"path": "Fake video [abc].mp4"}).json() == {"ok": True}
        assert client.get("/api/files").json() == []
        assert client.post("/api/jobs/clear").json() == {"removed": 1}


def test_failed_job_and_retry(settings):
    client, manager = make_client(settings, runner=failing_runner)
    with client:
        job_id = client.post("/api/jobs", json={"url": "https://youtu.be/abc"}).json()["id"]
        job = wait_for(client, job_id)
        assert job["status"] == "error"
        assert job["error"] == "[youtube] abc: Video unavailable"
        manager._runner = fake_runner
        new = client.post(f"/api/jobs/{job_id}/retry").json()
        assert wait_for(client, new["id"])["status"] == "done"


def test_validation(settings):
    client, _ = make_client(settings)
    with client:
        assert client.post("/api/jobs", json={"url": "file:///etc/passwd"}).status_code == 422
        assert client.post("/api/jobs", json={"url": "https://x.y", "preset": "nope"}).status_code == 422
        assert client.get("/api/info", params={"url": "ftp://x"}).status_code == 400


@pytest.mark.parametrize("path", ["../cfg/jobs.json", "/etc/passwd", ".incomplete/x.part", "a/../../x"])
def test_path_traversal_blocked(settings, path):
    client, _ = make_client(settings)
    with client:
        assert client.get("/api/files/download", params={"path": path}).status_code in (400, 404)
        assert client.delete("/api/files", params={"path": path}).status_code in (400, 404)


def test_jobs_persist_and_running_becomes_interrupted(settings):
    client, manager = make_client(settings)
    with client:
        job_id = client.post("/api/jobs", json={"url": "https://youtu.be/abc"}).json()["id"]
        wait_for(client, job_id)
    # Simulate a crash while a job was running.
    manager.jobs[job_id].status = "running"
    manager.save()
    client2, _ = make_client(settings)
    with client2:
        job = client2.get("/api/jobs").json()[0]
        assert job["id"] == job_id and job["status"] == "interrupted"


def test_auth_mode_none_is_open(settings):
    client, _ = make_client(settings)
    with client:
        assert settings.mode == "none"
        assert client.get("/api/jobs").status_code == 200
        assert client.get("/api/me").json() == {"mode": "none", "authenticated": True, "user": "",
                                                "logout_url": ""}
        # no login page without password mode
        assert client.get("/login", follow_redirects=False).status_code == 303


def test_password_mode_login_page_session_and_logout(settings):
    settings.auth_username, settings.auth_password = "admin", "secret"
    client, _ = make_client(settings)
    with client:
        assert settings.mode == "password"  # chosen automatically when credentials are set
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/jobs").status_code == 401
        assert "WWW-Authenticate" not in client.get("/api/jobs").headers  # no browser popup
        res = client.get("/", follow_redirects=False)
        assert res.status_code == 303 and res.headers["location"] == "login"
        assert "Sign in" in client.get("/login").text
        assert client.get("/app.css").status_code == 200
        assert client.get("/api/me").json()["authenticated"] is False

        assert client.post("/api/login", json={"username": "admin", "password": "nope"}).status_code == 401
        res = client.post("/api/login", json={"username": "admin", "password": "secret"})
        assert res.status_code == 200
        assert "httponly" in res.headers["set-cookie"].lower()
        assert client.get("/api/jobs").status_code == 200
        assert client.get("/api/me").json() == {"mode": "password", "authenticated": True, "user": "admin",
                                                "logout_url": ""}
        assert client.get("/").status_code == 200

        client.post("/api/logout")
        assert client.get("/api/jobs").status_code == 401


def test_password_mode_basic_auth_still_works_for_scripts(settings):
    settings.auth_username, settings.auth_password = "admin", "secret"
    client, _ = make_client(settings)
    with client:
        token = base64.b64encode(b"admin:secret").decode()
        assert client.get("/api/jobs", headers={"Authorization": f"Basic {token}"}).status_code == 200
        bad = base64.b64encode(b"admin:wrong").decode()
        assert client.get("/api/jobs", headers={"Authorization": f"Basic {bad}"}).status_code == 401


def test_password_mode_rejects_forged_or_old_sessions(settings):
    settings.auth_username, settings.auth_password, settings.session_secret = "admin", "secret", "s1"
    client, _ = make_client(settings)
    with client:
        client.cookies.set("ytdlp_session", "YWRtaW4AOTk5OTk5OTk5OQ.deadbeef")
        assert client.get("/api/jobs").status_code == 401
        client.cookies.clear()
        client.post("/api/login", json={"username": "admin", "password": "secret"})
        cookie = client.cookies.get("ytdlp_session")
    # Same secret survives a restart, a changed password invalidates sessions.
    client2, _ = make_client(settings)
    with client2:
        client2.cookies.set("ytdlp_session", cookie)
        assert client2.get("/api/jobs").status_code == 200
    settings.auth_password = "new-password"
    client3, _ = make_client(settings)
    with client3:
        client3.cookies.set("ytdlp_session", cookie)
        assert client3.get("/api/jobs").status_code == 401


def test_password_mode_locks_out_after_many_failures(settings, monkeypatch):
    import asyncio as aio

    async def no_sleep(_):
        return None

    monkeypatch.setattr(aio, "sleep", no_sleep)
    settings.auth_username, settings.auth_password = "admin", "secret"
    client, _ = make_client(settings)
    with client:
        for _ in range(10):
            client.post("/api/login", json={"username": "admin", "password": "x"})
        res = client.post("/api/login", json={"username": "admin", "password": "secret"})
        assert res.status_code == 429


def test_proxy_mode_shows_user_and_logout_url(settings):
    settings.auth_mode = "proxy"
    client, _ = make_client(settings)
    with client:
        assert client.get("/api/jobs").status_code == 200
        me = client.get("/api/me", headers={"X-authentik-username": "marc"}).json()
        assert me == {"mode": "proxy", "authenticated": True, "user": "marc",
                      "logout_url": "/outpost.goauthentik.io/sign_out"}
    settings.logout_url = "https://sso.example.com/logout"
    settings.proxy_user_header = "Remote-User"
    client, _ = make_client(settings)
    with client:
        me = client.get("/api/me", headers={"Remote-User": "anna"}).json()
        assert me["user"] == "anna" and me["logout_url"] == "https://sso.example.com/logout"


def test_invalid_auth_config_fails_at_start(settings):
    settings.auth_mode = "password"
    with pytest.raises(ValueError):
        make_client(settings)
    settings.auth_mode = "magic"
    with pytest.raises(ValueError):
        make_client(settings)


def test_presets_build_valid_ytdlp_options(settings):
    for preset in PRESETS:
        opts = build_ydl_opts(settings, preset, playlist=False, subtitles=True)
        assert opts["noplaylist"] is True
        assert opts["paths"]["temp"].endswith(".incomplete")
    mp3 = build_ydl_opts(settings, "audio-mp3", playlist=True, subtitles=True)
    assert any(pp["key"] == "FFmpegExtractAudio" and pp["preferredcodec"] == "mp3" for pp in mp3["postprocessors"])
    assert mp3["ignoreerrors"]
    assert "--embed-subs" not in build_args(settings, "audio-mp3", False, True)


def test_playlist_template_puts_files_into_a_folder(settings):
    import yt_dlp

    entry = {"id": "abc", "title": "A/B: song", "ext": "mp3", "playlist_title": "My List",
             "playlist_index": 3}
    for playlist, expected in [(True, "My List/003 - A⧸B： song [abc].mp3"),
                               (False, "3 - A⧸B： song [abc].mp3")]:
        opts = build_ydl_opts(settings, "audio-mp3", playlist=playlist, subtitles=False)
        with yt_dlp.YoutubeDL(opts) as ydl:
            path = ydl.prepare_filename(entry)
        assert path == str(settings.download_dir / expected)


def test_retention_deletes_old_files_and_marks_job_expired(settings):
    client, manager = make_client(settings)
    with client:
        job_id = client.post("/api/jobs", json={"url": "https://youtu.be/abc"}).json()["id"]
        job = wait_for(client, job_id)
        assert job["available"] == ["Fake video [abc].mp4"] and not job["expired"]
        files = client.get("/api/files").json()
        assert files[0]["expires"] == pytest.approx(files[0]["modified"] + 30 * 60)

        # nothing is old enough yet
        assert manager.storage.cleanup() == 0
        # 31 minutes later the file is gone, including an empty playlist folder
        sub = settings.download_dir / "Some playlist"
        sub.mkdir()
        (sub / "01 - x.mp3").write_bytes(b"y")
        assert manager.storage.cleanup(now=time.time() + 31 * 60) == 2
        assert not sub.exists()
        assert client.get("/api/files").json() == []
        job = client.get("/api/jobs").json()[0]
        assert job["expired"] and job["available"] == []


def test_retention_disabled(settings):
    settings.retention_minutes = 0
    client, manager = make_client(settings)
    with client:
        (settings.download_dir / "keep.mp4").write_bytes(b"x")
        assert manager.storage.cleanup(now=time.time() + 10**9) == 0
        assert client.get("/api/files").json()[0]["expires"] is None


def test_storage_limit_blocks_new_jobs(settings):
    settings.max_storage_gb = 1 / 1024**2  # 1 KiB
    client, _ = make_client(settings)
    with client:
        (settings.download_dir / "big.mp4").write_bytes(b"x" * 8192)
        res = client.post("/api/jobs", json={"url": "https://youtu.be/abc"})
        assert res.status_code == 507
        assert "Storage limit" in res.json()["detail"]
        meta = client.get("/api/meta").json()
        assert meta["storage"]["limit"] == 1024 and meta["storage"]["used"] >= 8192
        assert meta["retention_minutes"] == 30


def test_storage_limit_stops_running_download(settings):
    settings.max_storage_gb = 1 / 1024**2  # 1 KiB

    def growing_runner(job, opts):
        big = settings.temp_dir / job.id / "part.mp4.part"
        big.parent.mkdir(parents=True, exist_ok=True)
        big.write_bytes(b"x" * 8192)
        manager.storage.invalidate()
        for hook in opts["progress_hooks"]:
            hook({"status": "downloading", "downloaded_bytes": 8192, "total_bytes": 10**6, "info_dict": {}})
        return 0

    client, manager = make_client(settings, runner=growing_runner)
    with client:
        job_id = client.post("/api/jobs", json={"url": "https://youtu.be/abc"}).json()["id"]
        job = wait_for(client, job_id)
        assert job["status"] == "error" and "Storage limit" in job["error"]
        assert not (settings.temp_dir / job_id).exists()  # partial download removed
