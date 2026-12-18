"""Views for the administrator dashboard.

The dashboard groups the things an administrator needs in one place: the media
library, the users, the comments and how much room is left in the storage.
Deletes here reuse the existing ``videos`` endpoints so every removal is
reflected in the database and in Cloudflare R2.
"""
from __future__ import annotations

import datetime
import json
import logging

from django.utils import timezone

from django.contrib import messages
from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Count, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext, gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from core.permissions import read_required, write_required
from videos import r2_storage
from videos.audio_tasks import (
    audio_sweep_status,
    eligible_audio_queryset,
    start_audio_sweep,
)
from videos.models import Category, Comment, Orator, OratorAlbum, OratorPhoto, Video
from videos.transcription import (
    audio_sweep_status as subtitle_sweep_status,
    subtitle_progress,
    start_subtitle_sweep,
)

from .models import ActivityLog, StorageMonitor
from accounts.models import Profile
from .notifications import send_test_email
from .worldmap import pins_for
from .storage import build_report, check_and_notify, format_bytes

logger = logging.getLogger(__name__)


def _audio_badge(video) -> tuple[str, str]:
    """Return ``(label, css_class)`` describing a video's MP3 state."""
    if video.has_audio:
        return _("Ready"), "badge-ok"
    if video.audio_status == "processing":
        return _("Generating"), "badge-warning"
    if video.audio_status == "failed":
        return _("Failed"), "badge-critical"
    if video.audio_status == "none":
        return _("No audio track"), "muted"
    return _("Not generated"), "muted"


def _caption_badge(video) -> tuple[str, str]:
    """Return ``(label, css_class)`` describing a video's captions.

    The languages are named, so the dashboard shows what a video actually has
    rather than only that something happened.
    """
    codes = sorted(
        code for code in video.subtitle_tracks.values_list("language_code", flat=True)
    )
    if codes:
        # Lyrics ride along with the source language, so list them last.
        named = [code for code in codes if code != "lyrics"]
        if "lyrics" in codes:
            named.append(_("lyrics"))
        return ", ".join(named), "badge-ok"
    if video.auto_subtitle_status == "processing":
        return _("Working"), "badge-warning"
    if video.auto_subtitle_status == "failed":
        return _("Failed"), "badge-critical"
    return _("None"), "muted"


def _to_int(value, default: int) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _gb_to_bytes(value, default: int) -> int:
    """Interpret a user supplied value as a number of gigabytes."""
    try:
        gigabytes = float(str(value).strip())
    except (TypeError, ValueError):
        return default
    if gigabytes <= 0:
        return default
    return int(gigabytes * 1024 ** 3)


@read_required
def home(request):
    # Measure *and* refresh the alert state whenever an administrator looks at
    # the dashboard, so freeing space re-arms the email notification.
    report = check_and_notify()
    monitor = StorageMonitor.load()

    stats = {
        "videos": Video.objects.count(),
        "users": User.objects.exclude(profile__is_guest=True).count(),
        "comments": Comment.objects.count(),
        "objects": report.object_count,
        "photos": OratorPhoto.objects.count(),
    }

    orators = Orator.objects.annotate(
        album_count=Count("albums", distinct=True),
        photo_count=Count("albums__photos", distinct=True),
    ).order_by("order", "name")

    return render(
        request,
        "dashboard/home.html",
        {
            "report": report,
            "monitor": monitor,
            "stats": stats,
            "orators": orators,
            "top_videos": report.videos[:8],
            "media_used_display": format_bytes(report.media_used),
            "media_quota_display": format_bytes(report.media_quota),
            "access_choices": Profile.Access.choices,
            "media_free_display": format_bytes(report.media_free),
            "db_quota_display": format_bytes(report.db_quota),
            "db_free_display": format_bytes(report.db_free),
            "orphan_display": format_bytes(report.orphan_bytes),
            "quota_gb": round(report.media_quota / 1024 ** 3, 2),
            "db_quota_gb": round(report.db_quota / 1024 ** 3, 2),
            "active_tab": "home",
        },
    )


