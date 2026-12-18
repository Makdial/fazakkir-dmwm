"""What a reader sees: an article or a list in the language they asked for.

A reader gets the language in ?lang=xx when present, otherwise the language of
the site. When no translation is ready yet, the article's own language is shown
and the page says so.
"""
from __future__ import annotations

from dataclasses import dataclass

from django.conf import settings

from .models import Post, PostTranslation


def language_codes() -> list[str]:
    return [code for code, _name in settings.LANGUAGES]


@dataclass(frozen=True)
class Localized:
    title: str
    excerpt: str
    body: str
    language: str
    translated: bool


def translation_map(post: Post) -> dict[str, PostTranslation]:
    return {row.language: row for row in post.translations.all()}


def readable_languages(post: Post) -> list[str]:
    """Every language the article can be read in right now, in site order."""
    ready = {
        row.language
        for row in post.translations.all()
        if row.status == PostTranslation.STATUS_READY and row.body
    }
    ready.add(post.language)
    return [code for code in language_codes() if code in ready]


def list_language(request) -> str:
    requested = request.GET.get("lang", "")
    if requested in language_codes():
        return requested
    return getattr(request, "LANGUAGE_CODE", "") or "en"


def choose_language(request, post: Post) -> str:
    available = readable_languages(post)
    requested = request.GET.get("lang", "")
    for code in (requested, getattr(request, "LANGUAGE_CODE", "")):
        if code in available:
            return code
    return post.language


def localize(post: Post, language: str) -> Localized:
    if language != post.language:
        row = translation_map(post).get(language)
        if row is not None and row.status == PostTranslation.STATUS_READY and row.body:
            return Localized(
                row.title or post.title,
                row.excerpt or post.excerpt,
                row.body,
                language,
                True,
            )
    return Localized(post.title, post.excerpt, post.body, post.language, False)


def translation_state(post: Post, language: str) -> str:
    """ready, working, failed or none: how far a language has got for an article."""
    if language == post.language:
        return "ready"
    row = translation_map(post).get(language)
    if row is None:
        return "none"
    if row.status == PostTranslation.STATUS_READY and row.body:
        return "ready"
    if row.status in (PostTranslation.STATUS_PENDING, PostTranslation.STATUS_PROCESSING):
        return "working"
    if row.status == PostTranslation.STATUS_FAILED:
        return "failed"
    return "none"
