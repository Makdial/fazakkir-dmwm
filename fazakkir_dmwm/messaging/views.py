"""Pages for private messages.

Visitors (guests and members) use the messenger at ``/messages/``. Administrators
are sent to the dashboard's Messages section, a desk where they answer the
conversations written to the administrators.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone as dt_timezone
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db.models import F, Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.formats import date_format, time_format
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from core.permissions import login_required, read_required, user_can_read, user_can_write
from videos import r2_storage
from videos.models import Video

from . import audio, links, services
from .models import MAX_MESSAGE_LENGTH, Conversation, Message

MANAGE_FILTERS = ("all", "unread")
AVATAR_TONES = 6
# How many unread conversations the live notification poll describes at once.
NOTIFY_LIMIT = 8


def _home_url(staff: bool) -> str:
    return reverse("dashboard:messages") if staff else reverse("messaging:inbox")


def _thread_url(staff: bool, conversation: Conversation) -> str:
    if staff:
        return reverse("dashboard:message_thread", args=[conversation.pk])
    return reverse("messaging:thread", args=[conversation.pk])


def _list_url(
    kind: str,
    query: str = "",
    date_from: str = "",
    date_to: str = "",
) -> str:
    params = {"kind": kind}
    if query:
        params["q"] = query
    if date_from:
        params["from"] = date_from
    if date_to:
        params["to"] = date_to
    return f"{reverse('dashboard:messages')}?{urlencode(params)}"


def _parse_local_datetime(value) -> tuple[datetime | None, str]:
    """Parse a datetime-local form value into an aware datetime and input value."""
    raw = (value or "").strip()[:32]
    if not raw:
        return None, ""
    try:
        parsed = parse_datetime(raw)
    except ValueError:
        parsed = None
    if parsed is None:
        try:
            day = parse_date(raw)
        except ValueError:
            day = None
        if day is not None:
            parsed = datetime.combine(day, datetime.min.time())
    if parsed is None:
        return None, ""
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed, timezone.localtime(parsed).strftime("%Y-%m-%dT%H:%M")


def _parse_id(value) -> int | None:
    value = (value or "").strip()
    if value.isdigit() and len(value) <= 18:
        return int(value)
    return None


def _parse_duration(value) -> int:
    try:
        seconds = int(float(value))
    except (TypeError, ValueError):
        return 0
    return max(0, min(seconds, audio.MAX_AUDIO_SECONDS))


def _duration_label(seconds) -> str:
    try:
        total = max(0, int(seconds or 0))
    except (TypeError, ValueError):
        total = 0
    if not total:
        return ""
    return f"{total // 60}:{total % 60:02d}"


def _message_preview(body, audio_path, audio_duration, host: str) -> str:
    if audio_path:
        length = _duration_label(audio_duration)
        if length:
            return _("Voice message (%(length)s)") % {"length": length}
        return _("Voice message")
    return links.preview_label(body, host) or body


def _audio_url(message) -> str:
    if not message.audio_path:
        return ""
    return reverse("messaging:audio", args=[message.pk])


def _wants_json(request) -> bool:
    """True for the messenger's own requests, which get JSON instead of a redirect."""
    return request.headers.get("X-Requested-With") == "XMLHttpRequest"


def _avatar_for(name: str) -> dict:
    """The letter and colour shown for a person. The colour depends only on the name."""
    return {
        "initial": name[:1].upper() or "?",
        "tone": sum(map(ord, name)) % AVATAR_TONES,
        "icon": False,
    }


def _avatar(user) -> dict:
    return _avatar_for(services.display_name(user))


def _admin_avatar() -> dict:
    return {"initial": "", "tone": 0, "icon": True}


def _member_rows(members) -> list[dict]:
    return [
        {"id": member.pk, "label": services.account_label(member), "avatar": _avatar(member)}
        for member in members
    ]


def _online_rows(people) -> list[dict]:
    return [
        {
            "id": person.pk,
            "label": services.display_name(person),
            "avatar": _avatar(person),
            "is_guest": services.is_guest(person),
        }
        for person in people
    ]


def _short_time(moment) -> str:
    """The time of a message sent today, otherwise its date."""
    local = timezone.localtime(moment)
    if local.date() == timezone.localdate():
        return time_format(local, "TIME_FORMAT")
    return date_format(local, "SHORT_DATE_FORMAT")


