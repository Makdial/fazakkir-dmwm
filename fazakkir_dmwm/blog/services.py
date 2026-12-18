"""Blog rules shared by the public pages and the manage area."""
from __future__ import annotations

from django.db import transaction
from django.db.models import Count, F, Q, Sum
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from core.permissions import user_can_write

from . import newsletter, storage, tasks
from .content import language_codes
from .models import (
    BlogSettings,
    Category,
    Post,
    PostComment,
    PostTranslation,
    PostView,
    Subscriber,
)

VIEWED_KEY = "blog_viewed_posts"
VIEWED_LIMIT = 200
SORT_CHOICES = [
    ("newest", _("Newest")),
    ("most_read", _("Most read")),
    ("oldest", _("Oldest")),
    ("title", _("Title A–Z")),
]
SORT_ORDERS = {
    "newest": ("-published_at", "-created_at"),
    "most_read": ("-views", "-published_at"),
    "oldest": ("published_at", "created_at"),
    "title": ("title",),
}


def public_posts():
    return (
        Post.objects.visible()
        .select_related("category", "author")
        .prefetch_related("translations")
    )


def can_see(post: Post, user) -> bool:
    """Public articles are open to everyone; drafts and reviews only to their author and staff."""
    if post.is_public:
        return True
    if not user.is_authenticated:
        return False
    return post.author_id == user.pk or user_can_write(user)


def record_view(request, post: Post, language: str) -> None:
    """Count one view per article per reader session, and keep daily totals per language."""
    seen = list(request.session.get(VIEWED_KEY, []))
    if post.pk in seen:
        return
    request.session[VIEWED_KEY] = (seen + [post.pk])[-VIEWED_LIMIT:]
    Post.objects.filter(pk=post.pk).update(views=F("views") + 1)
    row, _created = PostView.objects.get_or_create(
        post=post, day=timezone.localdate(), language=language
    )
    PostView.objects.filter(pk=row.pk).update(views=F("views") + 1)


def search_posts(queryset, query: str):
    """Match the query in every language the article is written or translated into."""
    query = query.strip()
    if not query:
        return queryset
    return queryset.filter(
        Q(title__icontains=query)
        | Q(excerpt__icontains=query)
        | Q(body__icontains=query)
        | Q(tags__icontains=query)
        | Q(translations__title__icontains=query)
        | Q(translations__excerpt__icontains=query)
        | Q(translations__body__icontains=query)
    ).distinct()


def sort_posts(queryset, sort: str):
    return queryset.order_by(*SORT_ORDERS.get(sort, SORT_ORDERS["newest"]))


def categories_with_counts():
    now = timezone.now()
    return Category.objects.annotate(
        total=Count(
            "posts",
            filter=Q(posts__status=Post.STATUS_PUBLISHED, posts__published_at__lte=now),
        )
    )


def featured_posts(limit: int = 3):
    return public_posts().filter(is_featured=True)[:limit]


def most_read_posts(limit: int = 5):
    return public_posts().order_by("-views", "-published_at")[:limit]


def related_posts(post: Post, limit: int = 3) -> list[Post]:
    base = public_posts().exclude(pk=post.pk)
    related = list(base.filter(category_id=post.category_id)[:limit]) if post.category_id else []
    if len(related) < limit:
        related += list(base.exclude(pk__in=[item.pk for item in related])[: limit - len(related)])
    return related


def subscribe(email: str, language: str) -> Subscriber:
    subscriber, _created = Subscriber.objects.update_or_create(
        email=email.strip().lower(),
        defaults={"language": language, "is_active": True},
    )
    return subscriber


def unsubscribe(email: str) -> bool:
    return Subscriber.objects.filter(email=email.strip().lower()).update(is_active=False) > 0


def comments_open(post: Post) -> bool:
    return post.allow_comments and BlogSettings.load().allow_comments


def add_comment(post: Post, user, author_name: str, body: str) -> PostComment:
    """A comment waits for an administrator before anyone else can see it."""
    return PostComment.objects.create(
        post=post,
        user=user if user.is_authenticated else None,
        author_name=author_name.strip(),
        body=body.strip(),
        is_approved=False,
    )


