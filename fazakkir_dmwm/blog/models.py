"""Models for the Fazakkir blog: articles, their automatic translations, reader
statistics, comments, newsletter subscribers and the blog's settings."""
from __future__ import annotations

import hashlib
import json
import uuid

from django.conf import settings
from django.db import models
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from . import rendering


def content_hash(title: str, excerpt: str, body: str, language: str) -> str:
    """Fingerprint of the text that translations are made from."""
    payload = json.dumps([title, excerpt, body, language], ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def unique_slug(model, base: str, exclude_pk=None, max_length: int = 80) -> str:
    base = (base or "")[:max_length].strip("-") or f"article-{uuid.uuid4().hex[:8]}"
    queryset = model.objects.all()
    if exclude_pk:
        queryset = queryset.exclude(pk=exclude_pk)
    slug, number = base, 2
    while queryset.filter(slug=slug).exists():
        slug = f"{base}-{number}"
        number += 1
    return slug


class Category(models.Model):
    name = models.CharField(_("name"), max_length=80)
    slug = models.SlugField(_("address"), max_length=90, unique=True, blank=True)
    icon = models.CharField(
        _("icon"), max_length=12, blank=True, default="📚",
        help_text=_("An emoji shown next to the name."),
    )
    description = models.CharField(_("description"), max_length=200, blank=True)
    language = models.CharField(
        _("language of the name"), max_length=8, choices=settings.LANGUAGES, default="en"
    )
    # Translated names, keyed by language code. Filled in automatically.
    names = models.JSONField(_("translated names"), default=dict, blank=True)
    position = models.PositiveIntegerField(_("display order"), default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["position", "name"]
        verbose_name = _("category")
        verbose_name_plural = _("categories")

    def __str__(self) -> str:
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = unique_slug(Category, rendering.ascii_slug(self.name), exclude_pk=self.pk)
        super().save(*args, **kwargs)

    def label(self, language: str = "") -> str:
        if not language or language == self.language:
            return self.name
        return (self.names or {}).get(language) or self.name

    def get_absolute_url(self) -> str:
        return reverse("blog:category", args=[self.slug])


class PostQuerySet(models.QuerySet):
    def visible(self):
        """Articles the public can read: published, and past their publish date."""
        return self.filter(status=Post.STATUS_PUBLISHED, published_at__lte=timezone.now())


class Post(models.Model):
    STATUS_DRAFT = "draft"
    STATUS_PENDING = "pending"
    STATUS_PUBLISHED = "published"
    STATUS_ARCHIVED = "archived"
    STATUS_CHOICES = [
        (STATUS_DRAFT, _("Draft")),
        (STATUS_PENDING, _("Awaiting review")),
        (STATUS_PUBLISHED, _("Published")),
        (STATUS_ARCHIVED, _("Archived")),
    ]

    title = models.CharField(_("title"), max_length=200)
    slug = models.SlugField(_("address"), max_length=220, unique=True, blank=True)
    excerpt = models.CharField(
        _("summary"), max_length=300, blank=True,
        help_text=_("Shown on cards. Leave empty to use the first words of the article."),
    )
    body = models.TextField(_("content"), blank=True)
    references = models.TextField(
        _("references"), blank=True,
        help_text=_("One reference per line (Quran, Hadith, books, sources)."),
    )
    tags = models.CharField(_("tags"), max_length=300, blank=True, help_text=_("Separate tags with commas."))
    category = models.ForeignKey(
        Category, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="posts", verbose_name=_("category"),
    )
    language = models.CharField(_("language"), max_length=8, choices=settings.LANGUAGES, default="en")
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="blog_posts", verbose_name=_("author"),
    )
    author_name = models.CharField(
        _("signed as"), max_length=120, blank=True,
        help_text=_("The name shown under the article."),
    )
    cover_key = models.CharField(max_length=200, blank=True, default="")
    status = models.CharField(_("status"), max_length=12, choices=STATUS_CHOICES, default=STATUS_DRAFT, db_index=True)
    is_featured = models.BooleanField(_("featured"), default=False, db_index=True)
    allow_comments = models.BooleanField(_("allow comments"), default=True)
    views = models.PositiveIntegerField(_("views"), default=0, db_index=True)
    published_at = models.DateTimeField(
        _("publish date"), null=True, blank=True, db_index=True,
        help_text=_("A date in the future schedules the article."),
    )
    review_note = models.TextField(_("note to the author"), blank=True)
    # Fingerprint of the text the translations were made from.
    source_hash = models.CharField(max_length=64, blank=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = PostQuerySet.as_manager()

    class Meta:
        ordering = ["-published_at", "-created_at"]
        verbose_name = _("article")
        verbose_name_plural = _("articles")

    def __str__(self) -> str:
        return self.title

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = unique_slug(Post, rendering.ascii_slug(self.title), exclude_pk=self.pk, max_length=200)
        if not (self.excerpt or "").strip():
            self.excerpt = rendering.excerpt(self.body, 220)
        if self.status == self.STATUS_PUBLISHED and self.published_at is None:
            self.published_at = timezone.now()
        self.source_hash = content_hash(self.title, self.excerpt, self.body, self.language)
        super().save(*args, **kwargs)

    @property
    def is_public(self) -> bool:
        return (
            self.status == self.STATUS_PUBLISHED
            and self.published_at is not None
            and self.published_at <= timezone.now()
        )

    def get_absolute_url(self) -> str:
        return reverse("blog:article", args=[self.slug])

    @property
    def author_label(self):
        if self.author_name:
            return self.author_name
        if self.author is not None:
            return self.author.first_name or self.author.username
        return _("Guest")

    @property
    def tag_list(self) -> list[str]:
        return [tag.strip() for tag in self.tags.split(",") if tag.strip()]

    @property
    def reference_list(self) -> list[str]:
        return [line.strip() for line in self.references.splitlines() if line.strip()]

    @property
    def reading_minutes(self) -> int:
        return rendering.reading_minutes(self.body)

    @property
    def cover_url(self) -> str:
        from .storage import media_url

        return media_url(self.cover_key)


class PostTranslation(models.Model):
    STATUS_PENDING = "pending"
    STATUS_PROCESSING = "processing"
    STATUS_READY = "ready"
    STATUS_FAILED = "failed"
    STATUS_CHOICES = [
        (STATUS_PENDING, _("Waiting")),
        (STATUS_PROCESSING, _("Translating")),
        (STATUS_READY, _("Ready")),
        (STATUS_FAILED, _("Failed")),
    ]

    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="translations")
    language = models.CharField(max_length=8, choices=settings.LANGUAGES)
    title = models.CharField(max_length=200, blank=True)
    excerpt = models.CharField(max_length=300, blank=True)
    body = models.TextField(blank=True)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True)
    # Written or corrected by an administrator; automatic runs never overwrite it.
    is_manual = models.BooleanField(default=False)
    source_hash = models.CharField(max_length=64, blank=True)
    provider = models.CharField(max_length=80, blank=True)
    error = models.CharField(max_length=400, blank=True)
    translated_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["language"]
        verbose_name = _("translation")
        constraints = [
            models.UniqueConstraint(fields=["post", "language"], name="blog_unique_post_language"),
        ]

    def __str__(self) -> str:
        return f"{self.post} [{self.language}]"

    @property
    def is_outdated(self) -> bool:
        return bool(self.source_hash) and self.source_hash != self.post.source_hash