def _day_label(day) -> str:
    today = timezone.localdate()
    if day == today:
        return _("Today")
    if day == today - timedelta(days=1):
        return _("Yesterday")
    return date_format(day, "DATE_FORMAT")


def _same_run(earlier, later) -> bool:
    """Whether two neighbouring messages come from the same sender on the same day."""
    return (
        earlier is not None
        and later is not None
        and earlier["sender"] == later["sender"]
        and earlier["day"] == later["day"]
    )


def _thread_days(entries: list[dict]) -> list[dict]:
    """Group messages by day, and mark the first and last message of each run."""
    days: list[dict] = []
    for index, entry in enumerate(entries):
        previous = entries[index - 1] if index else None
        following = entries[index + 1] if index + 1 < len(entries) else None
        entry["first"] = not _same_run(previous, entry)
        entry["last"] = not _same_run(entry, following)
        if not days or days[-1]["day"] != entry["day"]:
            days.append({"day": entry["day"], "label": _day_label(entry["day"]), "entries": []})
        days[-1]["entries"].append(entry)
    return days


def _stored(conversation: Conversation) -> list:
    return list(conversation.messages.select_related("sender__profile"))


def _partner(conversation: Conversation, viewer):
    if conversation.first_user_id == viewer.pk:
        return conversation.second_user
    return conversation.first_user


def _visitor_title(conversation: Conversation, viewer) -> str:
    if conversation.is_administrators:
        return _("Administrators")
    return services.display_name(_partner(conversation, viewer))


def _visitor_avatar(conversation: Conversation, viewer) -> dict:
    if conversation.is_administrators:
        return _admin_avatar()
    return _avatar(_partner(conversation, viewer))


def _visitor_row(conversation: Conversation, viewer, host: str, online_ids=frozenset()) -> dict:
    unread = services.is_unread(conversation)
    partner = None if conversation.is_administrators else _partner(conversation, viewer)
    return {
        "conversation": conversation,
        "title": _visitor_title(conversation, viewer),
        "avatar": _visitor_avatar(conversation, viewer),
        "online": bool(partner and partner.pk in online_ids),
        "preview": _message_preview(
            conversation.last_body,
            conversation.last_audio_path,
            conversation.last_audio_duration,
            host,
        ),
        "from_me": conversation.last_sender_id == viewer.pk,
        "sent_at": conversation.last_at,
        "sent_label": _short_time(conversation.last_at),
        "unread": unread,
        "unread_count": services.unread_messages(conversation, viewer) if unread else 0,
    }


def _visitor_entry(message, conversation: Conversation, viewer) -> dict:
    mine = message.sender_id == viewer.pk
    return {
        "id": message.pk,
        "body": message.body,
        "audio_url": _audio_url(message),
        "created_at": message.created_at,
        "day": timezone.localdate(message.created_at),
        "sender": message.sender_id,
        "mine": mine,
        "avatar": None if mine else _visitor_avatar(conversation, viewer),
    }


def _visitor_days(conversation: Conversation, viewer, host: str) -> list[dict]:
    """The thread as a visitor sees it, with a read tick on each of their last messages."""
    other_read = services.read_by_other(conversation, viewer)
    entries = [_visitor_entry(message, conversation, viewer) for message in _stored(conversation)]
    for entry in entries:
        entry["read"] = bool(entry["mine"] and other_read and entry["created_at"] <= other_read)
    links.attach_links(entries, host)
    return _thread_days(entries)


def _visitor_sidebar(viewer, host: str, *, active_id=None, find: str = "") -> dict:
    """The conversation list shown beside a visitor's inbox and thread pages."""
    can_find = not services.is_guest(viewer)
    find = find if can_find else ""
    online = services.online_visitors(viewer)
    online_ids = {person.pk for person in online}
    list_version = services.list_version(viewer, online=online)
    conversations = (
        services.with_activity(services.visible_to(viewer), viewer)
        .select_related("first_user__profile", "second_user__profile")
        .order_by("-last_at", "-id")
    )
    rows = [_visitor_row(conversation, viewer, host, online_ids) for conversation in conversations]
    admin_thread = Conversation.objects.filter(first_user=viewer, second_user__isnull=True).first()
    admin_row = None
    if admin_thread is not None:
        admin_row = next((row for row in rows if row["conversation"].pk == admin_thread.pk), None)
    return {
        "rows": rows,
        "admin_thread": admin_thread,
        "admin_row": admin_row,
        "admin_avatar": _admin_avatar(),
        "direct_rows": [row for row in rows if not row["conversation"].is_administrators],
        "active_id": active_id,
        "list_version": list_version,
        "list_updates_url": reverse("messaging:list_updates"),
        "can_find": can_find,
        "find_url": reverse("messaging:inbox"),
        "find_query": find,
        "find_short": 0 < len(find) < services.SEARCH_MIN_LENGTH,
        "member_results": _member_rows(services.find_members(find, exclude=viewer)),
        "online_people": _online_rows(online),
    }