@read_required
def video_manage(request):
    report = build_report()
    query = (request.GET.get("q") or "").strip()

    videos = Video.objects.select_related("user").annotate(
        comment_total=Count("comments")
    )
    if query:
        videos = videos.filter(
            Q(title__icontains=query) | Q(user__username__icontains=query)
        )

    rows = []
    for video in videos:
        paths = [video.file_id, video.thumbnail_file_id, video.audio_file_id]
        total = sum(report.sizes.get(path, 0) for path in paths if path)
        audio_label, audio_class = _audio_badge(video)
        caption_label, caption_class = _caption_badge(video)
        rows.append(
            {
                "video": video,
                "bytes": total,
                "size_display": format_bytes(total),
                "comment_total": video.comment_total,
                "audio_label": audio_label,
                "audio_class": audio_class,
                "caption_label": caption_label,
                "caption_class": caption_class,
            }
        )

    return render(
        request,
        "dashboard/videos.html",
        {
            "report": report,
            "rows": rows,
            "query": query,
            "total_videos": len(rows),
            "missing_audio": eligible_audio_queryset().count(),
            "no_audio_count": Video.objects.filter(audio_status="none").count(),
            "active_tab": "videos",
        },
    )


@read_required
def video_order(request):
    """Let an administrator arrange the order of the home page.

    The rows are listed in exactly the order visitors see, so what is dragged
    here is what everybody gets.
    """
    videos = Video.objects.all()
    return render(
        request,
        "dashboard/order.html",
        {
            "videos": videos,
            "total_videos": videos.count(),
            "active_tab": "order",
        },
    )


@write_required
@require_POST
def video_order_save(request):
    """Store the order the administrator dropped the rows into."""
    try:
        payload = json.loads(request.body or "[]")
    except (TypeError, ValueError):
        payload = None

    if not isinstance(payload, list) or not payload:
        return JsonResponse(
            {"success": False, "error": _("Nothing to reorder.")}, status=400
        )

    # Only rows that really exist may be numbered, and each at most once, so a
    # hand-written request cannot renumber a video that was not on the page.
    by_id = {str(video.id): video for video in Video.objects.all()}
    ordered = []
    seen = set()
    for raw in payload:
        key = str(raw)
        if key in by_id and key not in seen:
            seen.add(key)
            ordered.append(by_id[key])

    if not ordered:
        return JsonResponse(
            {"success": False, "error": _("Nothing to reorder.")}, status=400
        )

    with transaction.atomic():
        for index, video in enumerate(ordered, start=1):
            if video.position != index:
                video.position = index
                video.save(update_fields=["position"])

    return JsonResponse(
        {"success": True, "count": len(ordered), "message": _("Order saved.")}
    )


@read_required
def category_video_order(request):
    """Let an administrator arrange one category's (or subcategory's) videos.

    Subcategories are child categories with a card of their own, so picking
    one here arranges exactly what its public page shows. The rows are in
    the order visitors see them: the saved arrangement first, then any
    video assigned without being listed in it.
    """
    rows, _roots = _category_rows()
    raw = (request.GET.get("category") or "").strip()
    selected = None
    if raw.isdigit():
        selected = next(
            (row for row in rows if row["category"].id == int(raw)), None
        )
    if selected is None and rows:
        selected = rows[0]
    videos = selected["ordered_videos"] if selected else []
    return render(
        request,
        "dashboard/category_order.html",
        {
            "videos": videos,
            "total_videos": len(videos),
            "scope": selected["category"] if selected else None,
            "scope_rows": rows,
            "active_tab": "category_order",
        },
    )


