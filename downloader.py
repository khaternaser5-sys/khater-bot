"""Video fetching for khater bot: yt-dlp + ffmpeg, no database, temp files cleaned."""
import base64
import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import yt_dlp

log = logging.getLogger("khater-bot.downloader")

COOKIES_PATH = Path("/tmp/cookies.txt")

# Try high quality first, fall back to smaller formats when the file is too big
# for Telegram's bot upload cap.
FORMAT_CHAIN = [
    "bv*[ext=mp4][height<=720]+ba[ext=m4a]/b[ext=mp4][height<=720]/bv*[height<=720]+ba/b",
    "bv*[ext=mp4][height<=480]+ba[ext=m4a]/b[ext=mp4][height<=480]/b[height<=480]/b",
    "b[height<=360]/b",
]

BASE_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "noplaylist": True,
    "nocheckcertificate": True,
    "restrictfilenames": True,
    "merge_output_format": "mp4",
    "retries": 2,
    "fragment_retries": 3,
    "socket_timeout": 25,
    "cachedir": False,
    "concurrent_fragment_downloads": 4,
}


class DownloadError(Exception):
    """Friendly, user-facing failure, with the raw extractor error kept for logs."""

    def __init__(self, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.detail = detail


def _write_cookies_from_env() -> None:
    raw = os.environ.get("COOKIES_B64", "").strip()
    if not raw:
        return
    try:
        data = base64.b64decode(raw)
        COOKIES_PATH.write_bytes(data)
        log.info("cookies written to %s", COOKIES_PATH)
    except Exception as exc:  # noqa: BLE001
        log.warning("could not decode COOKIES_B64: %s", exc)


_write_cookies_from_env()


def _opts(fmt: str, workdir: str) -> dict:
    opts = dict(BASE_OPTS)
    opts.update(
        {
            "format": fmt,
            "outtmpl": os.path.join(workdir, "%(title).80s-%(id)s.%(ext)s"),
            "paths": {"temp": workdir},
        }
    )
    if COOKIES_PATH.exists():
        opts["cookiefile"] = str(COOKIES_PATH)
    return opts


def _human_error(exc: Exception) -> str:
    text = str(exc)
    low = text.lower()
    if "private" in low or "login" in low or "cookies" in low or "sign in" in low:
        return "الفيديو ده محتاج تسجيل دخول أو حسّاس، والموقع رافض التحميل من غير كوكيز."
    if "unsupported url" in low or "no suitable" in low:
        return "اللينك ده مش مدعوم. ابعت لينك فيديو من يوتيوب أو فيسبوك أو تيك توك أو انستجرام."
    if "404" in low or "not found" in low:
        return "الفيديو مش موجود أو اتشال من الموقع."
    if "timed out" in low or "timeout" in low:
        return "الموقع اتأخر في الرد. جرب تاني بعد شوية."
    if "geo" in low or "not available in your country" in low:
        return "الفيديو ده محجوب في البلد اللي السيرفر شغال منها."
    return "مقدرتش أجيب الفيديو ده. جرب لينك تاني."


def _probe_duration(path: Path) -> float:
    try:
        out = subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", str(path),
            ],
            capture_output=True, text=True, timeout=60, check=False,
        )
        return float(out.stdout.strip() or 0)
    except Exception:  # noqa: BLE001
        return 0.0


def _shrink_to_fit(src: Path, max_bytes: int) -> Path:
    """Re-encode down until the file fits under max_bytes."""
    duration = _probe_duration(src)
    if duration <= 0:
        raise DownloadError("الفيديو طويل أو حجمه كبير على تليجرام، ومقدرتش أصغّره.")

    dst = src.with_name(src.stem + "-small.mp4")
    for scale in (720, 480, 360):
        # keep 15% headroom, reserve 96 kbps for audio
        target_bits = max_bytes * 8 * 0.85
        v_bitrate = int(target_bits / duration) - 96_000
        if v_bitrate < 150_000:
            v_bitrate = 150_000
        cmd = [
            "ffmpeg", "-y", "-i", str(src),
            "-vf", f"scale=-2:'min({scale},ih)'",
            "-c:v", "libx264", "-preset", "veryfast",
            "-b:v", f"{v_bitrate}", "-maxrate", f"{int(v_bitrate * 1.3)}",
            "-bufsize", f"{int(v_bitrate * 2)}",
            "-c:a", "aac", "-b:a", "96k",
            "-movflags", "+faststart",
            str(dst),
        ]
        subprocess.run(cmd, capture_output=True, timeout=600, check=False)
        if dst.exists() and 0 < dst.stat().st_size <= max_bytes:
            src.unlink(missing_ok=True)
            return dst
        dst.unlink(missing_ok=True)
    raise DownloadError("حجم الفيديو أكبر من ٥٠ ميجا حتى بعد التصغير، وتليجرام مش بيسمح ببوت يرفع أكتر من كده.")


def _pick_output(workdir: str) -> Path | None:
    files = [p for p in Path(workdir).rglob("*") if p.is_file() and p.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov", ".m4v"}]
    if not files:
        return None
    return max(files, key=lambda p: p.stat().st_size)


def fetch_media(url: str, max_bytes: int) -> dict:
    """Download one video. Returns {path, title, duration, width, height, size}."""
    workdir = tempfile.mkdtemp(prefix="dl-", dir="/tmp")
    last_error: Exception | None = None

    for fmt in FORMAT_CHAIN:
        try:
            with yt_dlp.YoutubeDL(_opts(fmt, workdir)) as ydl:
                info = ydl.extract_info(url, download=True)
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            log.warning("format attempt failed (%s): %s", fmt[:30], exc)
            continue

        path = _pick_output(workdir)
        if path is None:
            last_error = DownloadError("مفيش ملف نزل.")
            continue

        if path.suffix.lower() != ".mp4":
            remuxed = path.with_suffix(".mp4")
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(path), "-c", "copy", "-movflags", "+faststart", str(remuxed)],
                capture_output=True, timeout=600, check=False,
            )
            if remuxed.exists():
                path.unlink(missing_ok=True)
                path = remuxed

        if path.stat().st_size > max_bytes:
            log.info("too big at this quality (%s bytes), trying smaller", path.stat().st_size)
            continue

        return {
            "path": path,
            "title": (info or {}).get("title") or path.stem,
            "duration": int((info or {}).get("duration") or 0),
            "width": (info or {}).get("width") or 0,
            "height": (info or {}).get("height") or 0,
            "size": path.stat().st_size,
        }

    # nothing fit: keep the smallest thing we produced and shrink it with ffmpeg
    path = _pick_output(workdir)
    if path is not None:
        smaller = _shrink_to_fit(path, max_bytes)
        return {
            "path": smaller,
            "title": path.stem,
            "duration": int(_probe_duration(smaller)),
            "width": 0,
            "height": 0,
            "size": smaller.stat().st_size,
        }

    if last_error is not None:
        raise DownloadError(_human_error(last_error), str(last_error)[:300])
    raise DownloadError("مقدرتش أنزّل الفيديو ده.")


def cleanup(path: str | Path) -> None:
    p = Path(path)
    shutil.rmtree(p.parent if p.parent.name.startswith("dl-") else p, ignore_errors=True)


def sanitize_filename(name: str) -> str:
    return re.sub(r"[^\w\-. ]+", "_", name)[:80] or "video"
