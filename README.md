# yt-dlp-webui

A small self-hosted web UI for [yt-dlp](https://github.com/yt-dlp/yt-dlp). One container holds
everything: the web app (FastAPI + plain HTML/JS), yt-dlp, ffmpeg and deno (needed by yt-dlp
for YouTube).

![yt-dlp WebUI: link preview, a running download, a finished one and the logout button](docs/screenshot.png)

## Features

- Downloads are temporary: deleted automatically after 30 min (configurable), with a
  countdown in the UI, and capped at 10 GB of disk (configurable)
- Paste a link → preview (title, thumbnail, length, playlist size) → download
- Presets: best video, 1080p / 720p / 480p MP4, MP3, M4A, original audio
- Metadata, chapters and thumbnail embedded; optional embedded subtitles
- Whole playlists (one folder per playlist, numbered files; broken items are skipped)
- Queue with a smoothly animated progress bar, speed and time left; cancel, retry;
  parallel downloads configurable
- One-click **Download** button on every finished job (playlists: *Show files*)
- File browser: open, download to your device, delete
- Light and dark theme (follows the system), works on phones, respects reduced-motion settings
- Downloads interrupted by a restart can be retried (history is kept while the container lives)
- yt-dlp updates itself on every container start, and the image is rebuilt weekly
- Runs as non-root user (`PUID`/`PGID`), healthcheck included
- Three login modes: open (no login), built-in login page with logout, or behind an SSO proxy
  (Authentik & co.) with the user name and a logout button in the UI

Works with most sites yt-dlp supports, not only YouTube. Sites that require browser
impersonation (curl-cffi) are not supported: curl-cffi is deliberately left out, because its
requests hang behind Docker's embedded DNS (it looks up DNS `HTTPS` records, which Docker's
resolver on user-defined networks does not answer).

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

GitHub Actions tests the code, smoke-tests the container and pushes
`ghcr.io/marc8448/yt-dlp-webui` on every push to `main`, on version tags and once a week (so a
fresh yt-dlp is baked in even without code changes). To use it instead of building locally, set
`IMAGE=ghcr.io/marc8448/yt-dlp-webui:latest` in `.env`, then:

```bash
docker compose pull && docker compose up -d
```

If the package is private, log in first with a classic token that has `read:packages`:
`echo "$TOKEN" | docker login ghcr.io -u Marc8448 --password-stdin`.

### Update

```bash
git pull && docker compose up -d --build   # yt-dlp itself also updates on every start
docker builder prune -f                    # optional: drop old build cache
```