@write_required
@require_POST
def category_video_order_save(request):
    """Store the arrangement dropped on the category-order page."""
    try:
        payload = json.loads(request.body or "{}")
    except (TypeError, ValueError):
        payload = None

    if not isinstance(payload, dict):
        return JsonResponse(
            {"success": False, "error": _("Nothing to reorder.")}, status=400
        )

    category = Category.objects.filter(pk=payload.get("category_id")).first()
    if (
        category is None
        or not isinstance(payload.get("ids"), list)
        or not payload["ids"]
    ):
        return JsonResponse(
            {"success": False, "error": _("Nothing to reorder.")}, status=400
        )

    # Only videos that really are in this category may be listed, each at
    # most once — the same guard as the home-order save.
    member_ids = set(category.videos.values_list("id", flat=True))
    ordered = []
    seen = set()
    for raw in payload["ids"]:
        try:
            vid = int(raw)
        except (TypeError, ValueError):
            continue
        if vid in member_ids and vid not in seen:
            seen.add(vid)
            ordered.append(vid)

    if not ordered:
        return JsonResponse(
            {"success": False, "error": _("Nothing to reorder.")}, status=400
        )

    category.video_order = ordered
    category.save(update_fields=["video_order"])

    return JsonResponse(
        {"success": True, "count": len(ordered), "message": _("Order saved.")}
    )


@read_required
def comment_manage(request):
    query = (request.GET.get("q") or "").strip()

    comments = Comment.objects.select_related("user", "video").order_by("-created_at")
    if query:
        comments = comments.filter(
            Q(body__icontains=query)
            | Q(user__username__icontains=query)
            | Q(user__first_name__icontains=query)
        )

    return render(
        request,
        "dashboard/comments.html",
        {
            "comments": comments,
            "query": query,
            "total_comments": comments.count(),
            "active_tab": "comments",
        },
    )


@write_required
@require_POST
def cleanup(request):
    """Delete objects in the bucket that no video row references."""
    report = build_report()

    removed = 0
    freed = 0
    errors = 0
    for orphan in report.orphans:
        try:
            r2_storage.delete_file(orphan["key"])
            removed += 1
            freed += orphan["size"]
        except r2_storage.StorageError:
            errors += 1
            logger.warning("Could not delete orphaned object %r", orphan["key"], exc_info=True)

    # Re-measure so the page reflects the reclaimed space right away.
    build_report()

    return JsonResponse(
        {
            "success": True,
            "removed": removed,
            "errors": errors,
            "freed": freed,
            "freed_display": format_bytes(freed),
        }
    )


def _effective_category_videos(category):
    """Every video actually in the category, in display order.

    The saved arrangement first, then any video that was assigned without
    being listed in it (legacy rows, Django admin, bulk edits). Without the
    second group those videos were invisible on the card and were dropped
    from the category when the card was saved.
    """
    member_videos = list(category.videos.all().order_by("position", "-created_at"))
    by_id = {video.id: video for video in member_videos}
    effective = []
    seen = set()
    for raw in category.video_order or []:
        try:
            vid = int(raw)
        except (TypeError, ValueError):
            continue
        if vid in by_id and vid not in seen:
            seen.add(vid)
            effective.append(by_id[vid])
    for video in member_videos:
        if video.id not in seen:
            seen.add(video.id)
            effective.append(video)
    return effective


def _category_rows():
    """Categories in tree order, with indented labels and valid parents."""
    tree = Category.tree()
    categories = [category for category, _depth in tree]
    by_id = {category.id: category for category in categories}

    def ancestor_names(category):
        names = []
        seen = set()
        parent_id = category.parent_id
        while parent_id and parent_id not in seen:
            seen.add(parent_id)
            parent = by_id.get(parent_id)
            if parent is None:
                break
            names.append(parent.name)
            parent_id = parent.parent_id
        return list(reversed(names))

    labels = {}
    paths = {}
    for category, depth in tree:
        ancestors = ancestor_names(category)
        prefix = "\u00a0\u00a0" * depth + ("↳ " if depth else "")
        labels[category.id] = prefix + category.name
        paths[category.id] = " › ".join(ancestors + [category.name])
    all_options = [
        {"id": category.id, "label": labels[category.id]}
        for category in categories
    ]

    children = {}
    for category in categories:
        children.setdefault(category.parent_id, []).append(category.id)

    def subtree_ids(category_id):
        found = {category_id}
        stack = [category_id]
        while stack:
            current = stack.pop()
            for child_id in children.get(current, []):
                if child_id not in found:
                    found.add(child_id)
                    stack.append(child_id)
        return found

    ordered_by_category = {
        category.id: _effective_category_videos(category) for category in categories
    }

    rows = []
    roots = []
    stack = []
    for category, depth in tree:
        blocked = subtree_ids(category.id)
        row = {
            "category": category,
            "depth": depth,
            "label": labels[category.id],
            "path": paths[category.id],
            "has_children": bool(children.get(category.id)),
            "indent_style": (
                f"margin-inline-start:{depth * 28}px" if depth else ""
            ),
            "parent_options": [
                option
                for option in all_options
                if option["id"] not in blocked
            ],
            "ordered_videos": ordered_by_category.get(category.id, []),
            "ordered_ids": [
                video.id for video in ordered_by_category.get(category.id, [])
            ],
            "children": [],
        }
        rows.append(row)
        if depth > 0 and len(stack) >= depth:
            del stack[depth:]
            stack[-1]["children"].append(row)
            stack.append(row)
        else:
            roots.append(row)
            stack = [row]
    return rows, roots


