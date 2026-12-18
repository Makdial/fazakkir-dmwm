"""Background work for the blog: article translations and category names.

Work runs in a daemon thread so that a request does not wait for several AI
calls. Every task is safe to run twice: a translation is claimed before it
starts, and a job that stopped (for example, when the server restarted) is taken
over once its last update is older than JOB_STALE_MINUTES.
"""
from __future__ import annotations

import logging
import threading
from datetime import timedelta

from django.conf import settings
from django.db import close_old_connections
from django.db.models import Q
from django.utils import timezone

from . import translation
from .models import Category, Post, PostTranslation

logger = logging.getLogger(__name__)


def spawn(func, *args) -> None:
    """Run ``func(*args)`` in a background thread."""

    def run() -> None:
        try:
            func(*args)
        except Exception:  # noqa: BLE001 - a failed job must not take the server down
            logger.exception("Blog background task %s failed", func.__name__)
        finally:
            close_old_connections()

    threading.Thread(target=run, name=f"blog-{func.__name__}", daemon=True).start()


def stale_before():
    return timezone.now() - timedelta(minutes=settings.JOB_STALE_MINUTES)


def claim(translation_pk: int) -> bool:
    """Mark a translation as being worked on. False when another run already has it."""
    now = timezone.now()
    claimable = Q(status__in=[PostTranslation.STATUS_PENDING, PostTranslation.STATUS_FAILED]) | Q(
        status=PostTranslation.STATUS_PROCESSING, updated_at__lt=stale_before()
    )
    updated = (
        PostTranslation.objects.filter(pk=translation_pk)
        .filter(claimable)
        .update(status=PostTranslation.STATUS_PROCESSING, error="", updated_at=now)
    )
    return updated == 1


def run_translations(post_id: int, languages: list[str]) -> None:
    post = Post.objects.filter(pk=post_id).first()
    if post is None:
        return
    for language in languages:
        row = PostTranslation.objects.filter(post=post, language=language).first()
        if row is None or not claim(row.pk):
            continue
        source_hash = post.source_hash
        try:
            result = translation.translate_article(
                post.title, post.excerpt, post.body, post.language, language
            )
        except Exception as exc:  # noqa: BLE001 - recorded on the translation for the admin
            logger.warning("Translating %s into %s failed: %s", post.slug, language, exc)
            PostTranslation.objects.filter(pk=row.pk).update(
                status=PostTranslation.STATUS_FAILED,
                error=str(exc)[:400],
                updated_at=timezone.now(),
            )
            continue
        now = timezone.now()
        PostTranslation.objects.filter(pk=row.pk).update(
            title=result["title"],
            excerpt=result["excerpt"],
            body=result["body"],
            status=PostTranslation.STATUS_READY,
            provider=result["provider"],
            source_hash=source_hash,
            translated_at=now,
            error="",
            updated_at=now,
        )


def run_batch(jobs: list[tuple[int, list[str]]]) -> None:
    for post_id, languages in jobs:
        run_translations(post_id, languages)


def run_category_names(category_id: int) -> None:
    category = Category.objects.filter(pk=category_id).first()
    if category is None:
        return
    names = dict(category.names or {})
    for code, _name in settings.LANGUAGES:
        if code == category.language:
            continue
        try:
            values, _provider = translation.translate_texts([category.name], category.language, code)
        except Exception:  # noqa: BLE001 - the English name is shown instead
            logger.warning("Translating the category %s into %s failed", category.name, code)
            continue
        names[code] = values[0].strip()[:80]
    Category.objects.filter(pk=category.pk).update(names=names)
