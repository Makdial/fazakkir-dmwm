import base64
import os
import tempfile
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import User
from django.core import mail
from django.core import signing
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import Profile

from . import newsletter, rendering, services, tasks, translation
from .models import (
    BlogSettings,
    Category,
    Post,
    PostComment,
    PostTranslation,
    PostView,
    Subscriber,
)
from knowledge.answer import ChatProvider

NO_MT_KEYS = {
    "GOOGLE_TRANSLATE_API_KEY": "",
    "GOOGLE_API_KEY": "",
    "LIBRETRANSLATE_URL": "",
    "LIBRETRANSLATE_API_KEY": "",
}

PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)


def fake_article(title, excerpt, body, source, target):
    return {
        "title": f"{title} [{target}]",
        "excerpt": f"{excerpt} [{target}]",
        "body": body,
        "provider": "fake",
    }


def fake_texts(texts, source, target):
    return [text if not text.strip() else f"{text} [{target}]" for text in texts], "fake"


def fake_provider(texts, source, target):
    return [text if not text.strip() else f"{text} [{target}]" for text in texts]


def make_user(username, access=None, **kwargs):
    user = User.objects.create_user(username, password="pw12345678", **kwargs)
    if access:
        profile, _created = Profile.objects.get_or_create(user=user)
        profile.access_level = access
        profile.save(update_fields=["access_level"])
        user.is_staff = access == Profile.Access.WRITE
        user.save(update_fields=["is_staff"])
    return user


class RenderingTests(SimpleTestCase):
    def test_raw_html_is_escaped(self):
        output = rendering.render_html("<script>alert(1)</script> hello")
        self.assertNotIn("<script", output)
        self.assertIn("&lt;script&gt;", output)

    def test_javascript_links_are_not_rendered(self):
        output = rendering.render_html("[click](javascript:alert(1))")
        self.assertNotIn("href", output)
        self.assertIn("click", output)

    def test_protocol_relative_links_are_not_rendered(self):
        self.assertNotIn("href", rendering.render_html("[x](//evil.example/a)"))
        self.assertNotIn("href", rendering.render_html("[x](/\\evil.example/a)"))

    def test_external_links_open_safely(self):
        output = rendering.render_html("[site](https://example.com/a)")
        self.assertIn('href="https://example.com/a"', output)
        self.assertIn('rel="noopener noreferrer nofollow"', output)

    def test_emphasis_and_code_spans(self):
        output = rendering.render_html("**bold** and *it* with `a<b`")
        self.assertIn("<strong>bold</strong>", output)
        self.assertIn("<em>it</em>", output)
        self.assertIn("<code>a&lt;b</code>", output)

    def test_headings_get_anchors_and_a_table_of_contents(self):
        rendered = rendering.render("## Intro\n\n### Detail\n\n## Intro")
        self.assertEqual(
            rendered.headings,
            [("intro", "Intro", 2), ("detail", "Detail", 3), ("intro-2", "Intro", 2)],
        )
        self.assertIn('id="intro-2"', rendered.html)

    def test_code_blocks_are_kept_and_escaped(self):
        output = rendering.render_html("```\n<b>x</b>\n```")
        self.assertIn('<pre class="bl-code">', output)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", output)

    def test_unsafe_pictures_are_not_rendered(self):
        self.assertNotIn("<img", rendering.render_html("![x](javascript:alert(1))"))

    def test_safe_pictures_are_rendered(self):
        output = rendering.render_html("![Caption](https://example.com/a.png)")
        self.assertIn('<img src="https://example.com/a.png"', output)
        self.assertIn("<figcaption>Caption</figcaption>", output)

    def test_list_numbering_is_kept(self):
        self.assertIn('<ol start="3">', rendering.render_html("3. c\n4. d"))

    def test_markdown_round_trip_keeps_the_structure(self):
        source = (
            "# Title\n\nPara one\nline two\n\n- a\n- b\n\n> quoted\n\n"
            "```\ncode\n```\n\n![cap](https://x.test/a.png)\n\n---"
        )
        kinds = [block.kind for block in rendering.parse(source)]
        again = [block.kind for block in rendering.parse(rendering.to_markdown(rendering.parse(source)))]
        self.assertEqual(kinds, ["heading", "paragraph", "list", "quote", "code", "image", "rule"])
        self.assertEqual(again, kinds)

    def test_excerpt_is_cut_at_a_word(self):
        result = rendering.excerpt(" ".join(["word"] * 100), 40)
        self.assertTrue(result.endswith("…"))
        self.assertLessEqual(len(result), 41)
        self.assertEqual(result, "word " * 7 + "word…")

    def test_excerpt_leaves_out_headings_and_pictures(self):
        source = "## Heading words\n\n![A caption](https://x.test/a.png)\n\nThe first paragraph."
        self.assertEqual(rendering.excerpt(source), "The first paragraph.")

    def test_ascii_slug_folds_accents(self):
        self.assertEqual(rendering.ascii_slug("Éducation islamique"), "education-islamique")