@read_required
def category_manage(request):
    rows, category_tree = _category_rows()
    videos = Video.objects.all().order_by("title")
    return render(
        request,
        "dashboard/categories.html",
        {
            "active_tab": "categories",
            "categories": [row["category"] for row in rows],
            "category_rows": rows,
            "category_tree": category_tree,
            "videos": videos,
        },
    )


@write_required
@require_POST
def category_create(request):
    name = (request.POST.get("name") or "").strip()
    if not name:
        return redirect("dashboard:categories")
    if Category.objects.filter(name=name).exists():
        messages.error(request, _("A category with this name already exists."))
        return redirect("dashboard:categories")
    order = _to_int(request.POST.get("order"), 0)
    parent_id = (request.POST.get("parent") or "").strip()
    parent = None
    if parent_id:
        if not parent_id.isdigit():
            messages.error(request, _("Choose a valid parent category."))
            return redirect("dashboard:categories")
        parent = Category.objects.filter(pk=int(parent_id)).first()
        if parent is None:
            messages.error(request, _("Choose a valid parent category."))
            return redirect("dashboard:categories")
    Category.objects.create(name=name, order=order, parent=parent)
    return redirect("dashboard:categories")


@write_required
@require_POST
def category_update(request, category_id):
    category = get_object_or_404(Category, pk=category_id)
    name = (request.POST.get("name") or "").strip()
    if name and name != category.name:
        if Category.objects.filter(name=name).exclude(pk=category.pk).exists():
            messages.error(request, _("A category with this name already exists."))
            return redirect("dashboard:categories")
        category.name = name
    category.order = _to_int(request.POST.get("order"), category.order)
    if "parent" in request.POST:
        parent_id = (request.POST.get("parent") or "").strip()
        if parent_id == "":
            category.parent = None
        else:
            if not parent_id.isdigit():
                messages.error(request, _("Choose a valid parent category."))
                return redirect("dashboard:categories")
            parent = Category.objects.filter(pk=int(parent_id)).first()
            if (
                parent is None
                or parent.pk == category.pk
                or parent.pk in category.descendant_ids()
            ):
                messages.error(request, _("Choose a valid parent category."))
                return redirect("dashboard:categories")
            category.parent = parent
    category.save()
    ordered = request.POST.getlist("ordered_videos")
    # The form sends a single comma-separated field; split it so multiple
    # videos are preserved instead of being discarded as one non-numeric value.
    if len(ordered) == 1 and "," in ordered[0]:
        ordered = ordered[0].split(",")
    ids = []
    seen_ids = set()
    for value in ordered:
        if str(value).strip().isdigit():
            vid = int(value)
            if vid not in seen_ids:
                seen_ids.add(vid)
                ids.append(vid)
    category.videos.set(ids)
    category.video_order = ids
    category.save(update_fields=["video_order"])
    return redirect("dashboard:categories")


@write_required
@require_POST
def category_delete(request, category_id):
    category = get_object_or_404(Category, pk=category_id)
    category.delete()
    return redirect("dashboard:categories")


