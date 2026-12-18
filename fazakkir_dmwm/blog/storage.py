"""Cover pictures for blog articles.

Pictures go to the same Cloudflare R2 bucket as the videos when R2 is configured,
and to MEDIA_ROOT otherwise (local development). Unless R2_PUBLIC_BASE_URL gives
a public address, they are served by this site at /blog/media/<key>.
"""
from __future__ import annotations

import logging
import re
import uuid
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.http import Http404
from django.urls import reverse
from django.utils.translation import gettext as _

from videos import r2_storage

logger = logging.getLogger(__name__)

COVER_FOLDER = "blog/covers"
MAX_COVER_BYTES = 5 * 1024 * 1024
CONTENT_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
_KEY = re.compile(r"^blog/covers/[0-9a-f]{32}\.(?:jpg|jpeg|png|webp|gif)$")


def _valid_key(key: str) -> bool:
    return bool(key) and bool(_KEY.match(key))


def _local_path(key: str) -> Path:
    return Path(settings.MEDIA_ROOT) / key


def read_cover(upload) -> tuple[bytes, str]:
    """The picture's bytes and extension; raises ValidationError if it is not a picture."""
    extension = Path(getattr(upload, "name", "") or "").suffix.lower()
    if extension not in CONTENT_TYPES:
        raise ValidationError(_("Use a JPG, PNG, WebP or GIF picture."))
    data = upload.read()
    if len(data) > MAX_COVER_BYTES:
        raise ValidationError(_("The picture is larger than 5 MB."))
    if not r2_storage.is_image(data):
        raise ValidationError(_("This file is not a picture."))
    return data, extension


def store_cover(data: bytes, extension: str) -> str:
    """Save a picture and return its key. Raises StorageError if R2 refuses it."""
    key = f"{COVER_FOLDER}/{uuid.uuid4().hex}{extension}"
    if r2_storage.is_configured():
        r2_storage.upload_object(key, data, CONTENT_TYPES[extension])
    else:
        path = _local_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return key


def media_url(key: str) -> str:
    """The address a browser loads a picture from."""
    if not _valid_key(key):
        return ""
    return r2_storage.stored_url(key) or reverse("blog:media", args=[key])


def read_media(key: str) -> tuple[bytes, str]:
    """The bytes and content type of a stored picture, or Http404."""
    if not _valid_key(key):
        raise Http404
    content_type = CONTENT_TYPES[Path(key).suffix]
    if r2_storage.is_configured():
        try:
            obj = r2_storage.get_object(key)
        except r2_storage.StorageError as exc:
            raise Http404 from exc
        return obj["Body"].read(), content_type
    path = _local_path(key)
    if not path.is_file():
        raise Http404
    return path.read_bytes(), content_type


def delete_cover(key: str) -> None:
    if not _valid_key(key):
        return
    if r2_storage.is_configured():
        try:
            r2_storage.delete_object(key)
        except r2_storage.StorageError:
            logger.warning("Could not delete blog picture %s", key, exc_info=True)
        return
    _local_path(key).unlink(missing_ok=True)