class TranslationEngineTests(SimpleTestCase):
    def test_article_structure_is_kept_while_text_is_translated(self):
        body = (
            "## Intro\n\nHello world\n\n- one\n- two\n\n"
            "```\nkeep <me>\n```\n\n![cap](https://x.test/a.png)"
        )
        with mock.patch.object(translation, "_providers", lambda source, target: iter([("fake", fake_provider)])):
            result = translation.translate_article("Title", "Summary", body, "en", "fr")
        self.assertEqual(result["title"], "Title [fr]")
        self.assertEqual(result["excerpt"], "Summary [fr]")
        self.assertIn("## Intro [fr]", result["body"])
        self.assertIn("Hello world [fr]", result["body"])
        self.assertIn("- one [fr]", result["body"])
        self.assertIn("keep <me>", result["body"])
        self.assertIn("https://x.test/a.png", result["body"])
        self.assertEqual(result["provider"], "fake")

    def test_failing_provider_falls_back_to_the_next_one(self):
        def broken(texts, source, target):
            raise translation.TranslationError("down")

        providers = [("broken", broken), ("fake", fake_provider)]
        with mock.patch.object(translation, "_providers", lambda source, target: iter(providers)):
            values, name = translation.translate_texts(["Hello"], "en", "fr")
        self.assertEqual(values, ["Hello [fr]"])
        self.assertEqual(name, "fake")

    def test_all_providers_failing_raises(self):
        def broken(texts, source, target):
            raise translation.TranslationError("down")

        with mock.patch.object(translation, "_providers", lambda source, target: iter([("broken", broken)])):
            with self.assertRaises(translation.TranslationError):
                translation.translate_texts(["Hello"], "en", "fr")

    def test_wolof_only_uses_the_ai_providers(self):
        with mock.patch.object(translation, "all_providers", return_value=[]):
            self.assertEqual(list(translation._providers("en", "wo")), [])
            names = [name for name, _call in translation._providers("en", "fr")]
        self.assertEqual(names, ["google", "libretranslate", "mymemory"])

    def test_marked_answers_are_split_in_order(self):
        self.assertEqual(
            translation._parse_marked("[[1]]\nBonjour\n[[2]]\nMonde\n", 2, "x"),
            ["Bonjour", "Monde"],
        )

    def test_a_missing_part_is_an_error(self):
        with self.assertRaises(translation.TranslationError):
            translation._parse_marked("[[1]]\nBonjour", 2, "x")

    def test_ai_request_carries_the_markers_and_reads_the_reply(self):
        provider = ChatProvider("openai", "https://api.example/v1/chat", "key", "model")
        response = mock.Mock(status_code=200)
        response.json.return_value = {"choices": [{"message": {"content": "[[1]]\nBonjour\n[[2]]\nMonde"}}]}
        with mock.patch("blog.translation.httpx.post", return_value=response) as post:
            result = translation._llm_translate(provider, ["Hello", "World"], "en", "fr")
        self.assertEqual(result, ["Bonjour", "Monde"])
        sent = post.call_args.kwargs["json"]["messages"][1]["content"]
        self.assertIn("[[1]]\nHello", sent)

    def test_long_lines_are_split_for_mymemory(self):
        line = " ".join(["mot"] * 300)
        pieces = translation._pieces(line)
        self.assertGreater(len(pieces), 1)
        self.assertTrue(all(len(piece.encode("utf-8")) <= translation.MYMEMORY_BYTES for piece in pieces))
        self.assertEqual(" ".join(pieces), line)

    def test_anthropic_answers_are_read_from_text_blocks(self):
        provider = ChatProvider("anthropic", "https://api.example/v1/messages", "key", "model", kind="anthropic")
        response = mock.Mock(status_code=200)
        response.json.return_value = {"content": [{"type": "text", "text": "[[1]]\nBonjour"}]}
        with mock.patch("blog.translation.httpx.post", return_value=response) as post:
            result = translation._llm_translate(provider, ["Hello"], "en", "fr")
        self.assertEqual(result, ["Bonjour"])
        self.assertEqual(post.call_args.kwargs["headers"]["x-api-key"], "key")

    def test_a_malformed_ai_answer_moves_on_to_the_next_provider(self):
        provider = ChatProvider("openai", "https://api.example/v1/chat", "key", "model")
        response = mock.Mock(status_code=200)
        response.json.return_value = {"choices": [{"message": {"content": "Sorry, no."}}]}
        with mock.patch.object(translation, "all_providers", return_value=[provider]), mock.patch(
            "blog.translation.httpx.post", return_value=response
        ), mock.patch.object(translation, "_google", return_value=["Bonjour"]):
            values, name = translation.translate_texts(["Hello"], "en", "fr")
        self.assertEqual((values, name), (["Bonjour"], "google"))

    def test_google_is_used_when_a_key_is_configured(self):
        response = mock.Mock(status_code=200)
        response.json.return_value = {"data": {"translations": [{"translatedText": "Bonjour"}]}}
        with mock.patch.dict(os.environ, NO_MT_KEYS | {"GOOGLE_TRANSLATE_API_KEY": "key"}), mock.patch.object(
            translation, "all_providers", return_value=[]
        ), mock.patch("blog.translation.httpx.post", return_value=response):
            values, name = translation.translate_texts(["Hello"], "en", "fr")
        self.assertEqual((values, name), (["Bonjour"], "google"))

    def test_mymemory_is_the_free_fallback(self):
        response = mock.Mock(status_code=200)
        response.json.return_value = {"responseStatus": 200, "responseData": {"translatedText": "Bonjour"}}
        with mock.patch.dict(os.environ, NO_MT_KEYS), mock.patch.object(
            translation, "all_providers", return_value=[]
        ), mock.patch("blog.translation.httpx.get", return_value=response):
            values, name = translation.translate_texts(["Hello"], "en", "fr")
        self.assertEqual((values, name), (["Bonjour"], "mymemory"))