# --- Orator pictures ---------------------------------------------------------
#
# The part of the dashboard where an administrator uploads pictures for each
# orator. The public album pages (videos:orator_album_detail) are where the
# pictures are shown; everything written here lands in the same albums, and
# the actual storing/validation is shared with the videos app so the rules
# never drift apart.


MAX_PORTRAIT_BYTES = 12 * 1024 * 1024  # 12 MB per picture, like album photos


def _save_orator_portrait(request, orator):
    """Apply an uploaded profile photo (or its removal) to ``orator``.

    Returns an error message to show the administrator, or ``None`` when
    the photo was stored. The picture goes to object storage like album
    photos, so changing a portrait never needs a redeploy.
    """
    upload = request.FILES.get("portrait")
    if upload:
        name = upload.name or "portrait.jpg"
        if upload.size and upload.size > MAX_PORTRAIT_BYTES:
            return _("%(name)s is too large. Please choose pictures under 12 MB.") % {
                "name": name
            }
        raw = upload.read()
        if not raw or not r2_storage.is_image(raw):
            return _(
                "%(name)s is not a picture the site can show. Please choose a JPEG, PNG, WebP or GIF image."
            ) % {"name": name}
        try:
            result = r2_storage.upload_thumbnail(raw, name, folder="orators")
        except r2_storage.StorageError as exc:
            return str(exc)
        old_file_id = orator.profile_photo_file_id
        orator.profile_photo_file_id = result["path"]
        orator.profile_photo_url = result["url"]
        orator.save(update_fields=["profile_photo_file_id", "profile_photo_url"])
        if old_file_id and old_file_id != result["path"]:
            try:
                r2_storage.delete_file(old_file_id)
            except Exception:  # noqa: BLE001 - cleanup must never block the save
                pass
        return None

    if request.POST.get("clear_portrait") and orator.profile_photo_file_id:
        old_file_id = orator.profile_photo_file_id
        orator.profile_photo_file_id = ""
        orator.profile_photo_url = ""
        orator.save(update_fields=["profile_photo_file_id", "profile_photo_url"])
        try:
            r2_storage.delete_file(old_file_id)
        except Exception:  # noqa: BLE001 - cleanup must never block the save
            pass
        return None

    return _("Choose at least one picture to upload.")


@write_required
@require_POST
def orator_portrait_update(request):
    """Change (or remove) the selected orator's profile photo."""
    orator = get_object_or_404(Orator, slug=(request.POST.get("orator") or "").strip())
    error = _save_orator_portrait(request, orator)
    if error:
        messages.error(request, error)
    else:
        messages.success(request, _("Profile photo updated."))
    return redirect(_pictures_url(orator))


def _pictures_url(orator):
    return f"{reverse('dashboard:orator_pictures')}?orator={orator.slug}"


def _dashboard_orators():
    return Orator.objects.annotate(
        album_count=Count("albums", distinct=True),
        photo_count=Count("albums__photos", distinct=True),
    ).order_by("order", "name")


def _selected_orator(request, orators):
    slug = (request.GET.get("orator") or request.POST.get("orator") or "").strip()
    for orator in orators:
        if orator.slug == slug:
            return orator
    return orators[0] if orators else None


@read_required
def orator_pictures(request):
    """Every orator and their albums, ready for picture uploads."""
    orators = list(_dashboard_orators())
    selected = _selected_orator(request, orators)
    albums = []
    if selected is not None:
        albums = list(
            OratorAlbum.objects.filter(orator=selected)
            .select_related("cover_photo", "created_by")
            .prefetch_related("photos")
            .annotate(photo_count=Count("photos", distinct=True))
            .order_by("order", "-created_at")
        )
    return render(
        request,
        "dashboard/orator_pictures.html",
        {
            "active_tab": "orator_pictures",
            "orators": orators,
            "selected_orator": selected,
            "albums": albums,
            "total_photos": OratorPhoto.objects.count(),
        },
    )


def _album_photo_helpers():
    # Imported lazily: videos.views is a big module, and keeping the import
    # local makes it obvious the storing rules live there, not here.
    from videos.views import _report_photo_upload, _store_orator_photos

    return _store_orator_photos, _report_photo_upload