def queue_translations(post: Post, languages=None, force: bool = False) -> list[str]:
    """Mark the translations that need work as waiting; returns their language codes.

    A translation that is already up to date is left alone. Translations an
    administrator wrote by hand are only replaced when ``force`` is set.
    """
    now = timezone.now()
    targets = languages or [code for code in language_codes() if code != post.language]
    queued: list[str] = []
    for language in targets:
        if language == post.language:
            continue
        row, _created = PostTranslation.objects.get_or_create(post=post, language=language)
        if row.is_manual and not force:
            continue
        if row.status == PostTranslation.STATUS_PROCESSING and row.updated_at >= tasks.stale_before():
            continue
        if (
            row.status == PostTranslation.STATUS_READY
            and row.source_hash == post.source_hash
            and not force
        ):
            continue
        PostTranslation.objects.filter(pk=row.pk).update(
            status=PostTranslation.STATUS_PENDING, error="", updated_at=now, is_manual=False
        )
        queued.append(language)
    return queued


def schedule_translations(post: Post, languages=None, force: bool = False) -> list[str]:
    queued = queue_translations(post, languages, force)
    if queued:
        post_id = post.pk
        transaction.on_commit(lambda: tasks.spawn(tasks.run_translations, post_id, queued))
    return queued


def schedule_all_translations() -> int:
    """Queue every missing or outdated translation of every published article, one background run."""
    jobs = []
    for post in Post.objects.filter(status=Post.STATUS_PUBLISHED):
        queued = queue_translations(post)
        if queued:
            jobs.append((post.pk, queued))
    if jobs:
        transaction.on_commit(lambda: tasks.spawn(tasks.run_batch, jobs))
    return sum(len(languages) for _post_id, languages in jobs)


def schedule_category_names(category: Category) -> None:
    category_id = category.pk
    transaction.on_commit(lambda: tasks.spawn(tasks.run_category_names, category_id))


def notify_subscribers(post: Post, base_url: str) -> int:
    """Start e-mailing an article to every active subscriber. Returns how many will receive it."""
    count = Subscriber.objects.filter(is_active=True).count()
    if count and post.is_public:
        tasks.spawn(newsletter.send_newsletter, post.pk, base_url)
    return count


def after_post_saved(post: Post, *, newly_published: bool = False, base_url: str = "") -> None:
    """Translate a published article and, when enabled, announce it to subscribers."""
    if post.status != Post.STATUS_PUBLISHED:
        return
    config = BlogSettings.load()
    if config.auto_translate:
        schedule_translations(post)
    if newly_published and config.notify_subscribers and base_url:
        notify_subscribers(post, base_url)


def replace_cover(post: Post, payload, clear: bool) -> str:
    """Store a new picture for an article, or remove the current one.

    Returns the key of the picture that is no longer used. Delete it once the
    article has been saved.
    """
    previous = post.cover_key
    if payload is not None:
        data, extension = payload
        post.cover_key = storage.store_cover(data, extension)
    elif clear:
        post.cover_key = ""
    return previous if previous and previous != post.cover_key else ""


def delete_post(post: Post) -> None:
    key = post.cover_key
    post.delete()
    storage.delete_cover(key)


def dashboard_stats() -> dict:
    posts = Post.objects.all()
    totals = posts.aggregate(views=Sum("views"))
    return {
        "published": posts.filter(status=Post.STATUS_PUBLISHED).count(),
        "pending": posts.filter(status=Post.STATUS_PENDING).count(),
        "drafts": posts.filter(status=Post.STATUS_DRAFT).count(),
        "views": totals["views"] or 0,
        "subscribers": Subscriber.objects.filter(is_active=True).count(),
        "comments": PostComment.objects.filter(is_approved=False).count(),
        "failed": PostTranslation.objects.filter(status=PostTranslation.STATUS_FAILED).count(),
    }
