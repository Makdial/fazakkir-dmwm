"""Extract an MP3 audio track from an uploaded video.

A system ``ffmpeg`` is used when one is installed (the production image
installs it). ``imageio-ffmpeg``'s self-contained binary is the fallback, so a
development machine needs no system-wide ffmpeg installation.
"""
from __future__ import annotations

import atexit
import base64
import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from django.conf import settings

logger = logging.getLogger(__name__)


class AudioExtractionError(Exception):
    """Raised when ffmpeg itself fails while extracting audio."""


def _ffmpeg_exe() -> str:
    # Prefer a system ffmpeg. The static binary that imageio-ffmpeg ships
    # crashes (SIGSEGV, no output) as soon as it is handed a network URL inside
    # a container, which silently broke reading media straight from R2.
    system = shutil.which("ffmpeg")
    if system:
        return system
    # Fall back to common install locations (some hosts put ffmpeg outside PATH).
    for candidate in (
        "/usr/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
        "/opt/homebrew/bin/ffmpeg",
    ):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    # Fall back to the bundled binary; imported lazily so the rest of the site
    # works even if the optional dependency is missing.
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


# ffmpeg prints "Duration: 00:03:21.45, ..." in its header banner. Parsing that
# avoids needing ffprobe, which imageio-ffmpeg does not ship.
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")
# A copy pass reports how far it has read as "time=00:03:21.45".
_PROGRESS_RE = re.compile(r"time=(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")
# A copy pass reads the whole file, so it needs far longer than a header read.
_COUNT_TIMEOUT = 600


def materialize(uploaded_file) -> tuple[str, str | None]:
    """Return a filesystem path for an uploaded file.

    Returns ``(path, cleanup_path)``. ``cleanup_path`` is a temporary file the
    caller should remove, or ``None`` when the upload already lives on disk
    (Django's ``TemporaryUploadedFile`` for larger files).
    """
    if hasattr(uploaded_file, "temporary_file_path"):
        return uploaded_file.temporary_file_path(), None

    suffix = Path(getattr(uploaded_file, "name", "") or "").suffix
    fd, temp_path = tempfile.mkstemp(suffix=suffix)
    try:
        with os.fdopen(fd, "wb") as handle:
            uploaded_file.seek(0)
            for chunk in uploaded_file.chunks():
                handle.write(chunk)
    except Exception:
        os.unlink(temp_path)
        raise

    return temp_path, temp_path


def _build_command(source: str, dest_path: str, *, remote: bool = False) -> list[str]:
    command = [_ffmpeg_exe(), "-y", "-nostdin", "-loglevel", "error"]
    if remote:
        # When reading straight from an HTTP(S) URL, give up rather than hang
        # forever if the connection stalls.
        command += ["-rw_timeout", "60000000", "-user_agent", "Fazakkir/1.0"]
    command += [
        "-i",
        str(source),
        "-vn",
        "-map",
        "0:a:0",
        "-c:a",
        "libmp3lame",
        "-ac",
        str(getattr(settings, "AUDIO_MP3_CHANNELS", 1)),
        "-b:a",
        getattr(settings, "AUDIO_MP3_BITRATE", "48k"),
        str(dest_path),
    ]
    return command


def _run_ffmpeg(command: list[str], dest_path: str) -> bool:
    try:
        proc = subprocess.run(command, capture_output=True, text=True)
    except OSError as exc:
        raise AudioExtractionError(f"Could not run ffmpeg: {exc}") from exc

    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        # A video without an audio stream is a normal, non-fatal case.
        if "does not contain any stream" in stderr or "matches no streams" in stderr:
            return False
        raise AudioExtractionError(f"ffmpeg failed: {stderr[:400]}")

    return os.path.exists(dest_path) and os.path.getsize(dest_path) > 0


def extract_mp3(source_path: str, dest_path: str) -> bool:
    """Extract the first audio stream of a local file to ``dest_path``.

    Returns ``True`` when an MP3 was produced and ``False`` when the video has
    no audio track. Raises :class:`AudioExtractionError` when ffmpeg fails.
    """
    return _run_ffmpeg(_build_command(source_path, dest_path), dest_path)


