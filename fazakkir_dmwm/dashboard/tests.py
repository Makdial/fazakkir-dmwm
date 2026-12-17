from html.parser import HTMLParser
import json
from unittest import mock

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from accounts.models import Profile
from videos.models import Category, Orator, OratorAlbum, OratorPhoto, Playlist, Video

from . import storage
from .models import StorageMonitor


def make_user(username, **kwargs):
    return User.objects.create_user(username, password="pw12345678", **kwargs)


def set_access(user, level):
    profile, _ = Profile.objects.get_or_create(user=user)
    profile.access_level = level
    profile.save(update_fields=["access_level"])
    user.is_staff = level == Profile.Access.WRITE or user.is_superuser
    user.save(update_fields=["is_staff"])
    user.profile = profile


def bucket(total=0, sizes=None, configured=True, error=""):
    sizes = sizes or {}
    return {
        "configured": configured,
        "error": error,
        "total": total,
        "count": len(sizes),
        "sizes": sizes,
        "by_prefix": {},
    }


class DashboardBaseTests(TestCase):
    """Fake the R2 listing so no test hits the network."""

    def setUp(self):
        self.bucket = bucket()
        patcher = mock.patch(
            "dashboard.storage.measure_bucket", side_effect=lambda: self.bucket
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        self.admin = make_user("root", is_staff=True, is_superuser=True)
        self.member = make_user("member")
        self.reader = make_user("reader")
        set_access(self.reader, Profile.Access.READ)


class StorageModelTests(DashboardBaseTests):
    def test_load_creates_singleton_with_defaults(self):
        monitor = StorageMonitor.load()
        self.assertEqual(monitor.pk, 1)
        self.assertEqual(monitor.alert_state, StorageMonitor.AlertState.OK)
        self.assertGreater(monitor.quota_bytes, 0)

    def test_load_is_idempotent(self):
        first = StorageMonitor.load()
        second = StorageMonitor.load()
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(StorageMonitor.objects.count(), 1)

    def test_format_bytes(self):
        self.assertEqual(storage.format_bytes(0), "0 B")
        self.assertEqual(storage.format_bytes(1024), "1.0 KB")
        self.assertEqual(storage.format_bytes(1024 ** 3), "1.0 GB")

    def test_percent(self):
        self.assertEqual(storage.percent(50, 100), 50.0)
        self.assertEqual(storage.percent(10, 0), 0.0)


class DashboardAccessTests(DashboardBaseTests):
    def test_member_cannot_open_dashboard(self):
        self.client.login(username="member", password="pw12345678")
        self.assertEqual(self.client.get(reverse("dashboard:home")).status_code, 403)

    def test_anonymous_is_redirected(self):
        response = self.client.get(reverse("dashboard:home"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response.url)

    def test_reader_can_open_dashboard(self):
        self.client.login(username="reader", password="pw12345678")
        self.assertEqual(self.client.get(reverse("dashboard:home")).status_code, 200)

    def test_reader_cannot_cleanup(self):
        self.client.login(username="reader", password="pw12345678")
        self.assertEqual(self.client.post(reverse("dashboard:cleanup")).status_code, 403)

    def test_videos_and_comments_pages_render(self):
        self.client.login(username="root", password="pw12345678")
        self.assertEqual(self.client.get(reverse("dashboard:videos")).status_code, 200)
        self.assertEqual(self.client.get(reverse("dashboard:comments")).status_code, 200)


class CaptionColumnTests(DashboardBaseTests):
    """The videos table says which captions each video actually has."""

    def setUp(self):
        super().setUp()
        self.client.login(username="root", password="pw12345678")

    def render(self) -> str:
        return self.client.get(reverse("dashboard:videos")).content.decode()

    def test_a_video_with_captions_lists_the_languages(self):
        from videos.models import SubtitleTrack

        video = Video.objects.create(user=self.admin, title="With captions")
        for code in ("wo", "fr", "lyrics"):
            SubtitleTrack.objects.create(
                video=video, language_code=code, label=code, content="WEBVTT\n"
            )

        body = self.render()

        self.assertIn("lyrics", body)
        self.assertIn("fr, wo", body)

    def test_a_failed_video_shows_the_reason(self):
        Video.objects.create(
            user=self.admin,
            title="Failed captions",
            auto_subtitle_status="failed",
            auto_subtitle_error="This request exceeds your quota of 10000.",
        )
        body = self.render()
        self.assertIn("Failed", body)
        # The reason is available on hover, which is where the owner finds out
        # that the account, not the video, is the problem.
        self.assertIn("quota of 10000", body)

    def test_a_video_that_was_never_attempted_is_muted(self):
        Video.objects.create(user=self.admin, title="No captions yet")
        self.assertIn(">None<", self.render().replace("\n", ""))


class CleanupTests(DashboardBaseTests):
    def test_cleanup_removes_only_orphans(self):
        Video.objects.create(
            user=self.admin,
            title="Keep",
            file_id="videos/keep.mp4",
            video_url="https://example.com/keep.mp4",
        )
        self.bucket = bucket(
            total=1009, sizes={"videos/keep.mp4": 10, "audio/orphan.mp3": 999}
        )

        self.client.login(username="root", password="pw12345678")
        with mock.patch("videos.r2_storage.delete_file") as delete:
            response = self.client.post(reverse("dashboard:cleanup"))

        self.assertTrue(response.json()["success"])
        self.assertEqual(response.json()["removed"], 1)
        delete.assert_called_once_with("audio/orphan.mp3")

    def test_cleanup_keeps_playlist_covers_that_are_in_use(self):
        Playlist.objects.create(
            user=self.admin, title="Covered", cover_file_id="playlist-covers/keep.jpg"
        )
        self.bucket = bucket(
            total=1009,
            sizes={"playlist-covers/keep.jpg": 10, "playlist-covers/orphan.jpg": 999},
        )

        self.client.login(username="root", password="pw12345678")
        with mock.patch("videos.r2_storage.delete_file") as delete:
            response = self.client.post(reverse("dashboard:cleanup"))

        self.assertEqual(response.json()["removed"], 1)
        delete.assert_called_once_with("playlist-covers/orphan.jpg")


class AlertTests(DashboardBaseTests):
    def _cross_threshold(self):
        monitor = StorageMonitor.load()
        monitor.quota_bytes = 100
        monitor.alert_threshold_percent = 90
        monitor.save(update_fields=["quota_bytes", "alert_threshold_percent"])
        return monitor

    def test_email_sent_when_crossing_threshold(self):
        self._cross_threshold()
        self.bucket = bucket(total=95, sizes={"videos/a.mp4": 95})

        with mock.patch("dashboard.notifications.send_mail") as send:
            report = storage.check_and_notify()

        self.assertEqual(report.alert_state, "warning")
        send.assert_called_once()
        recipients = send.call_args[0][3]
        self.assertEqual(recipients, ["makhoutech@gmail.com"])

    def test_no_duplicate_email_while_still_full(self):
        self._cross_threshold()
        self.bucket = bucket(total=95, sizes={"videos/a.mp4": 95})

        with mock.patch("dashboard.notifications.send_mail") as send:
            storage.check_and_notify()
            storage.check_and_notify()
        send.assert_called_once()

    def test_alert_rearms_after_space_freed(self):
        self._cross_threshold()
        self.bucket = bucket(total=95, sizes={"videos/a.mp4": 95})

        with mock.patch("dashboard.notifications.send_mail") as send:
            storage.check_and_notify()
            self.bucket = bucket(total=0)
            storage.check_and_notify()
            self.bucket = bucket(total=95, sizes={"videos/a.mp4": 95})
            storage.check_and_notify()

        self.assertEqual(send.call_count, 2)

    def test_no_email_below_threshold(self):
        self._cross_threshold()
        self.bucket = bucket(total=50, sizes={"videos/a.mp4": 50})

        with mock.patch("dashboard.notifications.send_mail") as send:
            storage.check_and_notify()
        send.assert_not_called()


class SettingsAndEmailTests(DashboardBaseTests):
    def test_update_settings(self):
        self.client.login(username="root", password="pw12345678")
        response = self.client.post(
            reverse("dashboard:settings"),
            {
                "quota_gb": "5",
                "db_quota_gb": "2",
                "alert_threshold_percent": "80",
                "notify_email": "ops@example.com",
            },
        )
        self.assertTrue(response.json()["success"])

        monitor = StorageMonitor.load()
        self.assertEqual(monitor.quota_bytes, 5 * 1024 ** 3)
        self.assertEqual(monitor.db_quota_bytes, 2 * 1024 ** 3)
        self.assertEqual(monitor.alert_threshold_percent, 80)
        self.assertEqual(monitor.notify_email, "ops@example.com")

    def test_test_email_endpoint(self):
        self.client.login(username="root", password="pw12345678")
        with mock.patch("dashboard.notifications.send_mail") as send:
            response = self.client.post(reverse("dashboard:test_email"))
        self.assertTrue(response.json()["success"])
        send.assert_called_once()


class SubtitleSweepDashboardTests(DashboardBaseTests):
    """The "Generate subtitles for all" control on the dashboard."""

    def test_a_reader_cannot_start_a_run(self):
        self.client.login(username="reader", password="pw12345678")
        response = self.client.post(reverse("dashboard:subtitle_generate"))
        self.assertEqual(response.status_code, 403)

    def test_an_administrator_starts_a_run(self):
        self.client.login(username="root", password="pw12345678")
        with mock.patch("dashboard.views.start_subtitle_sweep", return_value=True):
            response = self.client.post(reverse("dashboard:subtitle_generate"))
        self.assertTrue(response.json()["success"])
        self.assertTrue(response.json()["started"])

    def test_a_run_that_is_already_going_says_so(self):
        self.client.login(username="root", password="pw12345678")
        with mock.patch("dashboard.views.start_subtitle_sweep", return_value=False):
            response = self.client.post(reverse("dashboard:subtitle_generate"))
        self.assertFalse(response.json()["started"])

    def test_the_status_counts_the_videos_in_the_database(self):
        # Each worker answers from its own memory, so the counters must come
        # from the database: the worker that started the run is not necessarily
        # the one answering this request.
        self.client.login(username="root", password="pw12345678")
        for index, status in enumerate(("ready", "ready", "failed", "processing")):
            Video.objects.create(
                user=self.admin,
                title=f"video {index}",
                audio_file_id=f"audio/{index}.mp3",
                auto_subtitle_status=status,
            )
        # A video with no audio can never be captioned and is not counted.
        Video.objects.create(user=self.admin, title="silent", file_id="videos/x.mp4")

        data = self.client.get(reverse("dashboard:subtitle_status")).json()

        self.assertTrue(data["running"])  # one video is in flight right now
        self.assertEqual(data["total"], 4)
        self.assertEqual(data["done"], 3)
        self.assertEqual(data["succeeded"], 2)
        self.assertEqual(data["failed"], 1)
        self.assertEqual(data["processing"], 1)

    def test_a_run_that_ended_is_not_reported_as_running(self):
        self.client.login(username="root", password="pw12345678")
        Video.objects.create(
            user=self.admin,
            title="done",
            audio_file_id="audio/done.mp3",
            auto_subtitle_status="ready",
        )
        with mock.patch(
            "dashboard.views.subtitle_sweep_status",
            return_value={"running": False, "total": 0, "done": 0,
                          "succeeded": 0, "failed": 0},
        ):
            data = self.client.get(reverse("dashboard:subtitle_status")).json()
        self.assertFalse(data["running"])
        self.assertEqual(data["done"], 1)

    def test_the_start_needs_a_post(self):
        self.client.login(username="root", password="pw12345678")
        self.assertEqual(
            self.client.get(reverse("dashboard:subtitle_generate")).status_code, 405
        )


class AudioDashboardTests(DashboardBaseTests):
    """The "Generate missing MP3s" control on the dashboard videos tab."""

    def _video(self, title, **kwargs):
        kwargs.setdefault("file_id", f"videos/{title}.mp4")
        kwargs.setdefault("video_url", f"https://example.com/{title}.mp4")
        return Video.objects.create(user=self.admin, title=title, **kwargs)

    def test_summary_and_button_shown_to_writer(self):
        self._video("Needs audio")
        self.client.login(username="root", password="pw12345678")
        content = self.client.get(reverse("dashboard:videos")).content.decode()
        self.assertIn("Generate missing MP3s", content)
        self.assertIn("video needs an MP3", content)

    def test_writer_who_can_write_but_not_staff_still_sees_button(self):
        user = make_user("mod")
        set_access(user, Profile.Access.WRITE)
        self._video("Needs audio")
        self.client.login(username="mod", password="pw12345678")
        content = self.client.get(reverse("dashboard:videos")).content.decode()
        self.assertIn("Generate missing MP3s", content)

    def test_reader_sees_counts_but_no_button(self):
        self._video("Needs audio")
        self.client.login(username="reader", password="pw12345678")
        content = self.client.get(reverse("dashboard:videos")).content.decode()
        self.assertNotIn("Generate missing MP3s", content)
        self.assertIn("video needs an MP3", content)

    def test_no_button_when_every_video_has_audio(self):
        self._video("Ready", audio_file_id="audio/a.mp3", audio_status="ready")
        self.client.login(username="root", password="pw12345678")
        content = self.client.get(reverse("dashboard:videos")).content.decode()
        self.assertNotIn("Generate missing MP3s", content)
        self.assertIn("Every video has an MP3", content)

    def test_table_shows_mp3_state_per_video(self):
        self._video("Ready", audio_file_id="audio/a.mp3", audio_status="ready")
        self._video("Silent", audio_status="none")
        self.client.login(username="root", password="pw12345678")
        content = self.client.get(reverse("dashboard:videos")).content.decode()
        self.assertIn("No audio track", content)
        self.assertIn(">Ready<", content)

    def test_reader_cannot_start_generation(self):
        self.client.login(username="reader", password="pw12345678")
        response = self.client.post(reverse("dashboard:audio_generate"))
        self.assertEqual(response.status_code, 403)

    @mock.patch("dashboard.views.start_audio_sweep", return_value=True)
    def test_admin_starts_generation(self, start):
        self.client.login(username="root", password="pw12345678")
        response = self.client.post(reverse("dashboard:audio_generate"))
        self.assertTrue(response.json()["success"])
        self.assertTrue(response.json()["started"])
        start.assert_called_once()

    @mock.patch("dashboard.views.start_audio_sweep", return_value=False)
    def test_second_run_is_reported_as_already_running(self, start):
        self.client.login(username="root", password="pw12345678")
        response = self.client.post(reverse("dashboard:audio_generate"))
        self.assertTrue(response.json()["success"])
        self.assertFalse(response.json()["started"])

    def test_generate_requires_post(self):
        self.client.login(username="root", password="pw12345678")
        self.assertEqual(
            self.client.get(reverse("dashboard:audio_generate")).status_code, 405
        )

    def test_status_endpoint_reports_missing_videos(self):
        self._video("Untouched")
        self._video("Broken", audio_status="failed")
        self._video("Silent", audio_status="none")
        self._video("Ready", audio_file_id="audio/a.mp3", audio_status="ready")

        self.client.login(username="reader", password="pw12345678")
        data = self.client.get(reverse("dashboard:audio_status")).json()

        self.assertEqual(data["missing"], 2)
        self.assertEqual(data["no_audio"], 1)
        self.assertEqual(data["processing"], 0)
        self.assertIn("running", data)
        self.assertIn("total", data)


class VideoOrderTests(DashboardBaseTests):
    """The "Home order" page that rearranges the home page for everybody."""

    def _video(self, title, **kwargs):
        kwargs.setdefault("file_id", f"videos/{title}.mp4")
        kwargs.setdefault("video_url", f"https://example.com/{title}.mp4")
        return Video.objects.create(user=self.admin, title=title, **kwargs)

    def home_order(self):
        return list(Video.objects.values_list("title", flat=True))

    def test_reader_can_open_the_page_but_not_save(self):
        self._video("A")
        self.client.login(username="reader", password="pw12345678")
        self.assertEqual(
            self.client.get(reverse("dashboard:video_order")).status_code, 200
        )
        self.assertEqual(
            self.client.post(reverse("dashboard:video_order_save")).status_code, 403
        )

    def test_page_lists_videos_in_home_order(self):
        first = self._video("First")
        second = self._video("Second")
        # Nothing has been arranged yet, so the newest upload leads.
        self.assertEqual(self.home_order(), ["Second", "First"])
        self.client.login(username="root", password="pw12345678")
        body = self.client.get(reverse("dashboard:video_order")).content.decode()
        self.assertLess(
            body.index(f'data-id="{second.id}"'), body.index(f'data-id="{first.id}"')
        )

    def test_saving_a_new_order_changes_the_home_page(self):
        first = self._video("First")
        second = self._video("Second")
        self.client.login(username="root", password="pw12345678")

        # Put the older video back on top, which the default order never does.
        response = self.client.post(
            reverse("dashboard:video_order_save"),
            data=json.dumps([first.id, second.id]),
            content_type="application/json",
        )

        self.assertTrue(response.json()["success"])
        self.assertEqual(self.home_order(), ["First", "Second"])

    def test_order_survives_for_every_visitor(self):
        first = self._video("First")
        second = self._video("Second")
        self.client.login(username="root", password="pw12345678")
        self.client.post(
            reverse("dashboard:video_order_save"),
            data=json.dumps([first.id, second.id]),
            content_type="application/json",
        )
        self.client.logout()

        # An anonymous visitor to the home page sees the arranged order.
        body = self.client.get(reverse("videos:list")).content.decode()
        self.assertLess(body.index("First"), body.index("Second"))

    def test_new_upload_leads_the_arranged_rows(self):
        first = self._video("First")
        second = self._video("Second")
        self.client.login(username="root", password="pw12345678")
        self.client.post(
            reverse("dashboard:video_order_save"),
            data=json.dumps([first.id, second.id]),
            content_type="application/json",
        )
        # A brand-new upload is not numbered, so it still comes first.
        self._video("Newest")
        self.assertEqual(self.home_order(), ["Newest", "First", "Second"])

    def test_unknown_ids_are_ignored(self):
        first = self._video("First")
        self.client.login(username="root", password="pw12345678")
        response = self.client.post(
            reverse("dashboard:video_order_save"),
            data=json.dumps(["999999", first.id]),
            content_type="application/json",
        )
        self.assertTrue(response.json()["success"])
        self.assertEqual(self.home_order(), ["First"])

    def test_empty_payload_is_rejected(self):
        self._video("First")
        self.client.login(username="root", password="pw12345678")
        response = self.client.post(
            reverse("dashboard:video_order_save"),
            data=json.dumps([]),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["success"])

    def test_malformed_payload_is_rejected(self):
        self._video("First")
        self.client.login(username="root", password="pw12345678")
        response = self.client.post(
            reverse("dashboard:video_order_save"),
            data="{not json",
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["success"])

    def test_save_requires_post(self):
        self.client.login(username="root", password="pw12345678")
        self.assertEqual(
            self.client.get(reverse("dashboard:video_order_save")).status_code, 405
        )


class OratorPicturesDashboardTests(DashboardBaseTests):
    """The "Orator pictures" tab: upload each orator's pictures from /manage/."""

    def setUp(self):
        super().setUp()
        self.orator = Orator.objects.get(slug="sy-al-maktoum")
        self.other_orator = Orator.objects.get(slug="moustapha-sy")

    @staticmethod
    def jpeg(name="photo.jpg"):
        return SimpleUploadedFile(
            name, b"\xff\xd8\xff\xe0" + b"0" * 32, content_type="image/jpeg"
        )

    def make_album(self, title="Gamou 2025", orator=None):
        return OratorAlbum.objects.create(
            orator=orator or self.orator, title=title, created_by=self.admin
        )

    def make_photo(self, album, caption="La foule", order=1):
        return OratorPhoto.objects.create(
            album=album,
            url="https://example.com/photo.jpg",
            caption=caption,
            order=order,
        )

    def page_url(self, orator=None):
        url = reverse("dashboard:orator_pictures")
        return f"{url}?orator={(orator or self.orator).slug}"

    def test_member_cannot_open_and_reader_cannot_upload(self):
        self.client.login(username="member", password="pw12345678")
        self.assertEqual(
            self.client.get(reverse("dashboard:orator_pictures")).status_code, 403
        )

        self.client.login(username="reader", password="pw12345678")
        response = self.client.get(reverse("dashboard:orator_pictures"))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("Orator pictures", content)
        self.assertIn("Only read & write staff can upload pictures.", content)
        self.assertNotIn('name="photos"', content)

        self.assertEqual(
            self.client.post(
                reverse("dashboard:orator_picture_album_create"),
                {"orator": self.orator.slug, "title": "Nope"},
            ).status_code,
            403,
        )
        self.assertFalse(OratorAlbum.objects.filter(title="Nope").exists())

    def test_page_lists_each_orator_and_the_selected_albums(self):
        album = self.make_album()
        self.make_photo(album)
        self.make_album("Autre album", orator=self.other_orator)

        self.client.login(username="root", password="pw12345678")
        content = self.client.get(self.page_url()).content.decode()
        # Every orator is offered as a choice, with the selected one active.
        self.assertIn(self.orator.name, content)
        self.assertIn(self.other_orator.name, content)
        # The selected orator's album is shown; the other orator's is not.
        self.assertIn("Gamou 2025", content)
        self.assertIn("La foule", content)
        self.assertNotIn("Autre album", content)

        content = self.client.get(self.page_url(self.other_orator)).content.decode()
        self.assertIn("Autre album", content)
        # The other orator's album link must not appear here (its title also
        # occurs in the create-form placeholder, so check the URL instead).
        self.assertNotIn("/albums/gamou-2025/", content)

        # An unknown slug falls back to the first orator.
        content = self.client.get(
            f"{reverse('dashboard:orator_pictures')}?orator=nope"
        ).content.decode()
        self.assertIn("Gamou 2025", content)

    def test_home_page_links_to_the_pictures_section(self):
        self.client.login(username="root", password="pw12345678")
        content = self.client.get(reverse("dashboard:home")).content.decode()
        self.assertIn("Orator pictures", content)
        self.assertIn("Manage pictures", content)
        self.assertIn(f"/manage/pictures/?orator={self.orator.slug}", content)

    @mock.patch("videos.views.upload_thumbnail")
    def test_admin_creates_album_and_uploads_from_dashboard(self, upload_thumbnail):
        upload_thumbnail.side_effect = [
            {"path": "orator-photos/one.jpg", "url": "https://example.com/one.jpg"},
            {"path": "orator-photos/two.jpg", "url": "https://example.com/two.jpg"},
        ]
        self.client.login(username="root", password="pw12345678")
        response = self.client.post(
            reverse("dashboard:orator_picture_album_create"),
            {
                "orator": self.orator.slug,
                "title": "Retraite 2026",
                "description": "Souvenirs.",
                "caption": "En procession",
                "photos": [self.jpeg("one.jpg"), self.jpeg("two.jpg")],
            },
        )
        self.assertRedirects(
            response, self.page_url(), fetch_redirect_response=False
        )
        album = OratorAlbum.objects.get(title="Retraite 2026")
        self.assertEqual(album.orator, self.orator)
        self.assertEqual(album.photos.count(), 2)
        self.assertEqual(album.cover_photo, album.photos.first())
        self.assertEqual(
            list(album.photos.values_list("caption", flat=True)),
            ["En procession", "En procession"],
        )

    @mock.patch("videos.views.upload_thumbnail")
    def test_admin_uploads_into_existing_album_from_dashboard(self, upload_thumbnail):
        upload_thumbnail.return_value = {
            "path": "orator-photos/new.jpg",
            "url": "https://example.com/new.jpg",
        }
        album = self.make_album()
        self.make_photo(album)
        self.client.login(username="root", password="pw12345678")
        response = self.client.post(
            reverse("dashboard:orator_picture_upload", args=[album.id]),
            {
                "orator": self.orator.slug,
                "photos": self.jpeg("family.jpg"),
            },
        )
        self.assertRedirects(
            response, self.page_url(), fetch_redirect_response=False
        )
        self.assertEqual(album.photos.count(), 2)

    def test_upload_must_match_the_album_orator(self):
        album = self.make_album()
        self.client.login(username="root", password="pw12345678")
        response = self.client.post(
            reverse("dashboard:orator_picture_upload", args=[album.id]),
            {"orator": self.other_orator.slug, "photos": self.jpeg()},
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(album.photos.count(), 0)

    def test_create_without_a_title_is_refused_with_a_message(self):
        self.client.login(username="root", password="pw12345678")
        response = self.client.post(
            reverse("dashboard:orator_picture_album_create"),
            {"orator": self.orator.slug, "title": "  "},
            follow=True,
        )
        self.assertIn("Give your picture album a name.", response.content.decode())
        self.assertEqual(OratorAlbum.objects.count(), 0)

    def test_admin_manages_caption_cover_and_deletes_from_dashboard(self):
        album = self.make_album()
        first = self.make_photo(album, caption="Before", order=1)
        second = self.make_photo(album, caption="Second", order=2)
        self.client.login(username="root", password="pw12345678")

        self.client.post(
            reverse("dashboard:orator_picture_photo_caption", args=[second.id]),
            {"caption": "Après"},
        )
        second.refresh_from_db()
        self.assertEqual(second.caption, "Après")

        self.client.post(
            reverse("dashboard:orator_picture_photo_cover", args=[second.id])
        )
        album.refresh_from_db()
        self.assertEqual(album.cover_photo, second)

        self.client.post(
            reverse("dashboard:orator_picture_photo_delete", args=[second.id])
        )
        self.assertFalse(OratorPhoto.objects.filter(id=second.id).exists())

        response = self.client.post(
            reverse("dashboard:orator_picture_album_delete", args=[album.id])
        )
        self.assertRedirects(
            response, self.page_url(), fetch_redirect_response=False
        )
        self.assertFalse(OratorAlbum.objects.filter(id=album.id).exists())
        self.assertFalse(OratorPhoto.objects.filter(id=first.id).exists())


class CategoryHierarchyDashboardTests(DashboardBaseTests):
    """Administrators can create and re-parent subcategories from the dashboard."""

    def setUp(self):
        super().setUp()
        self.client.login(username="root", password="pw12345678")
        self.other = Category.objects.create(name="Mawlid", order=0)
        self.parent = Category.objects.create(name="Conferences", order=1)
        self.child = Category.objects.create(name="UR", parent=self.parent, order=2)
        self.grandchild = Category.objects.create(
            name="UR Youth", parent=self.child, order=3
        )
        self.category_url = reverse("dashboard:categories")

    def test_page_offers_explicit_subcategory_controls_and_tree_order(self):
        response = self.client.get(self.category_url)
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn('id="category-parent"', body)
        self.assertIn("Parent category", body)
        self.assertIn("Add subcategory", body)
        self.assertIn(f'data-add-subcategory="{self.parent.id}"', body)

        rows = response.context["category_rows"]
        self.assertEqual(
            [row["category"] for row in rows],
            [self.other, self.parent, self.child, self.grandchild],
        )
        self.assertEqual([row["depth"] for row in rows], [0, 0, 1, 2])
        by_id = {row["category"].id: row for row in rows}
        self.assertEqual(by_id[self.child.id]["path"], "Conferences › UR")
        self.assertTrue(by_id[self.parent.id]["has_children"])
        self.assertFalse(by_id[self.grandchild.id]["has_children"])

        child_options = {
            option["id"] for option in by_id[self.child.id]["parent_options"]
        }
        self.assertIn(self.parent.id, child_options)
        self.assertNotIn(self.child.id, child_options)
        self.assertNotIn(self.grandchild.id, child_options)

    def test_subcategory_cards_render_inside_their_parent_card(self):
        class CardNestingParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.stack = []
                self.parents = {}

            def handle_starttag(self, tag, attrs):
                if tag != "div":
                    return
                card = dict(attrs).get("data-category-card")
                if card is None:
                    self.stack.append(None)
                    return
                parent = next((item for item in reversed(self.stack) if item), None)
                self.parents[card] = parent
                self.stack.append(card)

            def handle_endtag(self, tag):
                if tag == "div" and self.stack:
                    self.stack.pop()

        response = self.client.get(self.category_url)
        parser = CardNestingParser()
        parser.feed(response.content.decode())
        self.assertEqual(parser.stack, [])
        self.assertEqual(
            parser.parents,
            {
                str(self.other.id): None,
                str(self.parent.id): None,
                str(self.child.id): str(self.parent.id),
                str(self.grandchild.id): str(self.child.id),
            },
        )
        self.assertContains(
            response, f'data-children-of="{self.parent.id}"', count=1
        )
        self.assertContains(
            response, f'data-children-of="{self.child.id}"', count=1
        )

    def test_create_subcategory_with_parent(self):
        response = self.client.post(
            reverse("dashboard:category_create"),
            {"name": "UR Women", "parent": self.parent.id, "order": 7},
        )
        self.assertRedirects(response, self.category_url, fetch_redirect_response=False)
        created = Category.objects.get(name="UR Women")
        self.assertEqual(created.parent_id, self.parent.id)
        self.assertEqual(created.order, 7)

    def test_create_main_category_without_parent(self):
        response = self.client.post(
            reverse("dashboard:category_create"),
            {"name": "Eveil", "parent": "", "order": 4},
        )
        self.assertRedirects(response, self.category_url, fetch_redirect_response=False)
        created = Category.objects.get(name="Eveil")
        self.assertIsNone(created.parent_id)

    def test_create_rejects_unknown_or_malformed_parent(self):
        for parent in ("999999", "abc", "-1"):
            with self.subTest(parent=parent):
                response = self.client.post(
                    reverse("dashboard:category_create"),
                    {"name": f"Bad parent {parent}", "parent": parent},
                    follow=True,
                )
                self.assertIn("Choose a valid parent category.", response.content.decode())
                self.assertFalse(
                    Category.objects.filter(name=f"Bad parent {parent}").exists()
                )

    def test_create_rejects_duplicate_name(self):
        response = self.client.post(
            reverse("dashboard:category_create"),
            {"name": "Mawlid", "parent": "", "order": 0},
            follow=True,
        )
        self.assertIn("A category with this name already exists.", response.content.decode())
        self.assertEqual(Category.objects.filter(name="Mawlid").count(), 1)

    def test_update_allows_valid_reparenting_and_demotion(self):
        response = self.client.post(
            reverse("dashboard:category_update", args=[self.grandchild.id]),
            {
                "name": self.grandchild.name,
                "order": self.grandchild.order,
                "parent": self.other.id,
                "ordered_videos": "",
            },
        )
        self.assertRedirects(response, self.category_url, fetch_redirect_response=False)
        self.grandchild.refresh_from_db()
        self.assertEqual(self.grandchild.parent_id, self.other.id)

        self.client.post(
            reverse("dashboard:category_update", args=[self.child.id]),
            {
                "name": self.child.name,
                "order": self.child.order,
                "parent": "",
                "ordered_videos": "",
            },
        )
        self.child.refresh_from_db()
        self.assertIsNone(self.child.parent_id)

    def test_update_rejects_self_and_descendant_as_parent(self):
        for parent in (self.child, self.grandchild):
            with self.subTest(parent=parent.name):
                response = self.client.post(
                    reverse("dashboard:category_update", args=[self.child.id]),
                    {
                        "name": self.child.name,
                        "order": self.child.order,
                        "parent": parent.id,
                        "ordered_videos": "",
                    },
                    follow=True,
                )
                self.child.refresh_from_db()
                self.assertEqual(self.child.parent_id, self.parent.id)
                self.assertIn(
                    "Choose a valid parent category.",
                    response.content.decode(),
                )

    def test_update_rejects_malformed_parent(self):
        response = self.client.post(
            reverse("dashboard:category_update", args=[self.child.id]),
            {
                "name": self.child.name,
                "order": self.child.order,
                "parent": "abc",
                "ordered_videos": "",
            },
            follow=True,
        )
        self.child.refresh_from_db()
        self.assertEqual(self.child.parent_id, self.parent.id)
        self.assertIn("Choose a valid parent category.", response.content.decode())

    def test_creating_same_name_as_another_category_is_rejected_on_update(self):
        response = self.client.post(
            reverse("dashboard:category_update", args=[self.child.id]),
            {
                "name": "Mawlid",
                "order": self.child.order,
                "parent": self.parent.id,
                "ordered_videos": "",
            },
            follow=True,
        )
        self.child.refresh_from_db()
        self.assertEqual(self.child.name, "UR")
        self.assertIn("A category with this name already exists.", response.content.decode())

    def test_delete_warning_mentions_subcategories_for_parents(self):
        body = self.client.get(self.category_url).content.decode()
        self.assertIn("Delete this category and its subcategories?", body)
        self.assertIn("Delete this category?", body)

    def test_reader_cannot_create_or_edit_categories(self):
        self.client.login(username="reader", password="pw12345678")
        self.assertEqual(
            self.client.post(
                reverse("dashboard:category_create"),
                {"name": "Blocked", "parent": self.parent.id},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                reverse("dashboard:category_update", args=[self.child.id]),
                {
                    "name": "Blocked",
                    "parent": self.parent.id,
                    "ordered_videos": "",
                },
            ).status_code,
            403,
        )
        self.assertFalse(Category.objects.filter(name="Blocked").exists())
