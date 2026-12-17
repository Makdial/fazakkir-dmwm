"""Pages for private messages.

Visitors (guests and members) use the inbox at ``/messages/``. Administrators
are sent to the dashboard's Messages section, where they can check every
conversation and answer the ones written to the administrators.
"""
from __future__ import annotations

from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from core.permissions import login_required, read_required, user_can_read, user_can_write

from . import services
from .models import MAX_MESSAGE_LENGTH, Conversation, Message

MANAGE_FILTERS = ("all", "unread", "administrators", "direct")


def _home_url(staff: bool) -> str:
    return reverse("dashboard:messages") if staff else reverse("messaging:inbox")


def _thread_url(staff: bool, conversation: Conversation) -> str:
    if staff:
        return reverse("dashboard:message_thread", args=[conversation.pk])
    return reverse("messaging:thread", args=[conversation.pk])


def _list_url(kind: str, query: str = "") -> str:
    params = {"kind": kind}
    if query:
        params["q"] = query
    return f"{reverse('dashboard:messages')}?{urlencode(params)}"


def _parse_id(value) -> int | None:
    value = (value or "").strip()
    if value.isdigit() and len(value) <= 18:
        return int(value)
    return None


def _member_rows(members) -> list[dict]:
    return [{"id": member.pk, "label": services.account_label(member)} for member in members]


def _partner(conversation: Conversation, viewer):
    if conversation.first_user_id == viewer.pk:
        return conversation.second_user
    return conversation.first_user


def _visitor_title(conversation: Conversation, viewer) -> str:
    if conversation.is_administrators:
        return _("Administrators")
    return services.display_name(_partner(conversation, viewer))


def _visitor_row(conversation: Conversation, viewer) -> dict:
    title = _visitor_title(conversation, viewer)
    return {
        "conversation": conversation,
        "title": title,
        "initial": title[:1].upper(),
        "preview": conversation.last_body,
        "from_me": conversation.last_sender_id == viewer.pk,
        "sent_at": conversation.last_at,
        "unread": services.is_unread(conversation),
    }


