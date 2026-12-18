"""Book covers taken from the first page of the uploaded PDF.

When a book is uploaded without a cover image, its first page is rendered
to a JPEG and stored as the cover, so every upload has a thumbnail. The
rendering is best effort: an encrypted, broken or non-PDF file simply
leaves the book without a cover, exactly as before.
"""
from __future__ import annotations

import logging
import shutil
import tempfile
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

# Covers generated from a first page live under this prefix so the edit
# form can tell them apart from a manually uploaded cover (which a file
# replacement must not overwrite).
GENERATED_PREFIX = "covers/first-page-"

# Covers are shown at a few hundred pixels wide; rendering much larger
# only makes the stored image heavier.
TARGET_WIDTH = 600
MAX_ZOOM = 3.0
JPEG_QUALITY = 82


def is_generated_cover(cover_file_id: str) -> bool:
    return bool(cover_file_id) and cover_file_id.startswith(GENERATED_PREFIX)


def _pymupdf():
    try:
        import pymupdf

        return pymupdf
    except ImportError:  # older releases exposed the same API as ``fitz``
        import fitz

        return fitz


def render_first_page(source) -> bytes | None:
    """JPEG bytes of the first page of the PDF behind ``source``.

    ``source`` is a binary file-like object (usually the uploaded file).
    It is streamed to a temporary file so a large book never sits in
    memory. Returns None when the file is not a readable PDF.
    """
    tmp_path = None
    doc = None
    try:
        pymupdf = _pymupdf()
        try:
            source.seek(0)
        except (AttributeError, OSError, ValueError):
            pass
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            tmp_path = tmp.name
            shutil.copyfileobj(source, tmp, length=1024 * 1024)
        doc = pymupdf.open(tmp_path)
        if doc.page_count == 0:
            return None
        page = doc.load_page(0)
        width = page.rect.width or TARGET_WIDTH
        zoom = min(MAX_ZOOM, TARGET_WIDTH / width) if width else 1.0
        pixmap = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
        return pixmap.tobytes("jpeg", jpg_quality=JPEG_QUALITY)
    except Exception:  # noqa: BLE001 - a cover must never block an upload
        logger.warning("Could not render the first page as a book cover", exc_info=True)
        return None
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:  # noqa: BLE001
                pass
        if tmp_path:
            Path(tmp_path).unlink(missing_ok=True)


def attach_first_page_cover(book, source) -> bool:
    """Store the first page of ``source`` (a PDF upload) as ``book``'s cover.

    Sets ``cover_file_id``/``cover_url`` on the (unsaved) book and returns
    True when a cover was generated. Returns False — leaving any existing
    cover untouched — for non-PDF files or unreadable PDFs.
    """
    name = getattr(source, "name", "") or ""
    if Path(name).suffix.lower() != ".pdf":
        return False
    data = render_first_page(source)
    if not data:
        return False
    from videos import r2_storage

    key = f"{GENERATED_PREFIX}{uuid.uuid4().hex}.jpg"
    r2_storage.upload_object(key, data, content_type="image/jpeg")
    book.cover_file_id = key
    book.cover_url = r2_storage.stored_url(key)
    return True
