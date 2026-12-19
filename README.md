# yt-dlp-webui

A small self-hosted web UI for [yt-dlp](https://github.com/yt-dlp/yt-dlp). One container holds
everything: the web app (FastAPI + plain HTML/JS), yt-dlp, ffmpeg and deno (needed by yt-dlp
for YouTube).

## Features

- Downloads are temporary: deleted automatically after 30 min (configurable), with a
  countdown in the UI, and capped at 10 GB of disk (configurable)
- Paste a link → preview (title, thumbnail, length, playlist size) → download
- Presets: best video, 1080p / 720p / 480p MP4, MP3, M4A, original audio
- Metadata, chapters and thumbnail embedded; optional embedded subtitles
- Whole playlists (one folder per playlist, numbered files; broken items are skipped)
- Queue with live progress, speed, ETA, cancel, retry; parallel downloads configurable
- File browser: open, download to your device, delete
- Downloads interrupted by a restart can be retried (history is kept while the container lives)
- yt-dlp updates itself on every container start, and the image is rebuilt weekly
- Runs as non-root user (`PUID`/`PGID`), healthcheck included
- Optional built-in basic auth (meant to sit behind a reverse proxy / SSO otherwise)

Works with every site yt-dlp supports, not only YouTube.

## Quick start

```bash
git clone https://github.com/Marc8448/yt-dlp-webui.git
cd yt-dlp-webui
cp .env.example .env          # optional, the defaults work
docker compose up -d --build
```

By default nothing is mounted: downloads and history live only inside the container and are
lost when it is recreated (e.g. on update). That is intended for temporary downloads. Add the
volumes shown in `compose.yaml` if you want to keep files on the host.

The compose file joins the external Docker network `proxy` (Nginx Proxy Manager forwards to
`http://yt-dlp-webui:8080`). For direct access without a proxy, uncomment the `ports:` block.

### Prebuilt image

GitHub Actions builds `ghcr.io/marc8448/yt-dlp-webui` on every push to `main`, on version
tags and once a week. The repository is private, so the image is too: to use it, set
`IMAGE=ghcr.io/marc8448/yt-dlp-webui:latest` in `.env` and log in once with a classic token
that has `read:packages`:

```bash
echo "$TOKEN" | docker login ghcr.io -u Marc8448 --password-stdin
docker compose pull && docker compose up -d
```

### Update

```bash
git pull && docker compose up -d --build   # yt-dlp itself also updates on every start
```

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `FILE_RETENTION_MINUTES` | `30` | Finished files are deleted after this time (`0` = never) |
| `MAX_STORAGE_GB` | `10` | Disk cap for downloads incl. partial files; new/running downloads stop when reached (`0` = no limit) |
| `PUID` / `PGID` | `1000` | User/group the app runs as and writes files with |
| `TZ` | `Europe/Berlin` | Time zone |
| `MAX_CONCURRENT_DOWNLOADS` | `2` | Parallel downloads |
| `YTDLP_AUTO_UPDATE` | `true` | `pip install -U yt-dlp` on container start |
| `SUB_LANGS` | `en.*,de.*` | Subtitle languages for “Embed subtitles” |
| `AUTH_USERNAME` / `AUTH_PASSWORD` | empty | Enables HTTP basic auth when both are set |
| `HISTORY_LIMIT` | `200` | Finished jobs kept in the history |
| `YTDLP_EXTRA_ARGS` | empty | Extra yt-dlp arguments for every download, e.g. `--limit-rate 5M` |
| `COOKIES_FILE` | `/config/cookies.txt` | Netscape cookie file, used automatically if present |

### YouTube “Sign in to confirm you're not a bot”

Export cookies for youtube.com from a logged-in browser (e.g. the “Get cookies.txt LOCALLY”
extension) and save them as `cookies.txt` in the config folder (needs the `/config` volume, see
`compose.yaml`). They are picked up on the next download, no restart needed. The footer shows “cookies loaded” when the file is found.

## Layout on disk

```
/downloads/
  Title [id].mp4
  Playlist name/01 - Title [id].mp3
  .incomplete/<job-id>/…   partial files, hidden from the UI, removed after each job
/config/
  jobs.json                queue + history
  cookies.txt              optional
  .cache/                  yt-dlp / deno cache
```

## Security

The app has no user management. Put it behind a reverse proxy with SSO (e.g. Authentik forward
auth) or set `AUTH_USERNAME`/`AUTH_PASSWORD`. Anyone with access can download to and delete
from the download folder (file access is restricted to that folder).

## API

Interactive docs at `/api/docs`. Main endpoints:

| Method | Path | |
|---|---|---|
| GET | `/api/health` | liveness (never requires auth) |
| GET | `/api/meta` | versions, presets, free disk space |
| GET | `/api/info?url=…&playlist=false` | preview information |
| GET/POST | `/api/jobs` | list / create (`{"url", "preset", "playlist", "subtitles"}`) |
| POST | `/api/jobs/{id}/cancel` · `/retry` | control a job |
| DELETE | `/api/jobs/{id}` | remove from history (files stay) |
| GET | `/api/files` | list downloaded files |
| GET | `/api/files/download?path=…` | fetch a file (`&inline=true` to open in the browser) |
| DELETE | `/api/files?path=…` | delete a file |

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
ruff check . && pytest -q
DOWNLOAD_DIR=./data/downloads CONFIG_DIR=./data/config uvicorn app.main:app --reload --port 8080
```

ffmpeg and deno must be on `PATH` for real downloads.

```
app/
  main.py      FastAPI app + API routes
  jobs.py      queue, worker threads, progress hooks, persistence
  storage.py   file listing, size limit, retention cleaner
  presets.py   download presets → yt-dlp options
  config.py    environment settings
  static/      web UI (no build step)
docker/entrypoint.sh   yt-dlp update, volume ownership, drop to PUID/PGID
tests/                 API tests with a fake downloader
```