Recreating the container clears all downloads and the history (unless volumes are mounted),
so update when nothing important is waiting to be downloaded.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `FILE_RETENTION_MINUTES` | `30` | Finished files are deleted after this time (`0` = never) |
| `MAX_STORAGE_GB` | `10` | Disk cap for downloads incl. partial files; new/running downloads stop when reached (`0` = no limit) |
| `PUID` / `PGID` | `1000` | User/group the app runs as and writes files with (add to `environment:` to change) |
| `TZ` | `Europe/Berlin` | Time zone |
| `MAX_CONCURRENT_DOWNLOADS` | `2` | Parallel downloads |
| `YTDLP_AUTO_UPDATE` | `true` | `pip install -U yt-dlp` on container start |
| `SUB_LANGS` | `en.*,de.*` | Subtitle languages for “Embed subtitles” |
| `AUTH_MODE` | auto | `none`, `password` or `proxy` – see [Login](#login) |
| `AUTH_USERNAME` / `AUTH_PASSWORD` | empty | Credentials for `password` mode |
| `SESSION_SECRET` | random per start | Signs login cookies; set it so logins survive restarts |
| `SESSION_DAYS` | `30` | How long a login stays valid |
| `PROXY_USER_HEADER` | `X-authentik-username` | Header with the user name in `proxy` mode |
| `LOGOUT_URL` | Authentik sign-out | Where the Logout button goes in `proxy` mode |
| `HISTORY_LIMIT` | `200` | Finished jobs kept in the history |
| `YTDLP_EXTRA_ARGS` | empty | Extra yt-dlp arguments for every download, e.g. `--limit-rate 5M` |
| `COOKIES_FILE` | `/config/cookies.txt` | Netscape cookie file, used automatically if present |

### YouTube “Sign in to confirm you're not a bot”

Export cookies for youtube.com from a logged-in browser (e.g. the “Get cookies.txt LOCALLY”
extension) and save them as `cookies.txt` in the config folder (needs the `/config` volume, see
`compose.yaml`). They are picked up on the next download, no restart needed. The footer shows
“cookies loaded” when the file is found.

## Layout on disk

```
/downloads/
  Title [id].mp4
  Playlist name/001 - Title [id].mp3     "Whole playlist" downloads
  .incomplete/<job-id>/…   partial files, hidden from the UI, removed after each job
/config/
  jobs.json                queue + history
  cookies.txt              optional
  .cache/                  yt-dlp / deno cache
```

## Login

Pick one with `AUTH_MODE` (in `.env`):

| Mode | What users see | Set |
|---|---|---|
| `none` | The page opens directly, no login, no logout button | nothing (default when no password is set) |
| `password` | A login page; a **Logout** button top right | `AUTH_USERNAME`, `AUTH_PASSWORD`, ideally `SESSION_SECRET` |
| `proxy` | The SSO login of your proxy; user name + **Logout** button in the UI | `AUTH_MODE=proxy`, optionally `LOGOUT_URL`, `PROXY_USER_HEADER` |

If `AUTH_MODE` is empty, the app uses `password` when both credentials are set and `none`
otherwise, so older configs keep working.

**password**: one shared account, stored only in your `.env`. Logins are kept in a signed,
HTTP-only cookie for `SESSION_DAYS`; changing the password logs everyone out. After 10 wrong
passwords from one IP, further attempts are blocked for 15 minutes. Scripts can still use HTTP
basic auth (`curl -u user:pass …`).

**proxy**: the app does no checking itself and trusts the proxy completely, so the container
port must only be reachable through the proxy (keep `ports:` commented out). Defaults fit
Authentik forward auth (header `X-authentik-username`, logout via
`/outpost.goauthentik.io/sign_out`). Other examples:

| Proxy | `PROXY_USER_HEADER` | `LOGOUT_URL` |
|---|---|---|
| Authentik (forward auth) | `X-authentik-username` | empty (default) |
| Authelia | `Remote-User` | `https://auth.example.com/logout` |
| oauth2-proxy | `X-Forwarded-User` | `/oauth2/sign_out` |

#### Example: behind Authentik with Nginx Proxy Manager

1. In Authentik create a **Proxy provider** in *Forward auth (single application)* mode with
   the external URL of the app (e.g. `https://yt.example.com`), an application for it, and bind
   a group to the application to decide who may use it. Add the provider to the embedded outpost.
2. In Nginx Proxy Manager forward the host to `http://yt-dlp-webui:8080` and paste Authentik's
   *nginx (Nginx Proxy Manager)* snippet into the host's *Advanced* tab. It must pass the user on
   with `proxy_set_header X-authentik-username $authentik_username;` (part of the snippet).
3. `.env`:

   ```bash
   AUTH_MODE=proxy
   ```

4. `docker compose up -d --build`. The UI now shows the Authentik user name and a Logout button
   that ends the Authentik session for this app.

For long downloads, adding `proxy_buffering off;` inside the snippet's `location /` block lets
nginx stream files straight to the browser instead of buffering them on its own disk.

**none**: anyone who can open the page can download and delete files. Only use it on a trusted
network or behind something else that restricts access.

## Security

There is no per-user separation: everyone who gets in shares the same queue and files. File
access through the UI/API is restricted to the download folder.

## API

Interactive docs at `/api/docs` (behind the same login as the UI). Main endpoints:

| Method | Path | |
|---|---|---|
| GET | `/api/health` | liveness (never requires auth) |
| GET | `/api/me` | login mode, current user, logout URL |
| POST | `/api/login` · `/api/logout` | `password` mode: `{"username", "password"}` → session cookie |
| GET | `/api/meta` | versions, presets, disk/storage usage, retention time |
| GET | `/api/info?url=…&playlist=false` | preview information |
| GET/POST | `/api/jobs` | list (incl. `available` files and `expired` flag) / create (`{"url", "preset", "playlist", "subtitles"}`; `507` when the storage limit is reached) |
| POST | `/api/jobs/{id}/cancel` · `/retry` | control a job |
| DELETE | `/api/jobs/{id}` | remove from history (files stay until they expire) |
| GET | `/api/files` | list downloaded files (incl. `expires` timestamp) |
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
  auth.py      login modes, session cookies, brute-force protection
  jobs.py      queue, worker threads, progress hooks, persistence
  storage.py   file listing, size limit, retention cleaner
  presets.py   download presets → yt-dlp options
  config.py    environment settings
  static/      web UI (no build step)
docker/entrypoint.sh   yt-dlp update, volume ownership, drop to PUID/PGID
tests/                 API tests with a fake downloader
docs/screenshot.png    README screenshot
```
