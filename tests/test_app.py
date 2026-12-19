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
    return Settings(download_dir=tmp_path / "dl", config_dir=tmp_path / "cfg", max_concurrent=1)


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
