# syntax=docker/dockerfile:1
FROM denoland/deno:bin AS deno

FROM python:3.13-slim

LABEL org.opencontainers.image.title="yt-dlp-webui" \
      org.opencontainers.image.description="Self-hosted web UI for yt-dlp" \
      org.opencontainers.image.source="https://github.com/Marc8448/yt-dlp-webui"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PATH=/opt/venv/bin:$PATH \
    HOME=/tmp \
    XDG_CACHE_HOME=/config/.cache \
    DENO_DIR=/config/.cache/deno \
    DOWNLOAD_DIR=/downloads \
    CONFIG_DIR=/config \
    PORT=8080 \
    PUID=1000 \
    PGID=1000 \
    UMASK=022 \
    YTDLP_AUTO_UPDATE=true

# ffmpeg: merging/converting, deno: YouTube JS challenge solving, tini: proper signal handling
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates tini \
 && rm -rf /var/lib/apt/lists/*
COPY --from=deno /deno /usr/local/bin/deno

WORKDIR /app
COPY requirements.txt .
RUN python -m venv /opt/venv && pip install -r requirements.txt

COPY app ./app
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod 755 /entrypoint.sh

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/api/health' % os.environ.get('PORT','8080'), timeout=4)" || exit 1

ENTRYPOINT ["tini", "--", "/entrypoint.sh"]
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port \"$PORT\" --proxy-headers --forwarded-allow-ips '*' --no-access-log"]