class PostView(models.Model):
    """Views of one article on one day, in the language the reader chose."""

    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="daily_views")
    day = models.DateField(db_index=True)
    language = models.CharField(max_length=8, default="en")
    views = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["post", "day", "language"], name="blog_unique_daily_view"),
        ]


class PostComment(models.Model):
    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name="comments")
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="blog_comments",
    )
    author_name = models.CharField(max_length=80)
    body = models.TextField(max_length=1000)
    is_approved = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["created_at"]
        verbose_name = _("comment")

    def __str__(self) -> str:
        return f"{self.author_name} on {self.post}"


class Subscriber(models.Model):
    email = models.EmailField(_("email"), unique=True)
    language = models.CharField(max_length=8, choices=settings.LANGUAGES, default="en")
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = _("subscriber")

    def __str__(self) -> str:
        return self.email


class BlogSettings(models.Model):
    """The single settings row of the blog (see :meth:`load`)."""

    auto_translate = models.BooleanField(
        _("translate published articles automatically"), default=True,
    )
    accept_submissions = models.BooleanField(_("accept articles from visitors"), default=True)
    allow_comments = models.BooleanField(_("allow comments on articles"), default=True)
    notify_subscribers = models.BooleanField(
        _("email subscribers automatically when an article is published"), default=False,
        help_text=_("Off by default. Subscribers can always be emailed from an article's page."),
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = _("blog settings")
        verbose_name_plural = _("blog settings")

    @classmethod
    def load(cls) -> "BlogSettings":
        settings_row, _created = cls.objects.get_or_create(pk=1)
        return settings_row