@write_required
@require_POST
def orator_picture_album_create(request):
    """Create an album for the chosen orator, with optional first pictures."""
    orator = get_object_or_404(Orator, slug=(request.POST.get("orator") or "").strip())
    title = (request.POST.get("title") or "").strip()[:160]
    if not title:
        messages.error(request, _("Give your picture album a name."))
        return redirect(_pictures_url(orator))
    album = OratorAlbum.objects.create(
        orator=orator,
        title=title,
        description=(request.POST.get("description") or "").strip(),
        created_by=request.user,
    )
    if request.FILES.getlist("photos"):
        store, report = _album_photo_helpers()
        added, errors = store(request, album)
        report(request, added, errors)
    messages.success(request, _("Album created."))
    return redirect(_pictures_url(orator))


@write_required
@require_POST
def orator_picture_upload(request, album_id):
    """Add pictures to one album, from the dashboard."""
    orator = get_object_or_404(Orator, slug=(request.POST.get("orator") or "").strip())
    album = get_object_or_404(OratorAlbum, id=album_id, orator=orator)
    store, report = _album_photo_helpers()
    added, errors = store(request, album)
    report(request, added, errors)
    return redirect(_pictures_url(orator))


@write_required
@require_POST
def orator_picture_album_delete(request, album_id):
    album = get_object_or_404(
        OratorAlbum.objects.select_related("orator"), id=album_id
    )
    orator = album.orator
    album.delete_stored_files()
    album.delete()
    messages.success(request, _("Album deleted."))
    return redirect(_pictures_url(orator))


@write_required
@require_POST
def orator_picture_photo_delete(request, photo_id):
    photo = get_object_or_404(
        OratorPhoto.objects.select_related("album__orator"), id=photo_id
    )
    orator = photo.album.orator
    photo.delete_stored_file()
    photo.delete()
    messages.success(request, _("Photo deleted."))
    return redirect(_pictures_url(orator))


@write_required
@require_POST
def orator_picture_photo_cover(request, photo_id):
    photo = get_object_or_404(
        OratorPhoto.objects.select_related("album__orator"), id=photo_id
    )
    photo.album.cover_photo = photo
    photo.album.save(update_fields=["cover_photo", "updated_at"])
    messages.success(request, _("Cover updated."))
    return redirect(_pictures_url(photo.album.orator))


@write_required
@require_POST
def orator_picture_photo_caption(request, photo_id):
    photo = get_object_or_404(
        OratorPhoto.objects.select_related("album__orator"), id=photo_id
    )
    photo.caption = (request.POST.get("caption") or "").strip()[:200]
    photo.save(update_fields=["caption"])
    messages.success(request, _("Caption updated."))
    return redirect(_pictures_url(photo.album.orator))


@write_required
@require_POST
def settings_update(request):
    monitor = StorageMonitor.load()

    quota_gb = request.POST.get("quota_gb")
    db_quota_gb = request.POST.get("db_quota_gb")
    threshold = _to_int(request.POST.get("alert_threshold_percent"), monitor.alert_threshold_percent)
    email = (request.POST.get("notify_email") or "").strip() or monitor.notify_email

    threshold = min(max(threshold, 1), 100)

    monitor.quota_bytes = _gb_to_bytes(quota_gb, monitor.quota_bytes)
    monitor.db_quota_bytes = _gb_to_bytes(db_quota_gb, monitor.db_quota_bytes)
    monitor.alert_threshold_percent = threshold
    monitor.notify_email = email
    monitor.save(
        update_fields=[
            "quota_bytes",
            "db_quota_bytes",
            "alert_threshold_percent",
            "notify_email",
        ]
    )

    # Re-evaluate the alert state against the (possibly new) threshold.
    report = check_and_notify()

    return JsonResponse(
        {
            "success": True,
            "message": _("Storage settings saved."),
            "alert_state": report.alert_state,
        }
    )


@write_required
@require_POST
def test_email(request):
    monitor = StorageMonitor.load()
    report = build_report(monitor)
    sent, error = send_test_email(monitor, report)

    if sent:
        return JsonResponse(
            {"success": True, "message": _("Test email sent to %(email)s.") % {"email": monitor.notify_email}}
        )
    return JsonResponse(
        {"success": False, "error": error or _("Could not send the email.")},
        status=400,
    )


