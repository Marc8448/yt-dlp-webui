"""Download presets and translation of a job into yt-dlp options."""

from __future__ import annotations

from typing import Any

import yt_dlp

from .config import Settings

# Each preset is a list of yt-dlp command line arguments. Using CLI syntax keeps
# presets readable and lets yt-dlp itself validate and expand them.
PRESETS: dict[str, dict[str, Any]] = {
    "video-best": {
        "label": "Video – best quality",
        "kind": "video",
        "args": ["-f", "bv*+ba/b", "--merge-output-format", "mp4/mkv"],
    },
    "video-1080": {
        "label": "Video – 1080p (MP4)",
        "kind": "video",
        "args": ["-f", "bv*+ba/b", "-S", "res:1080,vcodec:h264,acodec:m4a", "--merge-output-format", "mp4"],
    },
    "video-720": {
        "label": "Video – 720p (MP4)",
        "kind": "video",
        "args": ["-f", "bv*+ba/b", "-S", "res:720,vcodec:h264,acodec:m4a", "--merge-output-format", "mp4"],
    },
    "video-480": {
        "label": "Video – 480p (MP4, small)",
        "kind": "video",
        "args": ["-f", "bv*+ba/b", "-S", "res:480,vcodec:h264,acodec:m4a", "--merge-output-format", "mp4"],
    },
    "audio-mp3": {
        "label": "Audio – MP3",
        "kind": "audio",
        "args": ["-f", "ba/b", "-x", "--audio-format", "mp3", "--audio-quality", "0"],
    },
    "audio-m4a": {
        "label": "Audio – M4A (AAC)",
        "kind": "audio",
        "args": ["-f", "ba[ext=m4a]/ba/b", "-x", "--audio-format", "m4a"],
    },
    "audio-best": {
        "label": "Audio – original (Opus/AAC)",
        "kind": "audio",
        "args": ["-f", "ba/b", "-x"],
    },
}

DEFAULT_PRESET = "video-best"

# Single videos: "Title [id].ext".
# The folder separator must be literal template text: inside a field replacement
# (e.g. "%(playlist_title&{}/|)s") --windows-filenames turns "/" into "⧸".
OUTPUT_TEMPLATE = "%(playlist_index&{} - |)s%(title).150B [%(id)s].%(ext)s"
# "Whole playlist": "Playlist name/001 - Title [id].ext".
PLAYLIST_TEMPLATE = "%(playlist_title,playlist_id|Playlist)s/%(playlist_index|0)03d - %(title).150B [%(id)s].%(ext)s"


def common_args(settings: Settings) -> list[str]:
    args = [
        "--paths", f"home:{settings.download_dir}",
        "--paths", f"temp:{settings.temp_dir}",
        "--windows-filenames",
        "--no-mtime",
        "--concurrent-fragments", "4",
        "--retries", "5",
    ]
    if settings.cookies_file and settings.cookies_file.is_file():
        args += ["--cookies", str(settings.cookies_file)]
    args += settings.extra_args
    return args


def build_args(settings: Settings, preset: str, playlist: bool, subtitles: bool) -> list[str]:
    if preset not in PRESETS:
        raise ValueError(f"unknown preset: {preset}")
    spec = PRESETS[preset]
    args = common_args(settings) + list(spec["args"])
    template = PLAYLIST_TEMPLATE if playlist else OUTPUT_TEMPLATE
    args += ["-o", template, "--embed-metadata", "--embed-thumbnail", "--convert-thumbnails", "jpg"]
    if spec["kind"] == "video":
        args += ["--embed-chapters"]
        if subtitles:
            # --embed-subs alone downloads them temporarily; adding --write-subs would keep .vtt files around.
            args += ["--embed-subs", "--sub-langs", settings.sub_langs]
    if playlist:
        # One broken video must not abort a whole playlist.
        args += ["--yes-playlist", "--ignore-errors"]
    else:
        args += ["--no-playlist"]
    return args


def build_ydl_opts(settings: Settings, preset: str, playlist: bool, subtitles: bool) -> dict[str, Any]:
    opts = yt_dlp.parse_options(build_args(settings, preset, playlist, subtitles)).ydl_opts
    opts.update({"quiet": True, "noprogress": True, "color": {"stdout": "no_color", "stderr": "no_color"}})
    return opts


def build_info_opts(settings: Settings, playlist: bool) -> dict[str, Any]:
    args = common_args(settings) + ["--flat-playlist", "--skip-download"]
    args.append("--yes-playlist" if playlist else "--no-playlist")
    opts = yt_dlp.parse_options(args).ydl_opts
    opts.update({"quiet": True, "no_warnings": True, "noprogress": True,
                 "color": {"stdout": "no_color", "stderr": "no_color"}})
    return opts


def preset_list() -> list[dict[str, str]]:
    return [{"id": key, "label": value["label"], "kind": value["kind"]} for key, value in PRESETS.items()]
