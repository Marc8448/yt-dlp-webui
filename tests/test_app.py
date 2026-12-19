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


def test_basic_auth(settings):
    settings.auth_username, settings.auth_password = "marc", "secret"
    client, _ = make_client(settings)
    with client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/jobs").status_code == 401
        token = base64.b64encode(b"marc:secret").decode()
        assert client.get("/api/jobs", headers={"Authorization": f"Basic {token}"}).status_code == 200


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