def _sender_label(conversation: Conversation, sender_id) -> str:
    if sender_id is None:
        return _("Administrators") if conversation.is_administrators else _("Deleted account")
    if sender_id == conversation.first_user_id:
        return services.account_label(conversation.first_user)
    if conversation.is_administrators:
        return _("Administrators")
    return services.account_label(conversation.second_user)


def _monitor_title(conversation: Conversation) -> str:
    if conversation.is_administrators:
        return services.account_label(conversation.first_user)
    return _("%(first)s and %(second)s") % {
        "first": services.account_label(conversation.first_user),
        "second": services.account_label(conversation.second_user),
    }


def _status(conversation: Conversation) -> str:
    """What an administrator should do next with a conversation."""
    if conversation.last_sender_id == conversation.first_user_id:
        return "awaiting"
    return "answered"


def _monitor_row(conversation: Conversation, host: str) -> dict:
    administrators = conversation.is_administrators
    return {
        "conversation": conversation,
        "title": _monitor_title(conversation),
        "caption": _("With the administrators"),
        "is_administrators": administrators,
        "status": _status(conversation),
        "unread": administrators and services.is_unread(conversation),
        "by": _sender_label(conversation, conversation.last_sender_id),
        "preview": _message_preview(
            conversation.last_body,
            conversation.last_audio_path,
            conversation.last_audio_duration,
            host,
        ),
        "sent_at": conversation.last_at,
        "sent_label": _short_time(conversation.last_at),
        "avatars": [
            _avatar(conversation.first_user),
            _admin_avatar() if administrators else _avatar(conversation.second_user),
        ],
    }


def _monitor_entry(message, conversation: Conversation) -> dict:
    sender = message.sender
    staff = conversation.is_administrators and message.sender_id != conversation.first_user_id
    if staff:
        name = services.account_label(sender) if sender is not None else _("Administrators")
        avatar = _admin_avatar()
    elif sender is not None:
        name = services.account_label(sender)
        avatar = _avatar(sender)
    else:
        name = _("Deleted account")
        avatar = _avatar_for(name)
    return {
        "id": message.pk,
        "body": message.body,
        "audio_url": _audio_url(message),
        "created_at": message.created_at,
        "day": timezone.localdate(message.created_at),
        "sender": message.sender_id,
        "name": name,
        "staff": staff,
        "avatar": avatar,
    }


def _monitor_days(conversation: Conversation, host: str, stored: list) -> list[dict]:
    entries = [_monitor_entry(message, conversation) for message in stored]
    links.attach_links(entries, host)
    return _thread_days(entries)


def _participants(conversation: Conversation) -> list[dict]:
    if conversation.is_administrators:
        return [
            {
                "name": services.account_label(conversation.first_user),
                "avatar": _avatar(conversation.first_user),
            },
            {"name": _("Administrators"), "avatar": _admin_avatar()},
        ]
    return [
        {"name": services.account_label(user), "avatar": _avatar(user)}
        for user in (conversation.first_user, conversation.second_user)
    ]


def _manage_filters(
    active: str,
    query: str,
    date_from: str = "",
    date_to: str = "",
) -> list[dict]:
    labels = [
        ("all", _("All")),
        ("unread", _("Unread")),
    ]
    return [
        {
            "label": label,
            "url": _list_url(key, query, date_from, date_to),
            "active": key == active,
        }
        for key, label in labels
    ]


def _online_time_label(seconds: int, online: bool) -> str:
    """How long a guest has been on the platform, or "" when never recorded."""
    if not online and seconds <= 0:
        return ""
    if seconds < 60:
        return _("Less than a minute")
    minutes = seconds // 60
    if minutes < 60:
        return _("%(minutes)s min") % {"minutes": minutes}
    hours, minutes = divmod(minutes, 60)
    return _("%(hours)s h %(minutes)s min") % {"hours": hours, "minutes": minutes}


