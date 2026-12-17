"""Rules for private messages: who may write to whom, and what is unread.

Every visitor (guest or member) has one thread with the administrators. Members
can also open a conversation with another member, which stays private to the two
of them. Administrators see the threads with the administrators from the dashboard
and answer them.
"""
from __future__ import annotations

from datetime import timedelta

from django.contrib.auth.models import User
from django.db.models import F, Max, OuterRef, Q, Subquery
from django.utils import timezone
from django.utils.translation import gettext as _

from accounts.models import Profile
from core.permissions import user_can_read, user_can_write

from .models import Conversation, ConversationRead, Message

SEARCH_LIMIT = 10
SEARCH_MIN_LENGTH = 2


def is_guest(user) -> bool:
    try:
        return user.profile.is_guest
    except Profile.DoesNotExist:
        return False


def display_name(user) -> str:
    """The name shown to the other person. Guests are anonymous, so they are numbered."""
    if is_guest(user):
        return _("Guest #%(number)s") % {"number": user.pk}
    return user.first_name or user.username


def account_label(user) -> str:
    """The name shown to administrators, with the username so similar names stay distinct."""
    if user.first_name and not is_guest(user):
        return f"{user.first_name} ({user.username})"
    return display_name(user)


def members():
    """Registered members: not administrators, not guests and not blocked."""
    return User.objects.filter(
        is_active=True,
        is_superuser=False,
        profile__access_level=Profile.Access.MEMBER,
        profile__is_guest=False,
    )


def find_members(query: str, exclude=None) -> list:
    query = (query or "").strip()
    if len(query) < SEARCH_MIN_LENGTH:
        return []
    found = members().filter(Q(username__icontains=query) | Q(first_name__icontains=query))
    if exclude is not None:
        found = found.exclude(pk=exclude.pk)
    return list(found.select_related("profile").order_by("first_name", "username")[:SEARCH_LIMIT])


def administrators_thread(visitor) -> Conversation:
    conversation, _created = Conversation.objects.get_or_create(
        first_user=visitor, second_user=None
    )
    return conversation


def direct_thread(user, other) -> Conversation:
    first, second = sorted((user, other), key=lambda account: account.pk)
    conversation, _created = Conversation.objects.get_or_create(
        first_user=first, second_user=second
    )
    return conversation


def visible_to(user):
    return Conversation.objects.filter(Q(first_user=user) | Q(second_user=user))


def with_activity(conversations, viewer):
    """Annotate conversations with their latest message and the viewer's read marker.

    Threads without any message are left out: an empty thread is only a place to
    write from, so it is neither listed nor counted as unread.
    """
    latest = Message.objects.filter(conversation=OuterRef("pk")).order_by("-created_at", "-id")
    read = ConversationRead.objects.filter(conversation=OuterRef("pk"), user=viewer)
    return conversations.annotate(
        last_at=Subquery(latest.values("created_at")[:1]),
        last_body=Subquery(latest.values("body")[:1]),
        last_sender_id=Subquery(latest.values("sender_id")[:1]),
        read_at=Subquery(read.values("last_read_at")[:1]),
    ).filter(last_at__isnull=False)


def unread_filter() -> Q:
    return Q(read_at__isnull=True) | Q(last_at__gt=F("read_at"))


def is_unread(conversation) -> bool:
    """Whether a conversation annotated by :func:`with_activity` has news for the viewer."""
    if conversation.last_at is None:
        return False
    return conversation.read_at is None or conversation.last_at > conversation.read_at


def unread_count(viewer) -> int:
    """How many conversations are waiting for this account to read them.

    Administrators are counted on the threads with the administrators only:
    member-to-member conversations are private to the two members.
    """
    if not (viewer and viewer.is_authenticated):
        return 0
    if user_can_read(viewer):
        scope = Conversation.objects.filter(second_user__isnull=True)
    else:
        scope = visible_to(viewer)
    return with_activity(scope, viewer).filter(unread_filter()).count()


def mark_read(conversation, user, at=None) -> None:
    ConversationRead.objects.update_or_create(
        conversation=conversation,
        user=user,
        defaults={"last_read_at": at or timezone.now()},
    )


def can_view(conversation, user) -> bool:
    if user_can_read(user):
        return conversation.is_administrators
    return conversation.includes(user)


def can_reply(conversation, user) -> bool:
    if user_can_read(user):
        return conversation.is_administrators and user_can_write(user)
    return conversation.includes(user)


def send(conversation, sender, body) -> Message:
    message = Message.objects.create(conversation=conversation, sender=sender, body=body)
    mark_read(conversation, sender, at=message.created_at)
    return message


def sent_in_last_hour(user) -> int:
    return Message.objects.filter(
        sender=user, created_at__gte=timezone.now() - timedelta(hours=1)
    ).count()


def read_by_other(conversation, viewer):
    """When the other side of a thread last opened it, or None if they never have.

    On a thread with the administrators, the visitor's other side is every
    administrator, so the most recent of their reads counts.
    """
    reads = ConversationRead.objects.filter(conversation=conversation)
    if conversation.is_administrators:
        if viewer.pk == conversation.first_user_id:
            latest = reads.exclude(user_id=viewer.pk).aggregate(latest=Max("last_read_at"))
            return latest["latest"]
        other_id = conversation.first_user_id
    elif viewer.pk == conversation.first_user_id:
        other_id = conversation.second_user_id
    else:
        other_id = conversation.first_user_id
    return reads.filter(user_id=other_id).values_list("last_read_at", flat=True).first()


def _stamp(moment) -> int:
    return int(moment.timestamp() * 1_000_000) if moment else 0


def thread_version(conversation, viewer) -> str:
    """A token that changes when a thread gets a message or the other side reads it."""
    latest = conversation.messages.aggregate(latest=Max("id"))["latest"] or 0
    return f"{latest}.{_stamp(read_by_other(conversation, viewer))}"


def list_version(viewer) -> str:
    """A token that changes when a conversation the viewer can see gets a message, or the viewer reads one."""
    latest = Message.objects.filter(conversation__in=visible_to(viewer)).aggregate(
        latest=Max("id")
    )["latest"]
    opened = ConversationRead.objects.filter(user=viewer).aggregate(opened=Max("last_read_at"))
    return f"{latest or 0}.{_stamp(opened['opened'])}"


def unread_messages(conversation, viewer) -> int:
    """How many messages from the other side the viewer has not opened yet."""
    incoming = conversation.messages.exclude(sender=viewer)
    read_at = (
        ConversationRead.objects.filter(conversation=conversation, user=viewer)
        .values_list("last_read_at", flat=True)
        .first()
    )
    if read_at is not None:
        incoming = incoming.filter(created_at__gt=read_at)
    return incoming.count()