class BlogTestCase(TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch("videos.r2_storage.is_configured", return_value=False))
        self.enterContext(mock.patch("blog.translation.translate_article", side_effect=fake_article))
        self.enterContext(mock.patch("blog.translation.translate_texts", side_effect=fake_texts))
        self.enterContext(mock.patch("blog.tasks.spawn", side_effect=lambda func, *args: func(*args)))
        self.enterContext(mock.patch("blog.services.transaction.on_commit", side_effect=lambda func: func()))

    def make_post(self, title="Hello world", status=Post.STATUS_PUBLISHED, body="Some body text.", **kwargs):
        return Post.objects.create(title=title, body=body, status=status, language="en", **kwargs)

    def writer(self, name="writer"):
        return make_user(name, access=Profile.Access.WRITE)

    def reader_account(self, name="reader"):
        return make_user(name, access=Profile.Access.READ)


class PublicPageTests(BlogTestCase):
    def test_index_lists_published_articles_only(self):
        self.make_post("Visible article")
        self.make_post("Hidden draft", status=Post.STATUS_DRAFT)
        response = self.client.get(reverse("blog:index"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Fazakkir Blog")
        self.assertContains(response, "Visible article")
        self.assertNotContains(response, "Hidden draft")

    def test_the_ten_default_categories_are_seeded(self):
        self.assertEqual(Category.objects.count(), 10)
        self.assertEqual(Category.objects.get(slug="quran-and-tafsir").label("fr"), "Coran et tafsir")

    def test_article_counts_one_view_per_session(self):
        post = self.make_post("Counted")
        self.client.get(post.get_absolute_url())
        self.client.get(post.get_absolute_url())
        post.refresh_from_db()
        self.assertEqual(post.views, 1)
        self.assertEqual(PostView.objects.get(post=post).views, 1)

    def test_drafts_are_hidden_from_readers(self):
        post = self.make_post("Secret", status=Post.STATUS_DRAFT)
        self.assertEqual(self.client.get(post.get_absolute_url()).status_code, 404)

    def test_author_can_preview_their_own_draft(self):
        author = self.reader_account("drafter")
        post = self.make_post("Pending work", status=Post.STATUS_PENDING, author=author)
        self.client.force_login(author)
        response = self.client.get(post.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Preview")
        self.assertEqual(PostView.objects.count(), 0)

    def test_reader_gets_the_translation_for_their_language(self):
        post = self.make_post("Original title")
        PostTranslation.objects.create(
            post=post, language="fr", title="Titre français", body="Corps",
            status=PostTranslation.STATUS_READY, source_hash=post.source_hash,
        )
        response = self.client.get(post.get_absolute_url() + "?lang=fr")
        self.assertContains(response, "Titre français")
        self.assertEqual(response.context["text"].language, "fr")
        response = self.client.get(post.get_absolute_url() + "?lang=es")
        self.assertEqual(response.context["text"].language, "en")
        self.assertContains(response, "Original title")

    def test_search_finds_translated_titles(self):
        post = self.make_post("Prayer times")
        PostTranslation.objects.create(
            post=post, language="fr", title="Heures de prière", body="x",
            status=PostTranslation.STATUS_READY, source_hash=post.source_hash,
        )
        response = self.client.get(reverse("blog:index"), {"q": "prière"})
        self.assertEqual([item[0] for item in response.context["cards"]], [post])
        response = self.client.get(reverse("blog:index"), {"q": "nothing-matches-this"})
        self.assertEqual(response.context["cards"], [])

    def test_long_lists_are_paginated(self):
        for number in range(13):
            self.make_post(f"Paged article {number}")
        response = self.client.get(reverse("blog:index"), {"page": 2})
        self.assertEqual(len(response.context["cards"]), 1)
        self.assertContains(response, "Page 2 of 2")

    def test_sorting_by_most_read(self):
        self.make_post("Quiet one", views=1)
        self.make_post("Loud one", views=50)
        response = self.client.get(reverse("blog:index"), {"sort": "most_read"})
        self.assertEqual(response.context["cards"][0][1].title, "Loud one")

    def test_category_page_lists_its_articles(self):
        category = Category.objects.get(slug="islamic-history")
        self.make_post("History post", category=category)
        self.make_post("Other post")
        response = self.client.get(category.get_absolute_url())
        self.assertEqual([card[0].title for card in response.context["cards"]], ["History post"])

    def test_feed_lists_latest_articles(self):
        self.make_post("Feed item")
        response = self.client.get(reverse("blog:feed"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("application/rss+xml", response["Content-Type"])
        self.assertContains(response, "<title>Feed item</title>")

    def test_slugs_stay_unique(self):
        first = self.make_post("Same title")
        second = self.make_post("Same title")
        self.assertNotEqual(first.slug, second.slug)


class SubmissionTests(BlogTestCase):
    def form(self, **overrides):
        data = {
            "title": "My reflection",
            "author_name": "Amina",
            "language": "en",
            "body": "Some text about faith.",
            "references": "",
            "tags": "faith, daily",
            "excerpt": "",
            "website": "",
            "action": "submit",
        }
        data.update(overrides)
        return data

    def test_anyone_can_submit_for_review(self):
        response = self.client.post(reverse("blog:write"), self.form())
        self.assertRedirects(response, reverse("blog:my_articles"), fetch_redirect_response=False)
        post = Post.objects.get(title="My reflection")
        self.assertEqual(post.status, Post.STATUS_PENDING)
        self.assertFalse(post.is_public)
        self.assertEqual(post.tag_list, ["faith", "daily"])
        self.assertEqual(post.translations.count(), 0)

    def test_staff_publish_directly_and_translations_are_made(self):
        self.client.force_login(self.writer())
        self.client.post(reverse("blog:write"), self.form(title="Staff post"))
        post = Post.objects.get(title="Staff post")
        self.assertEqual(post.status, Post.STATUS_PUBLISHED)
        self.assertEqual(post.translations.filter(status=PostTranslation.STATUS_READY).count(), 5)

    def test_save_as_draft(self):
        self.client.post(reverse("blog:write"), self.form(title="Half done", action="draft"))
        self.assertEqual(Post.objects.get(title="Half done").status, Post.STATUS_DRAFT)

    def test_honeypot_rejects_automated_forms(self):
        response = self.client.post(reverse("blog:write"), self.form(title="Bot post", website="http://spam"))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Post.objects.filter(title="Bot post").exists())

    def test_authors_edit_only_unpublished_work(self):
        author = self.reader_account("author1")
        post = self.make_post("Mine", status=Post.STATUS_PENDING, author=author, author_name="Amina")
        self.client.force_login(author)
        self.assertEqual(self.client.get(reverse("blog:edit_own", args=[post.pk])).status_code, 200)
        post.status = Post.STATUS_PUBLISHED
        post.save()
        response = self.client.get(reverse("blog:edit_own", args=[post.pk]))
        self.assertRedirects(response, reverse("blog:my_articles"), fetch_redirect_response=False)

    def test_other_people_cannot_edit_an_article(self):
        post = self.make_post("Not yours", status=Post.STATUS_PENDING, author=self.reader_account("owner"))
        self.assertEqual(self.client.get(reverse("blog:edit_own", args=[post.pk])).status_code, 404)

    def test_cover_picture_is_stored_and_served(self):
        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            upload = SimpleUploadedFile("cover.png", PNG_BYTES, content_type="image/png")
            self.client.post(reverse("blog:write"), self.form(title="With picture", cover=upload, action="draft"))
            post = Post.objects.get(title="With picture")
            self.assertTrue(post.cover_key.startswith("blog/covers/"))
            self.assertTrue((Path(media_root) / post.cover_key).is_file())
            response = self.client.get(reverse("blog:media", args=[post.cover_key]))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], "image/png")

    def test_files_that_are_not_pictures_are_refused(self):
        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            upload = SimpleUploadedFile("cover.png", b"not an image at all", content_type="image/png")
            response = self.client.post(reverse("blog:write"), self.form(title="Bad picture", cover=upload))
            self.assertEqual(response.status_code, 200)
            self.assertFalse(Post.objects.filter(title="Bad picture").exists())

    def test_media_rejects_unknown_keys(self):
        self.assertEqual(self.client.get("/blog/media/blog/covers/../../secret.png").status_code, 404)


class CommentTests(BlogTestCase):
    def test_comments_wait_for_approval(self):
        post = self.make_post("Discuss")
        url = reverse("blog:comment", args=[post.slug])
        self.client.post(url, {"author_name": "Ali", "body": "Jazak Allah khayr", "website": ""})
        self.assertNotContains(self.client.get(post.get_absolute_url()), "Jazak Allah khayr")
        comment = PostComment.objects.get()
        comment.is_approved = True
        comment.save()
        self.assertContains(self.client.get(post.get_absolute_url()), "Jazak Allah khayr")

    def test_comments_can_be_closed_for_the_whole_blog(self):
        BlogSettings.objects.update_or_create(pk=1, defaults={"allow_comments": False})
        post = self.make_post("Closed")
        response = self.client.post(reverse("blog:comment", args=[post.slug]), {"author_name": "Ali", "body": "Hi"})
        self.assertEqual(response.status_code, 404)
        self.assertFalse(PostComment.objects.exists())


class NewsletterTests(BlogTestCase):
    def test_subscribe_and_unsubscribe(self):
        self.client.post(reverse("blog:subscribe"), {"email": "Reader@Example.com", "language": "fr", "website": ""})
        subscriber = Subscriber.objects.get()
        self.assertEqual(subscriber.email, "reader@example.com")
        self.assertEqual(subscriber.language, "fr")
        token = newsletter.unsubscribe_token(subscriber.email)
        self.client.get(reverse("blog:unsubscribe", args=[token]))
        subscriber.refresh_from_db()
        self.assertTrue(subscriber.is_active)
        self.client.post(reverse("blog:unsubscribe", args=[token]))
        subscriber.refresh_from_db()
        self.assertFalse(subscriber.is_active)

    def test_forged_unsubscribe_links_are_rejected(self):
        response = self.client.get(reverse("blog:unsubscribe", args=["forged-token"]))
        self.assertContains(response, "no longer valid")
        self.assertIsNone(newsletter.unsubscribe_email(signing.dumps("a@b.c", salt="other")))

    def test_announcement_uses_the_subscriber_language(self):
        post = self.make_post("Original title")
        services.schedule_translations(post)
        Subscriber.objects.create(email="fr@example.com", language="fr")
        newsletter.send_newsletter(post.pk, "http://testserver")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Original title [fr]")
        self.assertIn("/blog/unsubscribe/", mail.outbox[0].body)

    def test_publishing_does_not_email_unless_enabled(self):
        Subscriber.objects.create(email="reader@example.com")
        post = self.make_post("Quiet launch")
        services.after_post_saved(post, newly_published=True, base_url="http://testserver")
        self.assertEqual(mail.outbox, [])
        self.assertTrue(post.translations.exists())


class TranslationWorkflowTests(BlogTestCase):
    def test_publishing_translates_into_every_other_language(self):
        post = self.make_post("Fresh")
        services.after_post_saved(post, newly_published=True)
        self.assertEqual(
            sorted(post.translations.values_list("language", flat=True)),
            ["ar", "es", "fr", "it", "wo"],
        )
        self.assertTrue(all(row.status == PostTranslation.STATUS_READY for row in post.translations.all()))

    def test_manual_translations_survive_automatic_runs(self):
        post = self.make_post("Kept")
        PostTranslation.objects.create(
            post=post, language="fr", title="Ma version", body="texte",
            status=PostTranslation.STATUS_READY, is_manual=True, source_hash=post.source_hash,
        )
        self.assertNotIn("fr", services.queue_translations(post))
        row = PostTranslation.objects.get(post=post, language="fr")
        self.assertEqual(row.title, "Ma version")
        self.assertTrue(row.is_manual)

    def test_editing_the_article_marks_translations_outdated(self):
        post = self.make_post("Changing")
        services.after_post_saved(post, newly_published=True)
        post.body = "A completely new body."
        post.save()
        self.assertTrue(PostTranslation.objects.get(post=post, language="fr").is_outdated)
        self.assertIn("fr", services.queue_translations(post))

    def test_stale_jobs_are_taken_over(self):
        post = self.make_post("Stuck")
        row = PostTranslation.objects.create(post=post, language="fr", status=PostTranslation.STATUS_PROCESSING)
        PostTranslation.objects.filter(pk=row.pk).update(updated_at=timezone.now() - timedelta(hours=3))
        self.assertTrue(tasks.claim(row.pk))
        self.assertFalse(tasks.claim(row.pk))

    def test_failed_translations_are_recorded_for_the_admin(self):
        post = self.make_post("Doomed")
        with mock.patch("blog.translation.translate_article", side_effect=translation.TranslationError("quota")):
            services.schedule_translations(post, languages=["fr"])
        row = PostTranslation.objects.get(post=post, language="fr")
        self.assertEqual(row.status, PostTranslation.STATUS_FAILED)
        self.assertIn("quota", row.error)

    def test_command_translates_published_articles(self):
        self.make_post("Backfill")
        out = StringIO()
        call_command("translateblog", stdout=out)
        self.assertIn("Finished 5 article translation(s).", out.getvalue())
        self.assertEqual(PostTranslation.objects.filter(status=PostTranslation.STATUS_READY).count(), 5)

    def test_category_names_are_translated(self):
        category = Category.objects.create(name="Study circles", language="en")
        tasks.run_category_names(category.pk)
        category.refresh_from_db()
        self.assertEqual(category.names.get("fr"), "Study circles [fr]")


class ManageAreaTests(BlogTestCase):
    def test_the_manage_area_needs_write_access(self):
        self.assertEqual(self.client.get(reverse("blog:manage_home")).status_code, 302)
        self.client.force_login(self.reader_account())
        self.assertEqual(self.client.get(reverse("blog:manage_home")).status_code, 403)
        self.client.force_login(self.writer())
        self.assertEqual(self.client.get(reverse("blog:manage_home")).status_code, 200)
        self.assertEqual(self.client.get(reverse("blog:manage_posts")).status_code, 200)

    def test_publishing_from_the_manage_area(self):
        self.client.force_login(self.writer())
        post = self.make_post("To approve", status=Post.STATUS_PENDING)
        self.client.post(reverse("blog:manage_post_action", args=[post.pk, "publish"]))
        post.refresh_from_db()
        self.assertEqual(post.status, Post.STATUS_PUBLISHED)
        self.assertEqual(post.translations.filter(status=PostTranslation.STATUS_READY).count(), 5)

    def test_retranslating_replaces_a_manual_translation(self):
        self.client.force_login(self.writer())
        post = self.make_post("Redo")
        PostTranslation.objects.create(
            post=post, language="fr", title="Manuel", body="texte", is_manual=True,
            status=PostTranslation.STATUS_READY, source_hash=post.source_hash,
        )
        self.client.post(reverse("blog:manage_translation", args=[post.pk, "fr"]), {"action": "retranslate"})
        row = PostTranslation.objects.get(post=post, language="fr")
        self.assertEqual(row.title, "Redo [fr]")
        self.assertFalse(row.is_manual)

    def test_a_hand_written_translation_is_saved_as_manual(self):
        self.client.force_login(self.writer())
        post = self.make_post("Handmade")
        self.client.post(
            reverse("blog:manage_translation", args=[post.pk, "es"]),
            {"title": "Hecho a mano", "excerpt": "", "body": "Cuerpo"},
        )
        row = PostTranslation.objects.get(post=post, language="es")
        self.assertTrue(row.is_manual)
        self.assertEqual(row.status, PostTranslation.STATUS_READY)
        self.assertEqual(row.provider, "manual")

    def test_comment_moderation(self):
        self.client.force_login(self.writer())
        post = self.make_post("Moderated")
        comment = PostComment.objects.create(post=post, author_name="Ali", body="Hello")
        self.client.post(reverse("blog:manage_comment_action", args=[comment.pk, "approve"]))
        comment.refresh_from_db()
        self.assertTrue(comment.is_approved)

    def test_category_creation_translates_its_name(self):
        self.client.force_login(self.writer())
        self.client.post(reverse("blog:manage_category_new"), {"name": "Bilan", "icon": "🧭", "description": "", "language": "fr", "position": 3})
        category = Category.objects.get(name="Bilan")
        self.assertEqual(category.names.get("en"), "Bilan [en]")

    def test_bulk_delete_removes_the_selected_articles(self):
        self.client.force_login(self.writer())
        post = self.make_post("Delete me")
        kept = self.make_post("Keep me")
        self.client.post(reverse("blog:manage_posts_bulk"), {"action": "delete", "ids": [post.pk]})
        self.assertFalse(Post.objects.filter(pk=post.pk).exists())
        self.assertTrue(Post.objects.filter(pk=kept.pk).exists())

    def test_opening_a_translation_page_creates_no_row(self):
        self.client.force_login(self.writer())
        post = self.make_post("Look only")
        response = self.client.get(reverse("blog:manage_translation", args=[post.pk, "fr"]))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(PostTranslation.objects.filter(post=post, language="fr").exists())

    def test_subscribers_export_as_csv(self):
        self.client.force_login(self.writer())
        Subscriber.objects.create(email="csv@example.com")
        response = self.client.get(reverse("blog:manage_subscribers"), {"export": "csv"})
        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")
        self.assertContains(response, "csv@example.com")

    def test_translate_everything_button(self):
        self.client.force_login(self.writer())
        self.make_post("Everything")
        self.client.post(reverse("blog:manage_translate_all"))
        self.assertEqual(PostTranslation.objects.filter(status=PostTranslation.STATUS_READY).count(), 5)