GUESTS_PER_PAGE = 25
GUEST_ACTIVITY_LIMIT = 50
_EPOCH = datetime(1970, 1, 1, tzinfo=dt_timezone.utc)


def _guest_roster(request, now, date_from=None, date_to=None) -> dict:
    """One page of guests with presence, location, plays and book activity.

    The roster is paginated and only the newest activity of each guest is
    loaded, so a busy production database cannot make the dashboard fetch and
    render every guest and every event at once. Online guests come first, then
    the most recently active ones. Locations come from the guest's latest
    located event, falling back to the location saved on their profile when
    they first visited. When a date/time range is given, only guests seen or
    active in that range are listed and only their activity in that range is
    shown.
    """
    from django.core.paginator import Paginator
    from django.db.models import (
        BooleanField,
        Case,
        Count,
        DateTimeField,
        Exists,
        F,
        OuterRef,
        Subquery,
        Value,
        When,
        Window,
    )
    from django.db.models.functions import Coalesce, Greatest, RowNumber

    from accounts.models import Profile
    from accounts.presence import ONLINE_WINDOW
    from dashboard.models import ActivityLog

    cutoff = now - ONLINE_WINDOW
    epoch_value = Value(_EPOCH, output_field=DateTimeField())
    # Only guests from before presence tracking have no last_active/last_seen.
    # For those, fall back to their latest recorded play without paying for the
    # subquery on every guest who already has a presence timestamp.
    legacy_log_at = Coalesce(
        Subquery(
            ActivityLog.objects.filter(user_id=OuterRef("user_id"))
            .order_by("-created_at", "-pk")
            .values("created_at")[:1]
        ),
        epoch_value,
        output_field=DateTimeField(),
    )
    effective_active = Case(
        When(
            Q(last_active__isnull=True) & Q(last_seen__isnull=True),
            then=legacy_log_at,
        ),
        default=Greatest(
            Coalesce("last_active", epoch_value),
            Coalesce("last_seen", epoch_value),
            output_field=DateTimeField(),
        ),
        output_field=DateTimeField(),
    )
    profiles = Profile.objects.filter(is_guest=True).annotate(
        effective_active=effective_active
    )
    if date_from is not None or date_to is not None:
        matches = Q()
        for field in ("created_at", "last_active", "last_seen"):
            condition = Q()
            if date_from is not None:
                condition &= Q(**{f"{field}__gte": date_from})
            if date_to is not None:
                condition &= Q(**{f"{field}__lte": date_to})
            matches |= condition
        recent_logs = ActivityLog.objects.filter(user_id=OuterRef("user_id"))
        if date_from is not None:
            recent_logs = recent_logs.filter(created_at__gte=date_from)
        if date_to is not None:
            recent_logs = recent_logs.filter(created_at__lte=date_to)
        profiles = profiles.annotate(has_log_in_range=Exists(recent_logs)).filter(
            matches | Q(has_log_in_range=True)
        )
    online_total = profiles.filter(effective_active__gte=cutoff).count()
    ordered = (
        profiles.annotate(
            is_online=Case(
                When(effective_active__gte=cutoff, then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            )
        )
        .order_by("-is_online", "-effective_active", "id")
        .select_related("user")
    )
    paginator = Paginator(ordered, GUESTS_PER_PAGE)
    page = paginator.get_page(request.GET.get("page"))
    page_profiles = list(page.object_list)
    guest_ids = [profile.user_id for profile in page_profiles]

    logs_by_user = defaultdict(list)
    latest_location = {}
    activity_totals = {}
    if guest_ids:
        logs_scope = ActivityLog.objects.filter(user_id__in=guest_ids)
        if date_from is not None:
            logs_scope = logs_scope.filter(created_at__gte=date_from)
        if date_to is not None:
            logs_scope = logs_scope.filter(created_at__lte=date_to)
        logs = (
            logs_scope.annotate(
                row_number=Window(
                    expression=RowNumber(),
                    partition_by=[F("user_id")],
                    order_by=[F("created_at").desc(), F("pk").desc()],
                )
            )
            .filter(row_number__lte=GUEST_ACTIVITY_LIMIT)
            .select_related("video", "book")
            .order_by("-created_at", "-pk")
        )
        for log in logs:
            logs_by_user[log.user_id].append(log)

        locations = (
            logs_scope.exclude(country="", continent="")
            .annotate(
                row_number=Window(
                    expression=RowNumber(),
                    partition_by=[F("user_id")],
                    order_by=[F("created_at").desc(), F("pk").desc()],
                )
            )
            .filter(row_number=1)
            .values_list("user_id", "country", "continent")
        )
        for user_id, country, continent in locations:
            country = (country or "").strip()
            continent = (continent or "").strip()
            if country or continent:
                latest_location[user_id] = (country, continent)

        activity_totals = dict(
            logs_scope.values_list("user_id").annotate(total=Count("pk"))
        )

    rows = []
    for profile in page_profiles:
        user = profile.user
        effective = profile.effective_active
        if effective is not None and effective <= _EPOCH:
            effective = None
        online = bool(effective and effective >= cutoff)
        seconds = profile.online_seconds or 0
        if online and effective:
            seconds += max(0, int((now - effective).total_seconds()))
        country, continent = latest_location.get(user.pk, ("", ""))
        if not country and not continent:
            country = (profile.country or "").strip()
            continent = (profile.continent or "").strip()
        name = _("Guest #%(number)s") % {"number": user.pk}
        activities = logs_by_user.get(user.pk, [])
        total_activity = activity_totals.get(user.pk, len(activities))
        rows.append(
            {
                "id": user.pk,
                "name": name,
                "avatar": _avatar_for(name),
                "created_at": profile.created_at,
                "last_active": effective,
                "online": online,
                "online_label": _online_time_label(seconds, online),
                "country": country,
                "continent": continent,
                "activities": [
                    {
                        "kind": log.kind,
                        "video_id": log.video_id,
                        "book_id": log.book_id,
                        "book_slug": log.book.slug
                        if log.book_id and log.book
                        else "",
                        "title": (
                            log.video.title
                            if log.video_id and log.video
                            else log.book.title
                            if log.book_id and log.book
                            else ""
                        ),
                        "at": log.created_at,
                    }
                    for log in activities
                ],
                "activity_total": total_activity,
                "activity_limit": GUEST_ACTIVITY_LIMIT,
                "activities_truncated": total_activity > len(activities),
            }
        )

    params = request.GET.copy()
    params.pop("page", None)
    return {
        "guests": rows,
        "guests_total": paginator.count,
        "guests_online": online_total,
        "guests_page": page,
        "guest_query": params.urlencode(),
    }


@login_required
def inbox(request):
    user = request.user
    if user_can_read(user):
        return redirect("dashboard:messages")
    services.touch_presence(user)
    find = (request.GET.get("find") or "").strip()[:100]
    return render(
        request,
        "messaging/inbox.html",
        _visitor_sidebar(user, request.get_host(), find=find),
    )


@login_required
@require_POST
def open_administrators(request):
    user = request.user
    if user_can_read(user):
        return redirect("dashboard:messages")
    conversation = services.administrators_thread(user)
    return redirect("messaging:thread", conversation.pk)


@login_required
def thread(request, conversation_id):
    user = request.user
    if user_can_read(user):
        return redirect("dashboard:message_thread", conversation_id)
    conversation = get_object_or_404(
        services.visible_to(user).select_related("first_user__profile", "second_user__profile"),
        pk=conversation_id,
    )
    services.touch_presence(user)
    services.mark_read(conversation, user)
    host = request.get_host()
    thread_version = services.thread_version(conversation, user)
    context = _visitor_sidebar(user, host, active_id=conversation.pk)
    context.update(
        {
            "conversation": conversation,
            "title": _visitor_title(conversation, user),
            "subtitle": (
                _("Conversation with the administrators")
                if conversation.is_administrators
                else _("Private conversation")
            ),
            "avatar": _visitor_avatar(conversation, user),
            "days": _visitor_days(conversation, user, host),
            "thread_version": thread_version,
            "updates_url": reverse("messaging:updates", args=[conversation.pk]),
            "can_reply": services.can_reply(conversation, user),
            "send_url": reverse("messaging:send", args=[conversation.pk]),
            "video_search_url": reverse("messaging:video_search"),
            "max_length": MAX_MESSAGE_LENGTH,
            "audio_max_seconds": audio.MAX_AUDIO_SECONDS,
        }
    )
    return render(request, "messaging/thread.html", context)


@login_required
@require_POST
def send(request, conversation_id):
    user = request.user
    services.touch_presence(user)
    conversation = get_object_or_404(Conversation, pk=conversation_id)
    if not services.can_view(conversation, user):
        raise Http404
    staff = user_can_read(user)
    back = _thread_url(staff, conversation)
    ajax = _wants_json(request)

    def refuse(text, status=400):
        if ajax:
            return JsonResponse({"ok": False, "error": text}, status=status)
        messages.error(request, text)
        return redirect(back)

    if not services.can_reply(conversation, user):
        return refuse(_("You cannot reply to this conversation."), status=403)

    body = (request.POST.get("body") or "").strip()
    audio_file = request.FILES.get("audio")
    if audio_file is None and not body:
        return refuse(_("Write something first."))
    if len(body) > MAX_MESSAGE_LENGTH:
        return refuse(
            _("Messages can be at most %(limit)s characters long.")
            % {"limit": MAX_MESSAGE_LENGTH}
        )

    limit = int(getattr(settings, "MESSAGE_HOURLY_LIMIT", 0) or 0)
    if limit and not staff and services.sent_in_last_hour(user) >= limit:
        return refuse(
            _("You have sent many messages recently. Please try again later."),
            status=429,
        )

    if audio_file is not None:
        max_mb = audio.MAX_AUDIO_BYTES // (1024 * 1024)
        if (audio_file.size or 0) > audio.MAX_AUDIO_BYTES:
            return refuse(
                _("Voice messages can be at most %(size)s MB.") % {"size": max_mb}
            )
        data = audio_file.read()
        if not data:
            return refuse(_("The voice message is empty."))
        if len(data) > audio.MAX_AUDIO_BYTES:
            return refuse(
                _("Voice messages can be at most %(size)s MB.") % {"size": max_mb}
            )
        sniffed = audio.sniff_audio(data)
        if sniffed is None:
            return refuse(
                _("That file is not an audio recording the browser can play.")
            )
        mime, extension = sniffed
        try:
            stored = audio.store_audio(data, mime, extension)
        except audio.AudioError:
            return refuse(
                _("Could not save the voice message. Please try again."),
                status=503,
            )
        services.send_audio(
            conversation,
            user,
            stored,
            mime,
            duration=_parse_duration(request.POST.get("duration")),
            body=body,
        )
    else:
        services.send(conversation, user, body)
    if ajax:
        return JsonResponse({"ok": True})
    return redirect(back)


@login_required
@require_GET
def message_audio(request, message_id):
    """Stream a voice message to the people who can see its conversation."""
    user = request.user
    message = get_object_or_404(
        Message.objects.select_related("conversation"), pk=message_id
    )
    if not message.audio_path or not services.can_view(message.conversation, user):
        raise Http404
    content_type = message.audio_mime or "application/octet-stream"
    range_header = request.headers.get("Range")
    if audio.is_local(message.audio_path):
        name = message.audio_path[len(audio.LOCAL_PREFIX) :]
        return audio.local_response(name, content_type, range_header)
    try:
        obj = r2_storage.get_object(message.audio_path, range_header=range_header)
    except r2_storage.StorageError:
        raise Http404("Voice message not found.")
    return audio.r2_response(obj, content_type)


@login_required
def updates(request, conversation_id):
    """What changed in a thread since the page last looked, for the live messenger.

    The page sends the version it already shows. When that still matches nothing
    is rendered, so most polls cost one small query.
    """
    user = request.user
    conversation = get_object_or_404(
        Conversation.objects.select_related("first_user__profile", "second_user__profile"),
        pk=conversation_id,
    )
    if not services.can_view(conversation, user):
        raise Http404
    services.touch_presence(user)
    host = request.get_host()
    thread_version = services.thread_version(conversation, user)
    staff = user_can_read(user)
    payload = {
        "thread_version": thread_version,
        "thread_html": None,
        "sidebar_version": None,
        "sidebar_html": None,
    }
    if request.GET.get("thread") != thread_version:
        # Only news from the other side is read here. Opening the thread again
        # for a read receipt would make two open threads keep answering each other.
        if services.unread_messages(conversation, user):
            services.mark_read(conversation, user)
        if staff:
            days = _monitor_days(conversation, host, _stored(conversation))
            template = "messaging/_log.html"
        else:
            days = _visitor_days(conversation, user, host)
            template = "messaging/_bubbles.html"
        payload["thread_html"] = render_to_string(template, {"days": days}, request=request)
    if not staff and "sidebar" in request.GET:
        list_version = services.list_version(user)
        payload["sidebar_version"] = list_version
        if list_version != request.GET.get("sidebar"):
            context = _visitor_sidebar(user, host, active_id=conversation.pk)
            payload["sidebar_html"] = render_to_string(
                "messaging/_list.html", context, request=request
            )
    return JsonResponse(payload)


@login_required
def list_updates(request):
    """The conversation list on its own, for a visitor looking at the inbox."""
    user = request.user
    if user_can_read(user):
        raise Http404
    services.touch_presence(user)
    version = services.list_version(user)
    payload = {"sidebar_version": version, "sidebar_html": None}
    if request.GET.get("sidebar") != version:
        context = _visitor_sidebar(user, request.get_host())
        payload["sidebar_html"] = render_to_string("messaging/_list.html", context, request=request)
    return JsonResponse(payload)


def _notification_sender(conversation: Conversation, viewer, staff: bool) -> tuple[str, dict]:
    """Who wrote the last message of a conversation, as the viewer should read it."""
    if conversation.is_administrators:
        if conversation.last_sender_id == conversation.first_user_id:
            user = conversation.first_user
            name = services.account_label(user) if staff else services.display_name(user)
            return name, _avatar(user)
        return _("Administrators"), _admin_avatar()
    partner = _partner(conversation, viewer)
    if partner is None:
        name = _("Deleted account")
        return name, _avatar_for(name)
    name = services.account_label(partner) if staff else services.display_name(partner)
    return name, _avatar(partner)


@login_required
@require_GET
@never_cache
def notifications(request):
    """Unread conversations for the live badges, toasts and browser alerts.

    Visitors get what is waiting for them in their conversations. Staff get the
    threads with the administrators where the visitor wrote last; a colleague's
    reply is not announced as a new message, and member-to-member chats stay
    private. The ``unread`` count matches the badges rendered by the pages.
    """
    user = request.user
    staff = user_can_read(user)
    host = request.get_host()
    if staff:
        scope = Conversation.objects.filter(second_user__isnull=True)
    else:
        scope = services.visible_to(user)
    unread = list(
        services.with_activity(scope, user)
        .filter(services.unread_filter())
        .select_related("first_user__profile", "second_user__profile")
        .order_by("-last_at", "-id")
    )
    items = []
    for conversation in unread:
        if conversation.last_sender_id == user.pk:
            continue
        if staff and conversation.last_sender_id != conversation.first_user_id:
            continue
        if len(items) >= NOTIFY_LIMIT:
            break
        sender, avatar = _notification_sender(conversation, user, staff)
        items.append(
            {
                "id": conversation.last_id,
                "conversation": conversation.pk,
                "sender": sender,
                "preview": _message_preview(
                    conversation.last_body,
                    conversation.last_audio_path,
                    conversation.last_audio_duration,
                    host,
                ),
                "audio": bool(conversation.last_audio_path),
                "url": _thread_url(staff, conversation),
                "at": conversation.last_at.isoformat() if conversation.last_at else "",
                "avatar": avatar,
            }
        )
    return JsonResponse({"unread": len(unread), "items": items})


@login_required
def video_search(request):
    """Videos that can be shared in a message: the newest, or those matching a title."""
    user = request.user
    if user_can_read(user) and not user_can_write(user):
        raise PermissionDenied
    query = (request.GET.get("q") or "").strip()[:100]
    videos = Video.objects.select_related("user", "orator")
    if query:
        videos = videos.filter(title__icontains=query)
    results = [
        {
            "title": video.title,
            "channel": links.channel_name(video),
            "image": video.display_thumbnail_url,
            "url": request.build_absolute_uri(reverse("videos:detail", args=[video.pk])),
        }
        for video in videos.order_by("-created_at")[: links.PICKER_LIMIT]
    ]
    return JsonResponse({"results": results})


@login_required
@require_POST
def start(request):
    user = request.user
    staff = user_can_read(user)
    if staff and not user_can_write(user):
        raise PermissionDenied(_("Only administrators with write access can start conversations."))
    services.touch_presence(user)

    target_id = _parse_id(request.POST.get("user_id"))
    if staff:
        candidates = services.members()
    else:
        # Members can reach offline members too; guests and online guests are
        # reachable only while online on the messages page.
        candidates = services.messageable_targets(user)
    target = candidates.filter(pk=target_id).first() if target_id else None
    if target is None:
        messages.error(request, _("That person is not available right now."))
        return redirect(_home_url(staff))
    if target.pk == user.pk:
        messages.error(request, _("You cannot message yourself."))
        return redirect(_home_url(staff))

    if staff:
        conversation = services.administrators_thread(target)
        return redirect("dashboard:message_thread", conversation.pk)
    conversation = services.direct_thread(user, target)
    return redirect("messaging:thread", conversation.pk)


@never_cache
@read_required
def manage_list(request):
    user = request.user
    can_write = user_can_write(user)
    date_from, date_from_value = _parse_local_datetime(request.GET.get("from"))
    date_to, date_to_value = _parse_local_datetime(request.GET.get("to"))
    guest_context = _guest_roster(request, timezone.now(), date_from, date_to)
    kind = request.GET.get("kind") or "all"
    if kind not in MANAGE_FILTERS:
        kind = "all"
    query = (request.GET.get("q") or "").strip()[:100]
    find = (request.GET.get("find") or "").strip()[:100] if can_write else ""
    host = request.get_host()

    admin_scope = Conversation.objects.filter(second_user__isnull=True)
    administrators = services.with_activity(admin_scope, user)
    if date_from is not None or date_to is not None:
        conversations = services.with_activity(
            admin_scope, user, start=date_from, end=date_to
        )
    else:
        conversations = administrators
    conversations = conversations.select_related("first_user__profile", "second_user__profile")
    if kind == "unread":
        conversations = conversations.filter(services.unread_filter())
    if query:
        message_matches = Message.objects.filter(body__icontains=query)
        if date_from is not None:
            message_matches = message_matches.filter(created_at__gte=date_from)
        if date_to is not None:
            message_matches = message_matches.filter(created_at__lte=date_to)
        conversations = conversations.filter(
            Q(first_user__username__icontains=query)
            | Q(first_user__first_name__icontains=query)
            | Q(pk__in=message_matches.values("conversation_id"))
        )

    return render(
        request,
        "messaging/manage_list.html",
        {
            "active_tab": "messages",
            "rows": [
                _monitor_row(conversation, host)
                for conversation in conversations.order_by("-last_at", "-id")
            ],
            "filters": _manage_filters(kind, query, date_from_value, date_to_value),
            "kind": kind,
            "query": query,
            "date_from": date_from_value,
            "date_to": date_to_value,
            "clear_dates_url": _list_url(kind, query),
            "clear_search_url": _list_url(kind, "", date_from_value, date_to_value),
            "can_write": can_write,
            "find_url": reverse("dashboard:messages"),
            "find_query": find,
            "find_short": 0 < len(find) < services.SEARCH_MIN_LENGTH,
            "member_results": _member_rows(services.find_members(find)),
            "stats": {
                "awaiting": administrators.filter(last_sender_id=F("first_user_id")).count(),
                "unread": services.unread_count(user),
                "administrators": administrators.count(),
            },
            **guest_context,
        },
    )


@read_required
def manage_thread(request, conversation_id):
    user = request.user
    conversation = get_object_or_404(
        Conversation.objects.select_related("first_user__profile", "second_user__profile"),
        pk=conversation_id,
    )
    if not services.can_view(conversation, user):
        raise Http404
    services.mark_read(conversation, user)
    host = request.get_host()
    thread_version = services.thread_version(conversation, user)
    stored = _stored(conversation)
    return render(
        request,
        "messaging/manage_thread.html",
        {
            "active_tab": "messages",
            "conversation": conversation,
            "title": _monitor_title(conversation),
            "subtitle": _("Conversation with the administrators"),
            "days": _monitor_days(conversation, host, stored),
            "thread_version": thread_version,
            "updates_url": reverse("messaging:updates", args=[conversation.pk]),
            "participants": _participants(conversation),
            "message_count": len(stored),
            "started_at": conversation.created_at,
            "last_at": stored[-1].created_at if stored else None,
            "can_reply": services.can_reply(conversation, user),
            "send_url": reverse("messaging:send", args=[conversation.pk]),
            "video_search_url": reverse("messaging:video_search"),
            "max_length": MAX_MESSAGE_LENGTH,
            "audio_max_seconds": audio.MAX_AUDIO_SECONDS,
        },
    )
