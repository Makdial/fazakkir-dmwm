from unittest import mock

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from accounts.guests import create_guest_user
from accounts.models import Profile
from dashboard.models import ActivityLog

from . import cover as book_cover
from .models import Book


def make_pdf_bytes(text="First page"):
    """A tiny one-page PDF built with PyMuPDF (the renderer under test)."""
    try:
        import pymupdf
    except ImportError:
        import fitz as pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    data = doc.tobytes()
    doc.close()
    return data


class BookActivityLogTests(TestCase):
    """Opening a book's page or reader is recorded for the admin dashboards."""

    def setUp(self):
        self.admin = User.objects.create_user("bookadmin", password="pw12345678")
        self.book = Book.objects.create(
            uploader=self.admin, title="Knowledge and Light"
        )

    def test_opening_a_book_page_records_a_book_click(self):
        guest = create_guest_user()
        self.client.force_login(guest)
        response = self.client.get(
            reverse("library:book_detail", args=[self.book.slug])
        )
        self.assertEqual(response.status_code, 200)
        log = ActivityLog.objects.get(user=guest, kind=ActivityLog.KIND_BOOK)
        self.assertEqual(log.book_id, self.book.id)
        self.assertEqual(log.country, "Local")
        self.assertEqual(log.continent, "Local")

    def test_opening_the_reader_records_a_read(self):
        guest = create_guest_user()
        self.client.force_login(guest)
        response = self.client.get(
            reverse("library:read_book", args=[self.book.slug])
        )
        self.assertEqual(response.status_code, 200)
        log = ActivityLog.objects.get(user=guest, kind=ActivityLog.KIND_READ)
        self.assertEqual(log.book_id, self.book.id)

    def test_non_pdf_book_does_not_record_a_read(self):
        guest = create_guest_user()
        book = Book.objects.create(
            uploader=self.admin,
            title="Word Document Book",
            pdf_file_id="books/word.docx",
        )
        self.client.force_login(guest)
        response = self.client.get(
            reverse("library:read_book", args=[book.slug])
        )
        self.assertRedirects(
            response,
            reverse("library:book_detail", args=[book.slug]),
            fetch_redirect_response=False,
        )
        self.assertFalse(
            ActivityLog.objects.filter(
                user=guest, kind=ActivityLog.KIND_READ
            ).exists()
        )


