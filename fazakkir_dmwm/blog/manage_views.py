"""The blog's manage area: review and publishing, translations, comments,
categories, subscribers and settings. Only read-and-write staff get in."""
from __future__ import annotations

import csv

from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from core.permissions import write_required
from videos.r2_storage import StorageError

from . import content, rendering, services, storage
from .forms import ArticleForm, BlogSettingsForm, CategoryForm, TranslationForm
from .models import BlogSettings, Category, Post, PostComment, PostTranslation, Subscriber
from .views import pager_context, safe_next

PAGE_SIZE = 25
POST_ACTIONS = {
    "publish": Post.STATUS_PUBLISHED,
    "pending": Post.STATUS_PENDING,
    "draft": Post.STATUS_DRAFT,
    "archive": Post.STATUS_ARCHIVED,
}
BULK_ACTIONS = set(POST_ACTIONS) | {"feature", "unfeature", "translate", "notify", "delete"}


def _translation_progress(post: Post) -> list[dict]:
    return [
        {"code": code, "name": name, "state": content.translation_state(post, code)}
        for code, name in settings.LANGUAGES
        if code != post.language
    ]


def _translation_rows(post: Post) -> list[dict]:
    existing = {row.language: row for row in post.translations.all()} if post.pk else {}
    rows = []
    for code, name in settings.LANGUAGES:
        if code == post.language:
            continue
        row = existing.get(code)
        rows.append(
            {
                "code": code,
                "name": name,
                "row": row,
                "state": content.translation_state(post, code),
                "outdated": bool(row and row.source_hash and row.source_hash != post.source_hash),
            }
        )
    return rows


def _apply_action(request, post: Post, action: str) -> str:
    """Carry out one action on an article and return the message to show."""
    base_url = request.build_absolute_uri("/")
    if action in POST_ACTIONS:
        previous = post.status
        post.status = POST_ACTIONS[action]
        post.save()
        services.after_post_saved(
            post,
            newly_published=previous != Post.STATUS_PUBLISHED and post.status == Post.STATUS_PUBLISHED,
            base_url=base_url,
        )
        return _("Status changed to %(status)s.") % {"status": post.get_status_display()}
    if action in ("feature", "unfeature"):
        post.is_featured = action == "feature"
        post.save()
        return _("Featured articles updated.") if action == "feature" else _("Removed from featured.")
    if action == "translate":
        queued = services.schedule_translations(post)
        if queued:
            return _("Translating into %(count)s language(s). Refresh in a moment.") % {"count": len(queued)}
        return _("Every translation is already up to date.")
    if action == "notify":
        if not post.is_public:
            return _("Publish the article before sending it to subscribers.")
        count = services.notify_subscribers(post, base_url)
        if not count:
            return _("There are no active subscribers yet.")
        return _("Sending to %(count)s subscriber(s).") % {"count": count}
    if action == "delete":
        services.delete_post(post)
        return _("Article deleted.")
    raise Http404


@write_required
def home(request):
    context = {
        "stats": services.dashboard_stats(),
        "pending_posts": Post.objects.filter(status=Post.STATUS_PENDING)
        .select_related("author", "category")[:10],
        "pending_comments": PostComment.objects.filter(is_approved=False).select_related("post")[:10],
        "failed": PostTranslation.objects.filter(status=PostTranslation.STATUS_FAILED)
        .select_related("post")[:10],
        "recent": Post.objects.select_related("category").order_by("-updated_at")[:8],
        "top": Post.objects.order_by("-views")[:5],
    }
    return render(request, "blog/manage/home.html", context)


@write_required
def posts(request):
    status = request.GET.get("status", "")
    query = request.GET.get("q", "").strip()
    queryset = (
        Post.objects.select_related("category", "author")
        .prefetch_related("translations")
        .order_by("-updated_at")
    )
    if status in dict(Post.STATUS_CHOICES):
        queryset = queryset.filter(status=status)
    if query:
        queryset = queryset.filter(Q(title__icontains=query) | Q(author_name__icontains=query))
    page = Paginator(queryset, PAGE_SIZE).get_page(request.GET.get("page"))
    rows = [(post, _translation_progress(post)) for post in page]
    return render(
        request,
        "blog/manage/posts.html",
        {
            "page": page,
            "rows": rows,
            "status": status,
            "query": query,
            "status_choices": Post.STATUS_CHOICES,
            **pager_context(request, page),
        },
    )