def extract_mp3_from_url(source_url: str, dest_path: str) -> bool:
    """Like :func:`extract_mp3`, but reads the video from an HTTP(S) URL.

    Handy for videos that are already in object storage: ffmpeg streams the
    file instead of the server downloading and storing a second copy.
    """
    return _run_ffmpeg(_build_command(source_url, dest_path, remote=True), dest_path)


def is_mp3(path: str) -> bool:
    """True when the file already is an MP3, read from its first bytes.

    The name cannot be trusted: a file called ".mp3" is often an M4A or a WAV
    that someone renamed, and those must still be converted.
    """
    try:
        with open(path, "rb") as handle:
            header = handle.read(3)
    except OSError:
        return False

    if header == b"ID3":
        return True
    # An MPEG audio frame starts with eleven set bits; the layer bits follow.
    return len(header) >= 2 and header[0] == 0xFF and (header[1] & 0xE0) == 0xE0


def prepare_mp3(uploaded_file, base_name: str = "audio") -> tuple[str, list[str]]:
    """Return an MP3 path for any uploaded audio, plus the files to remove.

    An MP3 is handed back untouched (re-encoding it would only lose quality);
    anything else — WAV, M4A, OGG, AAC, FLAC — is converted, because the site
    streams and offers for download only MP3. Raises
    :class:`AudioExtractionError` when the file cannot be read as audio.
    """
    source_path, cleanup_source = materialize(uploaded_file)
    removals = [cleanup_source] if cleanup_source else []

    if is_mp3(source_path):
        return source_path, removals

    handle_fd, mp3_path = tempfile.mkstemp(suffix=".mp3")
    os.close(handle_fd)
    removals.append(mp3_path)
    try:
        if not extract_mp3(source_path, mp3_path):
            raise AudioExtractionError(
                "That file has no sound in it. Please choose an audio file."
            )
    except AudioExtractionError:
        raise
    except Exception as exc:  # noqa: BLE001 - reported to the uploader
        raise AudioExtractionError(
            "That file could not be read as audio. Please choose an MP3, WAV or M4A file."
        ) from exc

    if not os.path.exists(mp3_path) or os.path.getsize(mp3_path) == 0:
        raise AudioExtractionError(
            "That file could not be converted to MP3. Please choose another file."
        )
    return mp3_path, removals


def _hms(hours: str, minutes: str, seconds: str) -> float:
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def _parse_duration(text: str) -> float:
    match = _DURATION_RE.search(text or "")
    if not match:
        return 0.0
    return _hms(*match.groups())


def _last_progress(text: str) -> float:
    matches = _PROGRESS_RE.findall(text or "")
    if not matches:
        return 0.0
    return _hms(*matches[-1])


def _report(command: list[str], timeout: int) -> str:
    # The report can include metadata that is not valid UTF-8. Decode it
    # leniently so that one odd title cannot hide the length.
    proc = subprocess.run(command, capture_output=True, timeout=timeout)
    return (proc.stderr or b"").decode("utf-8", errors="replace")


def _measure(source: str, *, remote: bool) -> float:
    command = [_ffmpeg_exe(), "-nostdin", "-hide_banner"]
    if remote:
        # Give up rather than hang forever if the connection stalls.
        command += ["-rw_timeout", "60000000", "-user_agent", "Fazakkir/1.0"]
    command += ["-i", str(source)]

    # ffmpeg exits non-zero when handed no output file, but it still prints the
    # input's header (with the duration) to stderr, so the exit code is ignored.
    duration = _parse_duration(_report(command, timeout=120))
    if duration > 0:
        return duration

    # WebM and MKV written while recording, and some fragmented MP4 files, carry
    # no length in their header ("Duration: N/A"). Copying the packets without
    # decoding them reads through to the end; the last timestamp is the length.
    counting = command + ["-map", "0:v?", "-map", "0:a?", "-c", "copy", "-f", "null", "-"]
    duration = _last_progress(_report(counting, timeout=_COUNT_TIMEOUT))
    if duration <= 0:
        logger.warning("No length could be read from %s", Path(source.split("?")[0]).name)
    return duration


