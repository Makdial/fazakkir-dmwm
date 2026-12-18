"""Public pages of the blog: reading, writing, comments, subscriptions and feeds."""
from __future__ import annotations

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.feedgenerator import Rss201rev2Feed
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from core.permissions import get_profile, login_required, user_can_write
from videos.r2_storage import StorageError

from . import content, newsletter, rendering, services, storage
from .content import language_codes
from .forms import ArticleForm, CommentForm, SubscribeForm
from .models import BlogSettings, Category, Post

PAGE_SIZE = 12


def safe_next(request, default: str) -> str:
    target = request.POST.get("next", "")
    if target and url_has_allowed_host_and_scheme(
        target, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return target
    return default


def _cards(posts, language: str) -> list:
    return [
        (
            post,
            content.localize(post, language),
            post.category.label(language) if post.category_id else "",
        )
        for post in posts
    ]


def page_url(request, number: int) -> str:
    query = request.GET.copy()
    query["page"] = number
    return f"{request.path}?{query.urlencode()}"


def pager_context(request, page) -> dict:
    return {
        "prev_url": page_url(request, page.previous_page_number()) if page.has_previous() else "",
        "next_url": page_url(request, page.next_page_number()) if page.has_next() else "",
    }


def _category_items(language: str) -> list:
    return [
        (category, category.label(language), category.total)
        for category in services.categories_with_counts()
    ]


def _listing(request, posts, language: str, *, heading: str, intro: str = "", extra=None):
    query = request.GET.get("q", "").strip()
    sort = request.GET.get("sort", "newest")
    if sort not in dict(services.SORT_CHOICES):
        sort = "newest"
    ordered = services.sort_posts(services.search_posts(posts, query), sort)
    paginator = Paginator(ordered, PAGE_SIZE)
    page = paginator.get_page(request.GET.get("page"))
    context = {
        "heading": heading,
        "intro": intro,
        "query": query,
        "sort": sort,
        "sort_choices": services.SORT_CHOICES,
        "page": page,
        "total": paginator.count,
        **pager_context(request, page),
        "cards": _cards(page.object_list, language),
        "language": language,
        "categories": _category_items(language),
        "most_read": _cards(services.most_read_posts(5), language),
        "subscribe_form": SubscribeForm(initial={"language": language}),
    }
    context.update(extra or {})
    return render(request, "blog/list.html", context)


def index(request):
    language = content.list_language(request)
    query = request.GET.get("q", "").strip()
    posts = services.public_posts()
    if not query and request.GET.get("page") in (None, "", "1") and request.GET.get("sort") in (None, "", "newest"):
        featured = _cards(services.featured_posts(3), language)
    else:
        featured = []
    return _listing(
        request,
        posts,
        language,
        heading=_("Fazakkir Blog"),
        intro=_("Explore Knowledge, Discover Wisdom"),
        extra={"is_index": True, "featured": featured},
    )


def category(request, slug: str):
    category_obj = get_object_or_404(Category, slug=slug)
    language = content.list_language(request)
    return _listing(
        request,
        services.public_posts().filter(category=category_obj),
        language,
        heading=category_obj.label(language),
        intro=category_obj.description,
        extra={"category": category_obj, "feed_url": reverse("blog:category_feed", args=[category_obj.slug])},
    )


def author(request, username: str):
    user = get_object_or_404(get_user_model(), username=username)
    language = content.list_language(request)
    name = user.first_name or user.username
    return _listing(
        request,
        services.public_posts().filter(author=user),
        language,
        heading=name,
        intro=_("Articles by %(name)s") % {"name": name},
        extra={"author_user": user},
    )


def _language_options(post: Post, active: str, request) -> list[dict]:
    options = []
    for code, name in settings.LANGUAGES:
        state = content.translation_state(post, code)
        options.append(
            {
                "code": code,
                "name": name,
                "state": state,
                "active": code == active,
                "url": f"{request.path}?lang={code}",
            }
        )
    return options


def article(request, slug: str):
    post = get_object_or_404(
        Post.objects.select_related("category", "author").prefetch_related("translations"),
        slug=slug,
    )
    if not services.can_see(post, request.user):
        raise Http404

    language = content.choose_language(request, post)
    text = content.localize(post, language)
    rendered = rendering.render(text.body)
    if post.is_public:
        services.record_view(request, post, language)

    wanted = request.GET.get("lang") or getattr(request, "LANGUAGE_CODE", "")
    translating = (
        wanted in language_codes()
        and wanted != text.language
        and content.translation_state(post, wanted) == "working"
    )
    translation_note = ""
    if text.translated:
        row = content.translation_map(post).get(text.language)
        translation_note = "manual" if row is not None and row.is_manual else "automatic"
    can_manage = user_can_write(request.user)
    context = {
        "post": post,
        "text": text,
        "body_html": rendered.html,
        "headings": rendered.headings if len(rendered.headings) >= 3 else [],
        "reading_minutes": rendering.reading_minutes(text.body),
        "category_label": post.category.label(text.language) if post.category_id else "",
        "language_options": _language_options(post, text.language, request),
        "translating": translating,
        "translation_note": translation_note,
        "related": _cards(services.related_posts(post), language),
        "comments": post.comments.filter(is_approved=True),
        "comment_form": CommentForm(),
        "comments_open": services.comments_open(post),
        "subscribe_form": SubscribeForm(initial={"language": text.language}),
        "can_manage": can_manage,
        "can_edit_own": post.author_id == request.user.pk
        and post.status in (Post.STATUS_DRAFT, Post.STATUS_PENDING),
        "share_url": request.build_absolute_uri(),
        "references": post.reference_list,
        "tags": post.tag_list,
        "language": language,
    }
    return render(request, "blog/article.html", context)


@login_required
@require_POST
def add_comment(request, slug: str):
    post = get_object_or_404(services.public_posts(), slug=slug)
    if not services.comments_open(post):
        raise Http404
    form = CommentForm(request.POST)
    if form.is_valid():
        services.add_comment(post, request.user, form.cleaned_data["author_name"], form.cleaned_data["body"])
        messages.success(request, _("Thank you. Your comment will appear once an administrator has approved it."))
    else:
        messages.error(request, _("Please check your comment and try again."))
    return redirect(post.get_absolute_url() + "#comments")


@login_required
def write(request):
    return _article_form(request, None)


@login_required
def edit_own(request, pk: int):
    post = get_object_or_404(Post, pk=pk, author=request.user)
    if post.status not in (Post.STATUS_DRAFT, Post.STATUS_PENDING):
        messages.info(request, _("Published articles can only be changed by an administrator."))
        return redirect("blog:my_articles")
    return _article_form(request, post)


def _article_form(request, post):
    staff = user_can_write(request.user)
    if post is None and not (BlogSettings.load().accept_submissions or staff):
        messages.info(request, _("New articles are not accepted at the moment."))
        return redirect("blog:index")

    article = post or Post(author=request.user)
    if request.method == "POST":
        form = ArticleForm(request.POST, request.FILES, instance=article, staff=False)
        if form.is_valid():
            return _save_article(request, form, article, staff)
    elif post is None:
        profile_guest = get_profile(request.user).is_guest
        default_name = "" if profile_guest else (request.user.get_full_name() or request.user.username)
        form = ArticleForm(
            instance=article,
            staff=False,
            initial={"author_name": default_name, "language": content.list_language(request)},
        )
    else:
        form = ArticleForm(instance=article, staff=False)
    return render(request, "blog/write.html", {"form": form, "post": post, "staff": staff})


def _save_article(request, form, article, staff: bool):
    previous_status = article.status if article.pk else None
    article = form.save(commit=False)
    if article.author_id is None:
        article.author = request.user
    if request.POST.get("action") == "draft":
        article.status = Post.STATUS_DRAFT
    else:
        article.status = Post.STATUS_PUBLISHED if staff else Post.STATUS_PENDING

    try:
        old_cover = services.replace_cover(article, form.cover_payload, form.cleaned_data.get("clear_cover"))
    except StorageError:
        form.add_error("cover", _("The picture could not be saved. Try again."))
        return render(
            request,
            "blog/write.html",
            {"form": form, "post": article if article.pk else None, "staff": staff},
        )

    newly_published = previous_status != Post.STATUS_PUBLISHED and article.status == Post.STATUS_PUBLISHED
    article.save()
    if old_cover:
        storage.delete_cover(old_cover)
    services.after_post_saved(
        article, newly_published=newly_published, base_url=request.build_absolute_uri("/")
    )

    if article.status == Post.STATUS_PUBLISHED:
        messages.success(request, _("Your article is published."))
        return redirect(article.get_absolute_url())
    if article.status == Post.STATUS_PENDING:
        messages.success(request, _("Thank you. An administrator will review your article before it is published."))
    else:
        messages.success(request, _("Draft saved. You can finish it later."))
    return redirect("blog:my_articles")


@login_required
def my_articles(request):
    posts = (
        Post.objects.filter(author=request.user)
        .select_related("category")
        .order_by("-updated_at")
    )
    return render(request, "blog/my_articles.html", {"posts": posts, "language": content.list_language(request)})


@require_POST
def subscribe(request):
    form = SubscribeForm(request.POST)
    if form.is_valid():
        language = form.cleaned_data["language"] or content.list_language(request)
        services.subscribe(form.cleaned_data["email"], language)
        messages.success(request, _("Thank you. You will receive an e-mail when new articles are published."))
    else:
        messages.error(request, _("Please enter a valid e-mail address."))
    return redirect(safe_next(request, reverse("blog:index")))


def unsubscribe(request, token: str):
    email = newsletter.unsubscribe_email(token)
    if request.method == "POST" and email:
        services.unsubscribe(email)
        return render(request, "blog/unsubscribed.html", {"done": True, "valid": True})
    return render(request, "blog/unsubscribed.html", {"done": False, "valid": email is not None, "token": token})


def feed(request):
    return _feed(request, None)


def category_feed(request, slug: str):
    return _feed(request, get_object_or_404(Category, slug=slug))


def _feed(request, category_obj):
    language = content.list_language(request)
    posts = services.public_posts().order_by("-published_at")
    if category_obj is not None:
        posts = posts.filter(category=category_obj)
        title = f"Fazakkir Blog - {category_obj.label(language)}"
    else:
        title = "Fazakkir Blog"
    rss = Rss201rev2Feed(
        title=title,
        link=request.build_absolute_uri(reverse("blog:index")),
        description=_("Latest articles from the Fazakkir blog"),
        language=language,
    )
    for post in posts[:30]:
        text = content.localize(post, language)
        url = request.build_absolute_uri(post.get_absolute_url())
        if text.translated:
            url += f"?lang={language}"
        rss.add_item(
            title=text.title,
            link=url,
            description=text.excerpt,
            unique_id=url,
            pubdate=post.published_at,
            categories=[post.category.label(language)] if post.category_id else [],
        )
    return HttpResponse(rss.writeString("utf-8"), content_type="application/rss+xml; charset=utf-8")


def media(request, key: str):
    body, content_type = storage.read_media(key)
    response = HttpResponse(body, content_type=content_type)
    response["Cache-Control"] = "public, max-age=86400"
    return response
