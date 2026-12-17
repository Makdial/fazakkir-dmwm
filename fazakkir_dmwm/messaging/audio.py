"""Voice messages: recognise, store and stream short audio recordings.

The browser records with ``MediaRecorder``, which produces WebM/Opus on most
browsers, Ogg on Firefox and MP4/AAC on Safari. The bytes are sniffed here
instead of trusting the upload's name or content type, then stored in
Cloudflare R2 when it is configured or under ``MEDIA_ROOT`` for local
development. Playback always goes through the permission-checked audio view.
"""
from __future__ import annotations

import re
import uuid

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.http import HttpResponse, StreamingHttpResponse

from videos import r2_storage

MAX_AUDIO_BYTES = 8 * 1024 * 1024
MAX_AUDIO_SECONDS = 180
LOCAL_PREFIX = "local:"
CHUNK_SIZE = 64 * 1024
_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)$")


class AudioError(Exception):
    """Raised when a recording cannot be stored."""


def sniff_audio(data: bytes) -> tuple[str, str] | None:
    """Return ``(content_type, extension)`` for a recording, or ``None``."""
    if not data or len(data) < 12:
        return None
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "audio/webm", ".webm"
    if data[:4] == b"OggS":
        return "audio/ogg", ".ogg"
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav", ".wav"
    if data[:4] == b"fLaC":
        return "audio/flac", ".flac"
    if data[4:8] == b"ftyp":
        return "audio/mp4", ".m4a"
    if data[:3] == b"ID3":
        return "audio/mpeg", ".mp3"
    if data[0] == 0xFF and (data[1] & 0xE0) == 0xE0:
        # ADTS AAC frames have layer bits 00; MPEG audio (MP3) does not.
        if (data[1] & 0x06) == 0:
            return "audio/aac", ".aac"
        return "audio/mpeg", ".mp3"
    return None


def store_audio(data: bytes, mime: str, extension: str) -> str:
    """Store a recording and return its storage key."""
    if r2_storage.is_configured():
        key = f"audio/messages/{uuid.uuid4().hex}{extension}"
        try:
            r2_storage.upload_object(key, data, content_type=mime)
        except r2_storage.StorageError as exc:
            raise AudioError(str(exc)) from exc
        return key

    name = f"message-audio/{uuid.uuid4().hex}{extension}"
    try:
        saved = default_storage.save(name, ContentFile(data))
    except OSError as exc:
        raise AudioError(str(exc)) from exc
    return LOCAL_PREFIX + saved


def delete_audio(path: str) -> None:
    """Remove a stored recording. Missing objects are ignored."""
    if not path:
        return
    if is_local(path):
        name = path[len(LOCAL_PREFIX) :]
        try:
            default_storage.delete(name)
        except OSError as exc:
            raise AudioError(str(exc)) from exc
        return
    try:
        r2_storage.delete_object(path)
    except r2_storage.StorageError as exc:
        raise AudioError(str(exc)) from exc


def is_local(path: str) -> bool:
    return path.startswith(LOCAL_PREFIX)


def _parse_range(range_header: str | None, size: int):
    """Return an inclusive ``(start, end)`` for a Range header, or ``None``."""
    if not range_header:
        return None
    match = _RANGE_RE.fullmatch(range_header.strip())
    if not match:
        return None
    first, last = match.groups()
    if not first and not last:
        return None
    if first:
        start = int(first)
        end = int(last) if last else size - 1
    else:
        suffix = int(last)
        if suffix <= 0:
            return None
        start = max(size - suffix, 0)
        end = size - 1
    if start >= size or end < start:
        raise ValueError("range starts past the end of the recording")
    return start, min(end, size - 1)


def local_response(name: str, content_type: str, range_header: str | None = None):
    """Stream a locally stored recording, honouring a single byte range."""
    try:
        size = default_storage.size(name)
    except OSError:
        from django.http import Http404

        raise Http404("Voice message not found.")

    try:
        span = _parse_range(range_header, size)
    except ValueError:
        response = HttpResponse(status=416)
        response["Content-Range"] = f"bytes */{size}"
        return response

    start, end = span if span else (0, size - 1)
    length = max(end - start + 1, 0)
    handle = default_storage.open(name, "rb")
    if span:
        handle.seek(start)

    def chunks():
        remaining = length
        try:
            while remaining > 0:
                chunk = handle.read(min(CHUNK_SIZE, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk
        finally:
            handle.close()

    response = StreamingHttpResponse(
        chunks(),
        status=206 if span else 200,
        content_type=content_type,
    )
    response["Accept-Ranges"] = "bytes"
    response["Content-Length"] = str(length)
    if span:
        response["Content-Range"] = f"bytes {start}-{end}/{size}"
    response["Cache-Control"] = "private, max-age=3600"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def r2_response(obj: dict, content_type: str):
    """Wrap an R2 ``get_object`` result in a private streaming response."""
    body = obj.get("Body")
    content_range = obj.get("ContentRange")
    length = obj.get("ContentLength")

    def chunks():
        try:
            for chunk in body.iter_chunks(chunk_size=CHUNK_SIZE):
                yield chunk
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()

    response = StreamingHttpResponse(
        chunks(),
        status=206 if content_range else 200,
        content_type=content_type,
    )
    response["Accept-Ranges"] = "bytes"
    if length is not None:
        response["Content-Length"] = str(length)
    if content_range:
        response["Content-Range"] = content_range
    response["Cache-Control"] = "private, max-age=3600"
    response["X-Content-Type-Options"] = "nosniff"
    return response