def get_duration(source_path: str) -> float:
    """Return the duration of a media file in seconds, or 0.0 if unknown."""
    try:
        return _measure(str(source_path), remote=False)
    except Exception:  # noqa: BLE001 - an unreadable file simply has no known length
        logger.warning("Could not read the length of %s", source_path, exc_info=True)
        return 0.0


def get_duration_from_url(source_url: str) -> float:
    """Like :func:`get_duration`, but reads the media from an HTTP(S) URL."""
    try:
        return _measure(source_url, remote=True)
    except Exception:  # noqa: BLE001 - a rejected or stalled read has no known length
        logger.warning(
            "Could not read the length from %s",
            source_url.split("?")[0],
            exc_info=True,
        )
        return 0.0


def duration_for_upload(uploaded_file) -> float:
    """Best-effort duration, in seconds, for a Django uploaded file.

    Materializes the upload to disk when needed and always cleans up after
    itself. Never raises: an unreadable file simply yields ``0.0``.
    """
    cleanup = None
    try:
        source_path, cleanup = materialize(uploaded_file)
        return get_duration(source_path)
    except Exception:  # noqa: BLE001 - duration is cosmetic, never fail an upload
        return 0.0
    finally:
        if cleanup:
            _remove(cleanup)


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


_cookie_cache: dict[str, str] = {}


def youtube_cookies_file() -> str:
    """The cookies.txt yt-dlp should use for YouTube, or '' when none is set.

    YouTube asks automated clients to sign in. The operator supplies the cookies
    either as a file (YOUTUBE_COOKIES_FILE) or base64-encoded (YOUTUBE_COOKIES).
    """
    path = os.environ.get("YOUTUBE_COOKIES_FILE", "").strip()
    if path:
        return path if os.path.isfile(path) else ""
    encoded = os.environ.get("YOUTUBE_COOKIES", "").strip()
    if not encoded:
        return ""
    if _cookie_cache.get("encoded") != encoded:
        try:
            data = base64.b64decode(encoded)
        except ValueError:
            logger.warning("YOUTUBE_COOKIES is not valid base64, so it is ignored")
            return ""
        fd, path = tempfile.mkstemp(prefix="fazakkir-youtube-", suffix=".txt")
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        atexit.register(_remove, path)
        _cookie_cache.update(encoded=encoded, path=path)
    return _cookie_cache["path"]


def youtube_ydl_options(**options) -> dict:
    """yt-dlp options for YouTube, signed in with the server's cookies when set.

    Lengths, MP3s and imports all ask YouTube the same way, so they share these
    options. Otherwise a server that needs cookies could make MP3s while every
    length stayed unknown.
    """
    ydl_opts = {"quiet": True, "no_warnings": True, **options}
    cookies_file = youtube_cookies_file()
    if cookies_file:
        ydl_opts["cookiefile"] = cookies_file
    return ydl_opts


def youtube_info(url: str) -> dict:
    """yt-dlp's details for a YouTube link, without downloading. {} if unavailable."""
    try:
        import yt_dlp
    except ImportError:
        return {}
    try:
        with yt_dlp.YoutubeDL(youtube_ydl_options(skip_download=True)) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception:  # noqa: BLE001 - YouTube may refuse; callers fall back
        logger.warning("Could not read the YouTube details for %s", url, exc_info=True)
        return {}
    return info if isinstance(info, dict) else {}


def as_seconds(value) -> float:
    """A length reported by yt-dlp, in seconds, or 0.0 when it is not usable."""
    try:
        return max(0.0, float(value or 0))
    except (TypeError, ValueError):
        return 0.0


def get_youtube_duration(url: str) -> float:
    """Return the duration of a YouTube video in seconds, or 0.0.

    Uses yt-dlp without downloading the file. Returns 0.0 when yt-dlp is missing
    or the lookup fails, so callers can treat a missing value the same as "not
    measured yet".
    """
    if not url:
        return 0.0
    return as_seconds(youtube_info(url).get("duration"))