@write_required
@require_POST
def audio_generate(request):
    """Start converting every video that is missing an MP3, in the background."""
    import os
    import subprocess
    import sys

    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    base_dir = os.path.dirname(base_dir)  # dashboard -> fazakkir_dmwm
    manage_py = os.path.join(base_dir, "manage.py")
    if not os.path.exists(manage_py):
        base_dir = "/app/fazakkir_dmwm"
        manage_py = os.path.join(base_dir, "manage.py")
    env = os.environ.copy()
    env.setdefault("DJANGO_SETTINGS_MODULE", "fazakkir_dmwm.settings")
    try:
        subprocess.Popen(
            [sys.executable, manage_py, "generateaudio"],
            cwd=base_dir,
            env=env,
            stdout=open("/tmp/audio_sweep.log", "w"),
            stderr=subprocess.STDOUT,
        )
        return JsonResponse(
            {
                "success": True,
                "started": True,
                "message": _("Generating missing MP3s in the background."),
            }
        )
    except Exception as e:  # noqa: BLE001
        return JsonResponse(
            {"success": False, "error": str(e)[:200]}, status=500
        )


@write_required
@require_POST
def subtitle_generate(request):
    """Start generating the captions of every video, in the background."""
    started = start_subtitle_sweep()
    return JsonResponse(
        {
            "success": True,
            "started": started,
            "message": gettext("Generating subtitles in the background.")
            if started
            else gettext("A subtitle run is already in progress."),
        }
    )


@read_required
def subtitle_status(request):
    """Report the progress of the bulk caption run.

    The counters come from the database rather than the thread that runs the
    sweep: gunicorn serves from two workers, so half the requests land in a
    process that never started the run and would always answer "not running".
    """
    state = subtitle_sweep_status()
    counted = subtitle_progress()
    return JsonResponse(
        {
            # A run is in flight when a video is marked processing, whatever
            # worker answers this request.
            "running": bool(state["running"] or counted["processing"]),
            "total": counted["total"] or state["total"],
            "done": counted["done"],
            "succeeded": counted["succeeded"],
            "failed": counted["failed"],
            "processing": counted["processing"],
        }
    )


@read_required
def audio_status(request):
    """Report how many videos still need an MP3 and the progress of a run."""
    state = audio_sweep_status()
    return JsonResponse(
        {
            "missing": eligible_audio_queryset().count(),
            "processing": Video.objects.filter(audio_status="processing").count(),
            "no_audio": Video.objects.filter(audio_status="none").count(),
            "running": state["running"],
            "total": state["total"],
            "done": state["done"],
            "succeeded": state["succeeded"],
            "failed": state["failed"],
        }
    )


