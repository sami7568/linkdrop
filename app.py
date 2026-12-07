#!/usr/bin/env python3
"""Linkdrop: paste a link, save the video or file onto this device."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path

try:
    import certifi
except ImportError:
    certifi = None
else:
    os.environ.setdefault("SSL_CERT_FILE", certifi.where())
    os.environ.setdefault("REQUESTS_CA_BUNDLE", certifi.where())

import uvicorn
import yt_dlp
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel

APP_DIR = Path(__file__).resolve().parent
BIN_DIR = APP_DIR / "bin"
DOWNLOAD_DIR = (
    Path(os.environ["LINKDROP_DIR"])
    if os.environ.get("LINKDROP_DIR")
    else Path.home() / "Downloads" / "Linkdrop"
)
INDEX = APP_DIR / "static" / "index.html"
PORT = 8787

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
ACTIVE = {"queued", "downloading", "processing"}
TERMINAL = {"done", "error", "cancelled"}
PRESETS = {"best", "1080", "720", "480", "audio"}
AUDIO_EXTS = {".m4a", ".mp3", ".opus", ".ogg", ".wav", ".aac", ".flac", ".webm"}
REJECT_TYPES = (
    "text/html",
    "application/xhtml",
    "text/css",
    "application/javascript",
    "text/javascript",
    "application/json",
    "application/xml",
    "text/xml",
)
PUBLIC_KEYS = (
    "id",
    "status",
    "progress",
    "downloaded",
    "total",
    "speed",
    "eta",
    "title",
    "filename",
    "error",
    "kind",
    "size",
)

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("linkdrop")

jobs: dict[str, dict] = {}
lock = threading.Lock()


class Cancelled(Exception):
    pass


class UrlIn(BaseModel):
    url: str


class DownloadIn(BaseModel):
    url: str
    kind: str = "video"
    preset: str = "best"


class RevealIn(BaseModel):
    name: str | None = None


def ffmpeg_location() -> str | None:
    bundled_ffmpeg = BIN_DIR / "ffmpeg"
    bundled_probe = BIN_DIR / "ffprobe"
    if bundled_ffmpeg.exists() and bundled_probe.exists():
        return str(BIN_DIR)
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if ffmpeg and ffprobe:
        return str(Path(ffmpeg).parent)
    try:
        import imageio_ffmpeg

        binary = Path(imageio_ffmpeg.get_ffmpeg_exe())
        if binary.exists():
            return str(binary)
    except Exception:
        return None
    return None


def can_merge() -> bool:
    location = ffmpeg_location()
    if not location:
        return False
    path = Path(location)
    binary = path if path.is_file() else path / "ffmpeg"
    return binary.is_file() and os.access(binary, os.X_OK)


def normalize_url(raw: str) -> str:
    if not raw or not raw.strip():
        raise HTTPException(400, "Paste a link first.")
    text = raw.strip()
    match = re.search(r"https?://\S+", text)
    if match:
        text = match.group(0)
    elif text.startswith("www."):
        text = "https://" + text
    text = text.rstrip(").,]>\"'")
    if len(text) > 4000:
        raise HTTPException(400, "That link is too long.")
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise HTTPException(400, "Paste a full link, starting with https://")
    if parsed.username or parsed.password:
        raise HTTPException(400, "Links with an embedded password aren't accepted.")
    return text


def host_of(url: str) -> str:
    host = urllib.parse.urlparse(url).hostname or ""
    return host.removeprefix("www.")


def clean_filename(name: str) -> str:
    name = Path(name).name.replace(":", " -")
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name)
    name = re.sub(r"\s+", " ", name).strip().strip(".")
    return name[:180] or "download"


BRACKET_NOISE = re.compile(
    r"""(?ix)
    \s*[\[(【]
    [^\]\)】]*
    \b(?:official(?:\s+music)?\s+video|official\s+audio|lyric\s+video|lyrics|visualizer|4k|hd|hq)\b
    [^\]\)】]*
    [\]\)】]
    """
)
TRAILING_NOISE = re.compile(
    r"(?i)(?:\s*[-|:])?\s*(?:official(?:\s+music)?\s+video|official\s+audio|lyric\s+video|visualizer)\s*$"
)


def media_author(info: dict) -> str | None:
    author = info.get("artist") or info.get("uploader") or info.get("channel") or ""
    author = re.sub(r"\s*-\s*Topic$", "", str(author)).strip()
    return author or None


def pretty_title(title: str, author: str | None = None) -> str:
    text = BRACKET_NOISE.sub("", title or "")
    text = TRAILING_NOISE.sub("", text)
    text = re.sub(r"\s+", " ", text).strip(" -|:")
    if author and author.casefold() not in text.casefold():
        text = f"{author} - {text}" if text else author
    return clean_filename(text)


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    for index in range(2, 1000):
        candidate = path.with_name(f"{stem} ({index}){suffix}")
        if not candidate.exists():
            return candidate
    raise RuntimeError("Could not find a free filename.")


def format_bytes(size: float | None) -> str | None:
    if not size:
        return None
    units = ["B", "KB", "MB", "GB", "TB"]
    value = float(size)
    index = 0
    while value >= 1024 and index < len(units) - 1:
        value /= 1024
        index += 1
    if index == 0:
        return f"{int(value)} {units[index]}"
    return f"{value:.1f} {units[index]}" if value < 10 else f"{value:.0f} {units[index]}"


def as_number(value):
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in {float("inf"), float("-inf")}:
        return None
    return number


def friendly_error(exc: BaseException) -> str:
    if isinstance(exc, Cancelled):
        return "Cancelled."
    text = re.sub(r"^ERROR:\s*", "", str(exc).strip())
    line = text.splitlines()[-1].strip() if text else ""
    lower = line.lower()
    full = text.lower()
    if "not a bot" in full or "sign in to confirm" in full:
        return "YouTube blocked this download and asked for a sign-in. The video is not private."
    if "unsupported url" in lower or "no video" in lower or "unable to extract" in lower:
        return "No video found at that link."
    if "private" in lower:
        return "This video is private or locked behind a login."
    if "drm" in lower or "protected" in lower:
        return "This video is protected and can't be saved."
    if "unavailable" in lower or "removed" in lower:
        return "This video isn't available any more."
    if "404" in lower or "not found" in lower:
        return "That link doesn't point to a file anymore."
    if any(word in lower for word in ("403", "forbidden", "401", "unauthorized")):
        return "The site refused this download."
    if "certificate" in lower or "ssl" in lower:
        return "Couldn't open a secure connection to that site."
    if "timed out" in lower or "timeout" in lower:
        return "The site took too long to respond."
    if "live" in lower and "stream" in lower:
        return "Live streams aren't supported."
    return line[:280] if line else "Download failed."


def content_length(headers) -> int | None:
    content_range = headers.get("Content-Range")
    if content_range and "/" in content_range:
        total = content_range.rsplit("/", 1)[-1].strip()
        if total.isdigit():
            return int(total)
    length = headers.get("Content-Length")
    if length and str(length).isdigit():
        return int(length)
    return None


def filename_from(headers, url: str) -> str:
    disposition = headers.get("Content-Disposition") or ""
    starred = re.search(r"filename\*=(?:UTF-8''|utf-8'')([^;]+)", disposition, re.I)
    if starred:
        return urllib.parse.unquote(starred.group(1).strip().strip('"'))
    plain = re.search(r'filename="?([^";]+)"?', disposition, re.I)
    if plain:
        return plain.group(1).strip()
    name = Path(urllib.parse.unquote(urllib.parse.urlparse(url).path)).name
    return name or "download"


def is_downloadable(content_type: str, filename: str) -> bool:
    content_type = (content_type or "").split(";")[0].strip().lower()
    if any(content_type.startswith(rejected) for rejected in REJECT_TYPES):
        return False
    if content_type == "application/octet-stream":
        return True
    if content_type:
        return True
    extension = Path(filename).suffix.lower()
    return extension not in {"", ".html", ".htm", ".php", ".asp", ".aspx", ".json"}


def probe(url: str) -> dict:
    headers = {"User-Agent": UA}
    last_error: Exception | None = None
    for method in ("HEAD", "GET"):
        request_headers = dict(headers)
        if method == "GET":
            request_headers["Range"] = "bytes=0-0"
        request = urllib.request.Request(url, headers=request_headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=25) as response:
                header_map = response.headers
                filename = filename_from(header_map, response.geturl())
                content_type = (header_map.get("Content-Type") or "").split(";")[0].strip().lower()
                if method == "GET":
                    response.read(1)
                return {
                    "filename": clean_filename(filename),
                    "content_type": content_type,
                    "size": content_length(header_map),
                    "downloadable": is_downloadable(content_type, filename),
                    "final_url": response.geturl(),
                }
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code in (401, 403):
                raise ValueError("The site refused this download.") from exc
            if exc.code == 404:
                raise ValueError("That link doesn't point to a file anymore.") from exc
            if method == "HEAD":
                continue
            raise ValueError(f"The site returned an error ({exc.code}).") from exc
        except urllib.error.URLError as exc:
            last_error = exc
            continue
    raise ValueError("Couldn't reach that link.") from last_error


def format_selector(preset: str, merge: bool) -> str:
    if preset == "audio":
        return "ba/b"
    if preset == "best":
        return "bv*+ba/b/ba" if merge else "b/ba/bv*"
    return (
        f"bv*[height<={preset}]+ba/b[height<={preset}]/b[height<={preset}]/ba"
        if merge
        else f"b[height<={preset}]/b/ba"
    )


def estimate_size(formats: list[dict], limit: int) -> int | None:
    videos = [
        item
        for item in formats
        if item.get("vcodec") not in (None, "none")
        and item.get("height")
        and item["height"] <= limit
    ]
    if not videos:
        audios = [
            item
            for item in formats
            if item.get("acodec") not in (None, "none") and item.get("vcodec") in (None, "none")
        ]
        if not audios:
            return None
        best_audio = max(audios, key=lambda item: item.get("abr") or item.get("tbr") or 0)
        return best_audio.get("filesize") or best_audio.get("filesize_approx")
    best_video = max(videos, key=lambda item: (item.get("height") or 0, item.get("tbr") or 0))
    size = best_video.get("filesize") or best_video.get("filesize_approx") or 0
    if best_video.get("acodec") in (None, "none"):
        audios = [
            item
            for item in formats
            if item.get("acodec") not in (None, "none") and item.get("vcodec") in (None, "none")
        ]
        if audios:
            best_audio = max(audios, key=lambda item: item.get("abr") or item.get("tbr") or 0)
            size += best_audio.get("filesize") or best_audio.get("filesize_approx") or 0
    return size or None


def build_presets(formats: list[dict], merge: bool) -> list[dict]:
    heights = sorted(
        {
            item.get("height")
            for item in formats
            if item.get("height") and item.get("vcodec") not in (None, "none")
        }
    )
    has_audio = any(item.get("acodec") not in (None, "none") for item in formats)
    max_height = heights[-1] if heights else 0
    detail = f"{max_height}p" if max_height else ("Highest" if merge else "Single file")
    best_size = format_bytes(estimate_size(formats, max_height or 10000))
    if best_size:
        detail = f"{detail} · {best_size}" if max_height else best_size
    presets = [{"id": "best", "label": "Best", "detail": detail}]
    for limit, label in ((1080, "1080p"), (720, "720p"), (480, "480p")):
        if max_height > limit and any(height <= limit for height in heights):
            presets.append(
                {
                    "id": str(limit),
                    "label": label,
                    "detail": format_bytes(estimate_size(formats, limit)) or "Smaller file",
                }
            )
    if has_audio:
        presets.append(
            {
                "id": "audio",
                "label": "Audio",
                "detail": "M4A" if merge else "Sound only",
            }
        )
    return presets


def looks_like_music(info: dict) -> bool:
    track = str(info.get("track") or "").strip()
    artist = str(info.get("artist") or info.get("album_artist") or "").strip()
    album = str(info.get("album") or "").strip()
    if track and (artist or album):
        return True
    categories = info.get("categories") or []
    return any(str(item).strip().lower() == "music" for item in categories)


def suggest_preset(info: dict, presets: list[dict]) -> dict | None:
    available = {item["id"] for item in presets}
    if looks_like_music(info) and "audio" in available:
        return {"id": "audio", "reason": "This looks like a song, so Audio is selected."}
    duration = as_number(info.get("duration"))
    if duration is None or duration <= 0:
        return None
    if duration <= 60 and "best" in available:
        return {"id": "best", "reason": "This is a short clip, so Best is selected."}
    if duration >= 20 * 60 and "1080" in available:
        return {"id": "1080", "reason": "This is a long video, so 1080p is selected."}
    return None


def best_thumbnail(info: dict) -> str | None:
    thumbs = [item for item in (info.get("thumbnails") or []) if item.get("url")]
    # YouTube's maxres URL, and tiny frames, are often a gray placeholder.
    usable = [
        item
        for item in thumbs
        if "maxresdefault" not in item["url"] and (item.get("width") or 0) >= 320
    ]
    pool = usable or [item for item in thumbs if "maxresdefault" not in item["url"]] or thumbs
    if pool:
        ordered = sorted(pool, key=lambda item: (item.get("preference") or 0, item.get("width") or 0))
        return ordered[-1]["url"]
    return info.get("thumbnail")


def looks_like_media(info: dict) -> bool:
    if info.get("_type") == "playlist":
        return False
    formats = info.get("formats") or []
    if any(item.get("vcodec") not in (None, "none") or item.get("acodec") not in (None, "none") for item in formats):
        return True
    extension = (info.get("ext") or "").lower()
    return extension not in {"", "html", "unknown", "mhtml"}


def base_ydl_options() -> dict:
    options = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "retries": 2,
    }
    location = ffmpeg_location()
    if location:
        options["ffmpeg_location"] = location
    proxy = os.environ.get("LINKDROP_PROXY")
    if proxy:
        options["proxy"] = proxy
    return options


def inspect_video(url: str) -> dict:
    options = base_ydl_options()
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=False)
    if not info:
        raise ValueError("No video found at that link.")
    if info.get("_type") == "playlist":
        raise ValueError("Paste a link to a single video. Whole playlists aren't downloaded.")
    if info.get("is_live"):
        raise ValueError("Live streams aren't supported.")
    if not looks_like_media(info):
        raise ValueError("No video found at that link.")
    formats = info.get("formats") or []
    presets = build_presets(formats, can_merge())
    return {
        "kind": "video",
        "title": info.get("title") or "Video",
        "site": info.get("extractor_key") or host_of(url),
        "author": info.get("uploader") or info.get("channel") or info.get("artist"),
        "thumbnail": best_thumbnail(info),
        "duration": info.get("duration"),
        "size": info.get("filesize") or info.get("filesize_approx"),
        "presets": presets,
        "suggestion": suggest_preset(info, presets),
    }


def inspect_file(url: str) -> dict:
    info = probe(url)
    if not info["downloadable"]:
        raise ValueError("No video found at that link.")
    content_type = info["content_type"] or ""
    return {
        "kind": "file",
        "title": info["filename"],
        "site": host_of(info["final_url"]),
        "author": None,
        "thumbnail": info["final_url"] if content_type.startswith("image/") else None,
        "duration": None,
        "size": info["size"],
        "presets": [],
        "suggestion": None,
    }


def inspect_url(url: str) -> dict:
    try:
        return inspect_video(url)
    except ValueError:
        raise
    except Exception as video_error:
        log.info("Video lookup failed: %s", video_error)
        fallback = video_error
    try:
        return inspect_file(url)
    except ValueError as file_error:
        message = friendly_error(fallback)
        if message == "No video found at that link.":
            raise ValueError(str(file_error)) from file_error
        raise ValueError(message) from fallback
    except Exception as file_error:
        raise ValueError(friendly_error(fallback) or friendly_error(file_error)) from file_error


def update_job(job: dict, **fields) -> None:
    with lock:
        job.update(fields)


def make_hook(job: dict):
    def hook(event: dict) -> None:
        if job.get("cancel"):
            raise Cancelled()
        status = event.get("status")
        if status == "downloading":
            downloaded = event.get("downloaded_bytes") or 0
            total = event.get("total_bytes") or event.get("total_bytes_estimate")
            progress = round(downloaded * 100 / total, 1) if total else None
            update_job(
                job,
                status="downloading",
                downloaded=downloaded,
                total=total,
                progress=progress,
                speed=as_number(event.get("speed")),
                eta=as_number(event.get("eta")),
            )
        elif status == "finished":
            update_job(job, status="processing", progress=100, speed=None, eta=None)

    return hook


def make_pp_hook(job: dict):
    def hook(event: dict) -> None:
        if job.get("cancel"):
            raise Cancelled()
        if event.get("status") in {"started", "processing", "finished"}:
            update_job(job, status="processing", progress=100)

    return hook


def cleanup_prefixed(job_id: str, keep: Path | None = None) -> None:
    keep_resolved = keep.resolve() if keep and keep.exists() else None
    for path in DOWNLOAD_DIR.glob(f"{job_id}---*"):
        if keep_resolved and path.exists() and path.resolve() == keep_resolved:
            continue
        path.unlink(missing_ok=True)


def pick_file(job_id: str, info: dict, preset: str) -> Path:
    prefix = f"{job_id}---"
    candidates: list[Path] = []
    for item in info.get("requested_downloads") or []:
        filepath = item.get("filepath") or item.get("_filename")
        if filepath:
            candidates.append(Path(filepath))
    candidates.extend(DOWNLOAD_DIR.glob(f"{prefix}*"))
    existing: list[Path] = []
    seen: set[Path] = set()
    for path in candidates:
        if not path.exists() or not path.is_file():
            continue
        if ".part" in path.name or path.name.endswith(".ytdl"):
            continue
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        existing.append(path)
    if not existing:
        raise RuntimeError("The download finished, but the file could not be found.")
    if preset == "audio":
        audio = [path for path in existing if path.suffix.lower() in AUDIO_EXTS]
        chosen = max(audio or existing, key=lambda path: path.stat().st_size)
    else:
        chosen = max(existing, key=lambda path: path.stat().st_size)
    nice = chosen.name[len(prefix):] if chosen.name.startswith(prefix) else chosen.name
    stem = pretty_title(info.get("title") or Path(nice).stem, media_author(info))
    target = unique_path(DOWNLOAD_DIR / f"{stem}{chosen.suffix}")
    if chosen.resolve() != target.resolve():
        chosen.rename(target)
    cleanup_prefixed(job_id, keep=target)
    return target


def run_video(job: dict, url: str, preset: str) -> Path:
    merge = can_merge()
    options = base_ydl_options()
    options.update(
        {
            "format": format_selector(preset, merge),
            "outtmpl": str(DOWNLOAD_DIR / f"{job['id']}---%(title).160B.%(ext)s"),
            "continuedl": True,
            "retries": 5,
            "fragment_retries": 5,
            "concurrent_fragment_downloads": 4,
            "noprogress": True,
            "progress_hooks": [make_hook(job)],
            "postprocessor_hooks": [make_pp_hook(job)],
            "paths": {"home": str(DOWNLOAD_DIR), "temp": str(DOWNLOAD_DIR)},
        }
    )
    if merge and preset != "audio":
        options["merge_output_format"] = "mp4"
    if merge and preset == "audio":
        options["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "m4a",
                "preferredquality": "192",
            }
        ]
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=True)
    if not info:
        raise RuntimeError("No video found at that link.")
    return pick_file(job["id"], info, preset)


def run_file(job: dict, url: str) -> Path:
    request = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        response = urllib.request.urlopen(request, timeout=60)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(friendly_error(exc)) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError("Couldn't reach that link.") from exc
    with response:
        content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        filename = clean_filename(filename_from(response.headers, response.geturl()))
        if not is_downloadable(content_type, filename):
            raise RuntimeError("That page isn't a direct file.")
        total = content_length(response.headers)
        target = unique_path(DOWNLOAD_DIR / filename)
        partial = target.with_name(target.name + ".part")
        job["partial"] = str(partial)
        downloaded = 0
        started = time.monotonic()
        with partial.open("wb") as handle:
            while True:
                if job.get("cancel"):
                    raise Cancelled()
                chunk = response.read(256 * 1024)
                if not chunk:
                    break
                handle.write(chunk)
                downloaded += len(chunk)
                elapsed = time.monotonic() - started
                speed = downloaded / elapsed if elapsed else None
                eta = (total - downloaded) / speed if speed and total else None
                progress = round(downloaded * 100 / total, 1) if total else None
                update_job(
                    job,
                    status="downloading",
                    downloaded=downloaded,
                    total=total,
                    progress=progress,
                    speed=speed,
                    eta=eta,
                    title=filename,
                )
        partial.rename(target)
        job["partial"] = None
        return target


def worker(job: dict, url: str, kind: str, preset: str) -> None:
    try:
        update_job(job, status="downloading")
        path = run_file(job, url) if kind == "file" else run_video(job, url, preset)
        update_job(
            job,
            status="done",
            progress=100,
            filename=path.name,
            size=path.stat().st_size,
            title=path.stem,
            error=None,
            speed=None,
            eta=None,
        )
        log.info("Saved %s", path.name)
    except Exception as exc:
        partial = job.get("partial")
        if partial:
            Path(partial).unlink(missing_ok=True)
        cleanup_prefixed(job["id"])
        cancelled = job.get("cancel") or isinstance(exc, Cancelled) or "cancelled" in str(exc).lower()
        if cancelled:
            update_job(job, status="cancelled", error="Cancelled.", speed=None, eta=None)
            log.info("Cancelled %s", job["id"])
        else:
            log.exception("Download failed")
            update_job(job, status="error", error=friendly_error(exc), speed=None, eta=None)


def public_job(job: dict) -> dict:
    with lock:
        snapshot = {key: job.get(key) for key in PUBLIC_KEYS}
    for key in ("progress", "downloaded", "total", "speed", "eta", "size"):
        snapshot[key] = as_number(snapshot.get(key))
    return snapshot


def trim_jobs() -> None:
    if len(jobs) <= 40:
        return
    finished = [job for job in jobs.values() if job["status"] in TERMINAL]
    finished.sort(key=lambda job: job.get("created") or 0)
    while len(jobs) > 40 and finished:
        jobs.pop(finished.pop(0)["id"], None)


SESSION_COOKIE = "linkdrop_sid"
session_lock = threading.Lock()


def saves_on_this_mac() -> bool:
    return sys.platform == "darwin" and not os.environ.get("LINKDROP_DIR")


def read_sessions() -> dict[str, list[str]]:
    try:
        data = json.loads((DOWNLOAD_DIR / "sessions.json").read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    clean: dict[str, list[str]] = {}
    for key, names in data.items():
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{32}", key):
            continue
        if not isinstance(names, list):
            continue
        clean[key] = [name for name in names if isinstance(name, str)][:100]
    return clean


def write_sessions(data: dict[str, list[str]]) -> None:
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    path = DOWNLOAD_DIR / "sessions.json"
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(data))
    temporary.replace(path)


def remember_file(sid: str, filename: str) -> None:
    if not filename:
        return
    with session_lock:
        data = read_sessions()
        names = [name for name in data.get(sid, []) if name != filename]
        names.insert(0, filename)
        data[sid] = names[:100]
        write_sessions(data)


def files_for(sid: str) -> set[str]:
    with session_lock:
        return set(read_sessions().get(sid, []))


def browser_session(request: Request, response: Response) -> str:
    sid = request.cookies.get(SESSION_COOKIE, "")
    if not re.fullmatch(r"[0-9a-f]{32}", sid or ""):
        sid = uuid.uuid4().hex
        forwarded = (request.headers.get("x-forwarded-proto") or request.url.scheme).split(",")[0].strip()
        response.set_cookie(
            SESSION_COOKIE,
            sid,
            max_age=60 * 60 * 24 * 400,
            httponly=True,
            samesite="lax",
            secure=forwarded == "https",
            path="/",
        )
    return sid


@asynccontextmanager
async def lifespan(_app: FastAPI):
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    if os.environ.get("LINKDROP_NO_BROWSER") != "1":
        asyncio.get_running_loop().call_later(
            0.6, lambda: webbrowser.open(f"http://127.0.0.1:{PORT}")
        )
    yield


app = FastAPI(lifespan=lifespan)


@app.get("/")
def index():
    return FileResponse(INDEX, headers={"Cache-Control": "no-store"})


@app.get("/api/status")
def status():
    return {
        "ffmpeg": can_merge(),
        "download_dir": str(DOWNLOAD_DIR),
        "reveal": saves_on_this_mac(),
    }


@app.post("/api/inspect")
async def inspect(body: UrlIn):
    url = normalize_url(body.url)
    try:
        result = await asyncio.wait_for(asyncio.to_thread(inspect_url, url), timeout=90)
    except asyncio.TimeoutError as exc:
        raise HTTPException(504, "This link took too long to read.") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        log.exception("Inspect failed")
        raise HTTPException(400, friendly_error(exc)) from exc
    result["url"] = url
    return result


@app.post("/api/download")
def download(body: DownloadIn):
    url = normalize_url(body.url)
    kind = body.kind if body.kind in {"video", "file"} else "video"
    preset = body.preset if body.preset in PRESETS else "best"
    with lock:
        job_id = uuid.uuid4().hex
        job = {
            "id": job_id,
            "status": "queued",
            "progress": None,
            "downloaded": 0,
            "total": None,
            "speed": None,
            "eta": None,
            "title": None,
            "filename": None,
            "error": None,
            "kind": kind,
            "size": None,
            "cancel": False,
            "partial": None,
            "created": time.time(),
        }
        jobs[job_id] = job
        trim_jobs()
    threading.Thread(target=worker, args=(job, url, kind, preset), daemon=True).start()
    return {"id": job_id}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str, request: Request, response: Response):
    with lock:
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(404, "That download is no longer running.")
    payload = public_job(job)
    filename = payload.get("filename")
    if not saves_on_this_mac() and payload.get("status") == "done" and filename:
        remember_file(browser_session(request, response), str(filename))
    return payload


@app.post("/api/jobs/{job_id}/cancel")
def cancel(job_id: str):
    with lock:
        job = jobs.get(job_id)
        if not job:
            raise HTTPException(404, "That download is no longer running.")
        job["cancel"] = True
    return {"ok": True}


def saved_entries() -> list[dict]:
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    files = []
    for path in DOWNLOAD_DIR.iterdir():
        name = path.name
        if not path.is_file() or name.startswith("."):
            continue
        if name in {"sessions.json", "sessions.json.tmp"}:
            continue
        if re.match(r"^[0-9a-f]{32}---", name):
            continue
        if ".part" in name or name.endswith(".ytdl"):
            continue
        stat = path.stat()
        files.append({"name": name, "size": stat.st_size, "mtime": stat.st_mtime})
    files.sort(key=lambda item: item["mtime"], reverse=True)
    return files


@app.get("/api/library")
def library(request: Request, response: Response):
    files = saved_entries()
    if not saves_on_this_mac():
        allowed = files_for(browser_session(request, response))
        files = [item for item in files if item["name"] in allowed]
    return {"dir": str(DOWNLOAD_DIR), "files": files[:50]}


def safe_file(name: str) -> Path:
    if not name or "/" in name or "\\" in name or name.startswith("."):
        raise HTTPException(400, "Unknown file.")
    path = (DOWNLOAD_DIR / name).resolve()
    root = DOWNLOAD_DIR.resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise HTTPException(404, "That file is no longer in the folder.")
    return path


@app.get("/api/files/{name}")
def saved_file(name: str, request: Request, response: Response):
    if not saves_on_this_mac() and name not in files_for(browser_session(request, response)):
        raise HTTPException(404, "That file is no longer in the folder.")
    path = safe_file(name)
    return FileResponse(path, filename=path.name, content_disposition_type="attachment")


@app.post("/api/reveal")
def reveal(body: RevealIn):
    if not saves_on_this_mac():
        raise HTTPException(404, "This file downloads onto the device you're using.")
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    if not body.name:
        subprocess.run(["open", str(DOWNLOAD_DIR)], check=False)
        return {"ok": True}
    subprocess.run(["open", "-R", str(safe_file(body.name))], check=False)
    return {"ok": True}


def choose_port(start: int = 8787) -> int:
    import socket

    for port in range(start, start + 30):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise SystemExit("No free local port found.")


def main() -> None:
    global PORT
    host = os.environ.get("LINKDROP_HOST", "127.0.0.1")
    if os.environ.get("LINKDROP_PORT"):
        PORT = int(os.environ["LINKDROP_PORT"])
    else:
        PORT = choose_port()
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    print(f"\n  Linkdrop   http://{host}:{PORT}")
    print(f"  Saves to   {DOWNLOAD_DIR}\n")
    uvicorn.run(app, host=host, port=PORT, log_level="info")


if __name__ == "__main__":
    main()