def _visitor_entry(message, conversation: Conversation, viewer) -> dict:
    mine = message.sender_id == viewer.pk
    if mine:
        author = _("You")
    elif conversation.is_administrators:
        author = _("Administrators")
    elif message.sender is None:
        author = _("Deleted account")
    else:
        author = services.display_name(message.sender)
    return {
        "body": message.body,
        "created_at": message.created_at,
        "author": author,
        "align_end": mine,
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


def _monitor_row(conversation: Conversation) -> dict:
    administrators = conversation.is_administrators
    return {
        "conversation": conversation,
        "title": _monitor_title(conversation),
        "caption": _("With the administrators") if administrators else _("Member to member"),
        "is_administrators": administrators,
        "unread": administrators and services.is_unread(conversation),
        "by": _sender_label(conversation, conversation.last_sender_id),
        "preview": conversation.last_body,
        "sent_at": conversation.last_at,
    }


def _monitor_entry(message, conversation: Conversation) -> dict:
    if message.sender is not None:
        author = services.account_label(message.sender)
    elif conversation.is_administrators:
        author = _("Administrators")
    else:
        author = _("Deleted account")
    return {
        "body": message.body,
        "created_at": message.created_at,
        "author": author,
        "align_end": message.sender_id != conversation.first_user_id,
    }


def _manage_filters(active: str, query: str) -> list[dict]:
    labels = [
        ("all", _("All")),
        ("unread", _("Unread")),
        ("administrators", _("With the administrators")),
        ("direct", _("Member to member")),
    ]
    return [
        {"label": label, "url": _list_url(key, query), "active": key == active}
        for key, label in labels
    ]


@login_required
def inbox(request):
    user = request.user
    if user_can_read(user):
        return redirect("dashboard:messages")

    conversations = (
        services.with_activity(services.visible_to(user), user)
        .select_related("first_user__profile", "second_user__profile")
        .order_by("-last_at", "-id")
    )
    can_find = not services.is_guest(user)
    find = (request.GET.get("find") or "").strip()[:100] if can_find else ""
    return render(
        request,
        "messaging/inbox.html",
        {
            "rows": [_visitor_row(conversation, user) for conversation in conversations],
            "can_find": can_find,
            "find_url": reverse("messaging:inbox"),
            "find_query": find,
            "find_short": 0 < len(find) < services.SEARCH_MIN_LENGTH,
            "member_results": _member_rows(services.find_members(find, exclude=user)),
        },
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
    services.mark_read(conversation, user)
    return render(
        request,
        "messaging/thread.html",
        {
            "conversation": conversation,
            "title": _visitor_title(conversation, user),
            "entries": [
                _visitor_entry(message, conversation, user)
                for message in conversation.messages.select_related("sender__profile")
            ],
            "can_reply": services.can_reply(conversation, user),
            "send_url": reverse("messaging:send", args=[conversation.pk]),
        },
    )


@login_required
@require_POST
def send(request, conversation_id):
    user = request.user
    conversation = get_object_or_404(Conversation, pk=conversation_id)
    if not services.can_view(conversation, user):
        raise Http404
    staff = user_can_read(user)
    back = _thread_url(staff, conversation)
    if not services.can_reply(conversation, user):
        messages.error(request, _("You cannot reply to this conversation."))
        return redirect(back)

    body = (request.POST.get("body") or "").strip()
    if not body:
        messages.error(request, _("Write something first."))
        return redirect(back)
    if len(body) > MAX_MESSAGE_LENGTH:
        messages.error(
            request,
            _("Messages can be at most %(limit)s characters long.") % {"limit": MAX_MESSAGE_LENGTH},
        )
        return redirect(back)

    limit = int(getattr(settings, "MESSAGE_HOURLY_LIMIT", 0) or 0)
    if limit and not staff and services.sent_in_last_hour(user) >= limit:
        messages.error(request, _("You have sent many messages recently. Please try again later."))
        return redirect(back)

    services.send(conversation, user, body)
    return redirect(back)


@login_required
@require_POST
def start(request):
    user = request.user
    if services.is_guest(user):
        messages.error(request, _("Guests can write to the administrators only."))
        return redirect("messaging:inbox")
    staff = user_can_read(user)
    if staff and not user_can_write(user):
        raise PermissionDenied(_("Only administrators with write access can start conversations."))

    target_id = _parse_id(request.POST.get("user_id"))
    target = services.members().filter(pk=target_id).first() if target_id else None
    if target is None:
        messages.error(request, _("No member matches that search."))
        return redirect(_home_url(staff))
    if target.pk == user.pk:
        messages.error(request, _("You cannot message yourself."))
        return redirect(_home_url(staff))

    if staff:
        conversation = services.administrators_thread(target)
        return redirect("dashboard:message_thread", conversation.pk)
    conversation = services.direct_thread(user, target)
    return redirect("messaging:thread", conversation.pk)


@read_required
def manage_list(request):
    user = request.user
    can_write = user_can_write(user)
    kind = request.GET.get("kind") or "all"
    if kind not in MANAGE_FILTERS:
        kind = "all"
    query = (request.GET.get("q") or "").strip()[:100]
    find = (request.GET.get("find") or "").strip()[:100] if can_write else ""

    conversations = services.with_activity(Conversation.objects.all(), user).select_related(
        "first_user__profile", "second_user__profile"
    )
    if kind == "administrators":
        conversations = conversations.filter(second_user__isnull=True)
    elif kind == "direct":
        conversations = conversations.filter(second_user__isnull=False)
    elif kind == "unread":
        conversations = conversations.filter(second_user__isnull=True).filter(
            services.unread_filter()
        )
    if query:
        conversations = conversations.filter(
            Q(first_user__username__icontains=query)
            | Q(first_user__first_name__icontains=query)
            | Q(second_user__username__icontains=query)
            | Q(second_user__first_name__icontains=query)
            | Q(pk__in=Message.objects.filter(body__icontains=query).values("conversation_id"))
        )

    return render(
        request,
        "messaging/manage_list.html",
        {
            "active_tab": "messages",
            "rows": [
                _monitor_row(conversation)
                for conversation in conversations.order_by("-last_at", "-id")
            ],
            "filters": _manage_filters(kind, query),
            "kind": kind,
            "query": query,
            "can_write": can_write,
            "find_url": reverse("dashboard:messages"),
            "find_query": find,
            "find_short": 0 < len(find) < services.SEARCH_MIN_LENGTH,
            "member_results": _member_rows(services.find_members(find)),
            "administrators_total": services.with_activity(
                Conversation.objects.filter(second_user__isnull=True), user
            ).count(),
            "direct_total": services.with_activity(
                Conversation.objects.filter(second_user__isnull=False), user
            ).count(),
        },
    )


@read_required
def manage_thread(request, conversation_id):
    user = request.user
    conversation = get_object_or_404(
        Conversation.objects.select_related("first_user__profile", "second_user__profile"),
        pk=conversation_id,
    )
    services.mark_read(conversation, user)
    return render(
        request,
        "messaging/manage_thread.html",
        {
            "active_tab": "messages",
            "conversation": conversation,
            "title": _monitor_title(conversation),
            "subtitle": (
                _("Conversation with the administrators")
                if conversation.is_administrators
                else _("Member to member")
            ),
            "entries": [
                _monitor_entry(message, conversation)
                for message in conversation.messages.select_related("sender__profile")
            ],
            "can_reply": services.can_reply(conversation, user),
            "send_url": reverse("messaging:send", args=[conversation.pk]),
        },
    )