@write_required
def post_form(request, pk: int | None = None):
    post = get_object_or_404(Post, pk=pk) if pk else Post(author=request.user)
    previous_status = post.status if pk else None
    if request.method == "POST":
        form = ArticleForm(request.POST, request.FILES, instance=post, staff=True)
        if form.is_valid():
            article = form.save(commit=False)
            if article.author_id is None:
                article.author = request.user
            try:
                old_cover = services.replace_cover(
                    article, form.cover_payload, form.cleaned_data.get("clear_cover")
                )
            except StorageError:
                form.add_error("cover", _("The picture could not be saved. Try again."))
            else:
                newly_published = (
                    previous_status != Post.STATUS_PUBLISHED
                    and article.status == Post.STATUS_PUBLISHED
                )
                article.save()
                if old_cover:
                    storage.delete_cover(old_cover)
                services.after_post_saved(
                    article,
                    newly_published=newly_published,
                    base_url=request.build_absolute_uri("/"),
                )
                messages.success(request, _("Article saved."))
                return redirect("blog:manage_post_edit", pk=article.pk)
    else:
        form = ArticleForm(instance=post, staff=True)
    return render(
        request,
        "blog/manage/post_form.html",
        {
            "form": form,
            "post": post if pk else None,
            "translation_rows": _translation_rows(post) if pk else [],
        },
    )


@write_required
@require_POST
def post_action(request, pk: int, action: str):
    if action not in BULK_ACTIONS:
        raise Http404
    post = get_object_or_404(Post, pk=pk)
    message = _apply_action(request, post, action)
    messages.success(request, message)
    if action == "delete":
        return redirect("blog:manage_posts")
    return redirect(safe_next(request, reverse("blog:manage_post_edit", args=[post.pk])))


@write_required
@require_POST
def posts_bulk(request):
    action = request.POST.get("action", "")
    if action not in BULK_ACTIONS:
        raise Http404
    ids = [int(value) for value in request.POST.getlist("ids") if value.isdigit()]
    count = 0
    for post in Post.objects.filter(pk__in=ids):
        _apply_action(request, post, action)
        count += 1
    if count:
        messages.success(request, _("%(count)s article(s) updated.") % {"count": count})
    return redirect(safe_next(request, reverse("blog:manage_posts")))


@write_required
@require_POST
def translate_all(request):
    count = services.schedule_all_translations()
    if count:
        messages.success(request, _("Translating %(count)s article language(s) in the background.") % {"count": count})
    else:
        messages.info(request, _("Every published article is already translated."))
    return redirect("blog:manage_home")


@write_required
def post_translation(request, pk: int, language: str):
    post = get_object_or_404(Post, pk=pk)
    if language == post.language or language not in content.language_codes():
        raise Http404
    row = PostTranslation.objects.filter(post=post, language=language).first() or PostTranslation(
        post=post, language=language
    )
    back = reverse("blog:manage_post_edit", args=[post.pk])
    if request.method == "POST":
        if request.POST.get("action") == "retranslate":
            queued = services.schedule_translations(post, languages=[language], force=True)
            if queued:
                messages.success(request, _("Translation queued. Refresh this page in a moment."))
            else:
                messages.info(request, _("This translation is already being made."))
            return redirect("blog:manage_translation", pk=post.pk, language=language)
        form = TranslationForm(request.POST, instance=row)
        if form.is_valid():
            translation = form.save(commit=False)
            translation.is_manual = True
            translation.status = PostTranslation.STATUS_READY
            translation.provider = "manual"
            translation.source_hash = post.source_hash
            translation.translated_at = timezone.now()
            translation.error = ""
            translation.save()
            messages.success(request, _("Translation saved. Automatic translation will no longer replace it."))
            return redirect(back)
    else:
        form = TranslationForm(instance=row)
    return render(
        request,
        "blog/manage/translation.html",
        {
            "post": post,
            "language": language,
            "row": row,
            "form": form,
            "language_name": dict(settings.LANGUAGES).get(language, language),
            "state": content.translation_state(post, language),
            "source_html": rendering.render_html(post.body),
            "back": back,
        },
    )


