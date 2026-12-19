#!/bin/sh
# Container start: optionally update yt-dlp, fix volume ownership, drop root.
set -e

log() { echo "[entrypoint] $*"; }

if [ "$(id -u)" = "0" ]; then
  case "$(echo "${YTDLP_AUTO_UPDATE:-true}" | tr '[:upper:]' '[:lower:]')" in
    1|true|yes|on)
      log "updating yt-dlp (set YTDLP_AUTO_UPDATE=false to skip)…"
      if timeout 180 pip install -q --upgrade "yt-dlp[default,curl-cffi]"; then
        log "yt-dlp $(python -c 'from yt_dlp.version import __version__ as v; print(v)')"
      else
        log "update failed – continuing with the bundled version"
      fi
      ;;
  esac

  mkdir -p "$DOWNLOAD_DIR" "$CONFIG_DIR" "$DOWNLOAD_DIR/.incomplete" "$XDG_CACHE_HOME"
  # Only the top-level folders are chowned, existing files are left alone.
  chown "$PUID:$PGID" "$DOWNLOAD_DIR" "$CONFIG_DIR" "$DOWNLOAD_DIR/.incomplete"
  chown -R "$PUID:$PGID" "$XDG_CACHE_HOME"
  umask "$UMASK"
  log "starting as uid $PUID gid $PGID"
  exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups -- "$@"
fi

umask "${UMASK:-022}"
exec "$@"