class FirstPageCoverTests(TestCase):
    """Uploading a PDF without a cover uses its first page as the thumbnail."""

    def setUp(self):
        self.staff = User.objects.create_user("librarian", password="pw12345678")
        profile = self.staff.profile
        profile.access_level = Profile.Access.WRITE
        profile.save(update_fields=["access_level"])
        self.client.force_login(self.staff)

    def _upload(self, pdf_name="book.pdf", pdf_bytes=None, cover=None):
        data = {"title": "Covered Book", "language": "en", "status": "published", "page_count": "1"}
        if pdf_bytes is not None:
            data["pdf_file"] = SimpleUploadedFile(
                pdf_name, pdf_bytes, content_type="application/pdf"
            )
        if cover is not None:
            data["cover_file"] = cover
        with mock.patch("library.views.r2_storage.upload_object") as upload, \
            mock.patch("library.views.r2_storage.stored_url", return_value="") as stored, \
            mock.patch("library.views.r2_storage.delete_file"), \
            mock.patch("knowledge.indexing.index_book", return_value=True):
            stored.return_value = ""
            response = self.client.post(reverse("library:upload_book"), data)
            uploads = [call.args[0] for call in upload.call_args_list]
            payloads = {
                call.args[0]: call.args[1] for call in upload.call_args_list if len(call.args) > 1
            }
        return response, uploads, payloads

    def test_render_first_page_returns_a_jpeg(self):
        import io

        data = book_cover.render_first_page(io.BytesIO(make_pdf_bytes()))
        self.assertIsNotNone(data)
        self.assertTrue(data.startswith(b"\xff\xd8"))  # JPEG magic bytes

    def test_unreadable_pdf_renders_no_cover(self):
        import io

        self.assertIsNone(book_cover.render_first_page(io.BytesIO(b"not a pdf")))

    def test_upload_without_cover_uses_the_first_page(self):
        response, uploads, payloads = self._upload(pdf_bytes=make_pdf_bytes())
        self.assertEqual(response.status_code, 302)
        book = Book.objects.get(title="Covered Book")
        self.assertTrue(book.cover_file_id.startswith(book_cover.GENERATED_PREFIX))
        self.assertTrue(book.cover_file_id.endswith(".jpg"))
        self.assertIn(book.cover_file_id, uploads)
        self.assertTrue(payloads[book.cover_file_id].startswith(b"\xff\xd8"))

    def test_an_uploaded_cover_wins_over_the_first_page(self):
        cover = SimpleUploadedFile("cover.png", b"PNGDATA", content_type="image/png")
        response, uploads, _ = self._upload(pdf_bytes=make_pdf_bytes(), cover=cover)
        self.assertEqual(response.status_code, 302)
        book = Book.objects.get(title="Covered Book")
        self.assertTrue(book.cover_file_id.startswith("covers/"))
        self.assertFalse(book_cover.is_generated_cover(book.cover_file_id))
        self.assertFalse(any(key.startswith(book_cover.GENERATED_PREFIX) for key in uploads))

    def test_non_pdf_upload_gets_no_generated_cover(self):
        response, uploads, _ = self._upload(
            pdf_name="notes.txt", pdf_bytes=b"plain text"
        )
        self.assertEqual(response.status_code, 302)
        book = Book.objects.get(title="Covered Book")
        self.assertEqual(book.cover_file_id, "")
        self.assertFalse(any(key.startswith(book_cover.GENERATED_PREFIX) for key in uploads))

    def test_replacing_the_pdf_regenerates_a_generated_cover(self):
        book = Book.objects.create(
            uploader=self.staff,
            title="Replaceable Book",
            pdf_file_id="books/old.pdf",
            cover_file_id=f"{book_cover.GENERATED_PREFIX}old.jpg",
        )
        data = {
            "title": "Replaceable Book",
            "language": "en",
            "status": "published",
            "page_count": "1",
            "pdf_file": SimpleUploadedFile(
                "new.pdf", make_pdf_bytes("Second edition"), content_type="application/pdf"
            ),
        }
        with mock.patch("library.views.r2_storage.upload_object"), \
            mock.patch("library.views.r2_storage.stored_url", return_value=""), \
            mock.patch("library.views.r2_storage.delete_file") as delete, \
            mock.patch("knowledge.indexing.index_book", return_value=True):
            response = self.client.post(
                reverse("library:edit_book", args=[book.slug]), data
            )
        self.assertEqual(response.status_code, 302)
        book.refresh_from_db()
        self.assertTrue(book.cover_file_id.startswith(book_cover.GENERATED_PREFIX))
        self.assertNotEqual(book.cover_file_id, f"{book_cover.GENERATED_PREFIX}old.jpg")
        delete.assert_any_call(f"{book_cover.GENERATED_PREFIX}old.jpg")

    def test_replacing_the_pdf_keeps_a_manually_uploaded_cover(self):
        book = Book.objects.create(
            uploader=self.staff,
            title="Manual Cover Book",
            pdf_file_id="books/old.pdf",
            cover_file_id="covers/manual.jpg",
        )
        data = {
            "title": "Manual Cover Book",
            "language": "en",
            "status": "published",
            "page_count": "1",
            "pdf_file": SimpleUploadedFile(
                "new.pdf", make_pdf_bytes("Second edition"), content_type="application/pdf"
            ),
        }
        with mock.patch("library.views.r2_storage.upload_object") as upload, \
            mock.patch("library.views.r2_storage.stored_url", return_value=""), \
            mock.patch("library.views.r2_storage.delete_file") as delete, \
            mock.patch("knowledge.indexing.index_book", return_value=True):
            response = self.client.post(
                reverse("library:edit_book", args=[book.slug]), data
            )
            upload_keys = [call.args[0] for call in upload.call_args_list]
        self.assertEqual(response.status_code, 302)
        book.refresh_from_db()
        self.assertEqual(book.cover_file_id, "covers/manual.jpg")
        self.assertFalse(any(key.startswith(book_cover.GENERATED_PREFIX) for key in upload_keys))
        delete.assert_any_call("books/old.pdf")
        self.assertNotIn(mock.call("covers/manual.jpg"), delete.call_args_list)
