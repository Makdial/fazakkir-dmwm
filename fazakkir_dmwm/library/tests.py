from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from accounts.guests import create_guest_user
from dashboard.models import ActivityLog

from .models import Book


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