@write_required
def comments(request):
    state = request.GET.get("state", "pending")
    queryset = PostComment.objects.select_related("post").order_by("-created_at")
    if state == "pending":
        queryset = queryset.filter(is_approved=False)
    elif state == "approved":
        queryset = queryset.filter(is_approved=True)
    page = Paginator(queryset, PAGE_SIZE).get_page(request.GET.get("page"))
    return render(
        request,
        "blog/manage/comments.html",
        {"page": page, "state": state, **pager_context(request, page)},
    )


@write_required
@require_POST
def comment_action(request, pk: int, action: str):
    comment = get_object_or_404(PostComment, pk=pk)
    if action == "approve":
        comment.is_approved = True
        comment.save(update_fields=["is_approved"])
        messages.success(request, _("Comment approved."))
    elif action == "reject":
        comment.is_approved = False
        comment.save(update_fields=["is_approved"])
        messages.success(request, _("Comment hidden."))
    elif action == "delete":
        comment.delete()
        messages.success(request, _("Comment deleted."))
    else:
        raise Http404
    return redirect(safe_next(request, reverse("blog:manage_comments")))


@write_required
def categories(request):
    return render(
        request,
        "blog/manage/categories.html",
        {"categories": services.categories_with_counts()},
    )


@write_required
def category_form(request, pk: int | None = None):
    category = get_object_or_404(Category, pk=pk) if pk else None
    previous_name = category.name if category else None
    if request.method == "POST":
        form = CategoryForm(request.POST, instance=category)
        if form.is_valid():
            saved = form.save()
            if saved.name != previous_name:
                services.schedule_category_names(saved)
            messages.success(request, _("Category saved."))
            return redirect("blog:manage_categories")
    else:
        form = CategoryForm(instance=category)
    return render(
        request,
        "blog/manage/form.html",
        {
            "form": form,
            "title": _("Edit category") if category else _("New category"),
            "intro": _("The name is translated into the other languages automatically."),
            "back": reverse("blog:manage_categories"),
        },
    )


@write_required
@require_POST
def category_delete(request, pk: int):
    category = get_object_or_404(Category, pk=pk)
    category.delete()
    messages.success(request, _("Category deleted. Its articles are kept without a category."))
    return redirect("blog:manage_categories")


@write_required
def subscribers(request):
    if request.GET.get("export") == "csv":
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="blog-subscribers.csv"'
        writer = csv.writer(response)
        writer.writerow(["email", "language", "active", "subscribed"])
        for subscriber in Subscriber.objects.order_by("created_at"):
            writer.writerow(
                [
                    subscriber.email,
                    subscriber.language,
                    "yes" if subscriber.is_active else "no",
                    subscriber.created_at.date().isoformat(),
                ]
            )
        return response
    query = request.GET.get("q", "").strip()
    queryset = Subscriber.objects.order_by("-created_at")
    if query:
        queryset = queryset.filter(email__icontains=query)
    page = Paginator(queryset, PAGE_SIZE).get_page(request.GET.get("page"))
    return render(
        request,
        "blog/manage/subscribers.html",
        {"page": page, "query": query, **pager_context(request, page)},
    )


@write_required
@require_POST
def subscriber_delete(request, pk: int):
    get_object_or_404(Subscriber, pk=pk).delete()
    messages.success(request, _("Subscriber removed."))
    return redirect(safe_next(request, reverse("blog:manage_subscribers")))


@write_required
def settings_view(request):
    config = BlogSettings.load()
    if request.method == "POST":
        form = BlogSettingsForm(request.POST, instance=config)
        if form.is_valid():
            form.save()
            messages.success(request, _("Settings saved."))
            return redirect("blog:manage_settings")
    else:
        form = BlogSettingsForm(instance=config)
    return render(
        request,
        "blog/manage/form.html",
        {
            "form": form,
            "title": _("Blog settings"),
            "intro": _("These options apply to the whole blog."),
            "back": reverse("blog:manage_home"),
        },
    )