@never_cache
@read_required
def usage(request):
    """Daily usage: active users (guest vs registered) and top played videos.

    The visitor country/continent breakdown and map on this page are for
    administrators only. Members and guests must never receive them: the
    ``read_required`` gate keeps them out and ``never_cache`` stops a shared
    browser or proxy from replaying the page to another visitor.
    """
    today = timezone.localdate()
    date_str = (request.GET.get("date") or "").strip()
    try:
        selected = datetime.date.fromisoformat(date_str) if date_str else today
    except ValueError:
        selected = today

    day_start = timezone.make_aware(datetime.datetime.combine(selected, datetime.time.min))
    day_end = day_start + datetime.timedelta(days=1)
    day_logs = ActivityLog.objects.filter(created_at__gte=day_start, created_at__lt=day_end)

    # order_by() clears the model's default ordering, which DISTINCT would otherwise
    # include, counting a visitor once per request instead of once per visitor.
    user_ids = [uid for uid in day_logs.order_by().values_list("user_id", flat=True).distinct() if uid is not None]
    from accounts.models import Profile

    guest_user_ids = set(Profile.objects.filter(is_guest=True).values_list("user_id", flat=True))
    active_guests = sum(1 for uid in user_ids if uid in guest_user_ids)
    active_registered = sum(1 for uid in user_ids if uid not in guest_user_ids)

    top_views = list(
        day_logs.filter(kind=ActivityLog.KIND_VIEW)
        .values("video__id", "video__title")
        .annotate(count=Count("id"))
        .order_by("-count")[:10]
    )
    top_audio = list(
        day_logs.filter(kind=ActivityLog.KIND_AUDIO)
        .values("video__id", "video__title")
        .annotate(count=Count("id"))
        .order_by("-count")[:10]
    )

    # Where each recording is watched/played, broken down by visitor location.
    video_locations = []
    for row in (
        day_logs.filter(kind=ActivityLog.KIND_VIEW)
        .values("video__id", "video__title", "country", "continent")
        .annotate(count=Count("id"))
        .order_by("-count")[:10]
    ):
        video_locations.append(
            {
                "video__id": row["video__id"],
                "video__title": row["video__title"],
                "country": (row["country"] or "").strip() or "Unknown",
                "continent": (row["continent"] or "").strip() or "Unknown",
                "count": row["count"],
            }
        )

    audio_locations = []
    for row in (
        day_logs.filter(kind=ActivityLog.KIND_AUDIO)
        .values("video__id", "video__title", "country", "continent")
        .annotate(count=Count("id"))
        .order_by("-count")[:10]
    ):
        audio_locations.append(
            {
                "video__id": row["video__id"],
                "video__title": row["video__title"],
                "country": (row["country"] or "").strip() or "Unknown",
                "continent": (row["continent"] or "").strip() or "Unknown",
                "count": row["count"],
            }
        )

    # Where visitors come from (by country and continent), best-effort from their IP.
    country_rows = (
        day_logs.values("country", "continent")
        .annotate(count=Count("id"))
        .order_by("-count")
    )
    countries = []
    for row in country_rows:
        name = (row["country"] or "").strip() or "Unknown"
        cont = (row["continent"] or "").strip() or "Unknown"
        countries.append({"country": name, "continent": cont, "count": row["count"]})

    continent_rows = (
        day_logs.values("continent")
        .annotate(count=Count("id"))
        .order_by("-count")
    )
    continents = []
    for row in continent_rows:
        name = (row["continent"] or "").strip() or "Unknown"
        continents.append({"continent": name, "count": row["count"]})

    map_pins, map_unplaced = pins_for(countries)

    series = []
    for i in range(13, -1, -1):
        d = today - datetime.timedelta(days=i)
        ds = timezone.make_aware(datetime.datetime.combine(d, datetime.time.min))
        de = ds + datetime.timedelta(days=1)
        logs = ActivityLog.objects.filter(created_at__gte=ds, created_at__lt=de)
        uids = set(uid for uid in logs.values_list("user_id", flat=True) if uid is not None)
        series.append(
            {
                "date": d,
                "users": len(uids),
                "views": logs.filter(kind=ActivityLog.KIND_VIEW).count(),
                "audio": logs.filter(kind=ActivityLog.KIND_AUDIO).count(),
            }
        )

    return render(
        request,
        "dashboard/usage.html",
        {
            "active_tab": "usage",
            "selected": selected,
            "today": today,
            "active_users": len(user_ids),
            "active_guests": active_guests,
            "active_registered": active_registered,
            "total_views": day_logs.filter(kind=ActivityLog.KIND_VIEW).count(),
            "total_audio": day_logs.filter(kind=ActivityLog.KIND_AUDIO).count(),
            "top_views": top_views,
            "top_audio": top_audio,
            "video_locations": video_locations,
            "audio_locations": audio_locations,
            "countries": countries,
            "continents": continents,
            "map_pins": map_pins,
            "map_unplaced": map_unplaced,
            "series": series,
        },
    )



# --- User / administrator management (delegated to accounts) ----------------

@read_required
def users(request):
    from accounts import views as account_views

    return account_views.manage_users(request)


@write_required
def add_admin(request):
    from accounts import views as account_views

    return account_views.add_admin(request)


admins = add_admin
create_admin = add_admin
manage_users = users
manage_admins = add_admin
