"""Rules for private messages: who may write to whom, and what is unread.

Every visitor (guest or member) has one thread with the administrators. Members
and online guests can also open a conversation with another member or online
guest, which stays private to the two of them. Administrators see the threads
with the administrators from the dashboard and answer them.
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
# A visitor counts as online while the messages page has checked in within this
# window. The page polls every few seconds, so a closed tab drops off by itself.
ONLINE_WINDOW = timedelta(minutes=2)
# The poll runs every four seconds; avoid a database write on every request.
PRESENCE_WRITE_INTERVAL = timedelta(seconds=15)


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


def _visitors():
    """Everyone who uses the visitor messenger: members and guests, not staff."""
    return User.objects.filter(
        is_active=True,
        is_superuser=False,
        profile__access_level=Profile.Access.MEMBER,
    )


def touch_presence(user) -> None:
    """Mark ``user`` as online on the messages page, skipping staff accounts."""
    if not (user and user.is_authenticated):
        return
    now = timezone.now()
    stale = now - PRESENCE_WRITE_INTERVAL
    Profile.objects.filter(
        user=user, user__is_superuser=False, access_level=Profile.Access.MEMBER
    ).filter(Q(last_seen__isnull=True) | Q(last_seen__lt=stale)).update(last_seen=now)


def is_online(user) -> bool:
    """True when ``user`` is a visitor who has been on the messages page recently."""
    if not (user and user.is_authenticated):
        return False
    if user_can_read(user):
        return False
    return Profile.objects.filter(
        user=user, last_seen__gte=timezone.now() - ONLINE_WINDOW
    ).exists()


def online_visitors(viewer=None) -> list:
    """Members and guests currently online on the messages page, minus ``viewer``."""
    online = _visitors().filter(profile__last_seen__gte=timezone.now() - ONLINE_WINDOW)
    if viewer is not None and viewer.is_authenticated:
        online = online.exclude(pk=viewer.pk)
    return list(
        online.select_related("profile").order_by(
            "profile__is_guest", "first_name", "username", "pk"
        )
    )


def messageable_targets(user):
    """Who ``user`` may open a direct conversation with.

    Members can reach any active member at any time. Guests are anonymous and
    only exist while their browser session does, so they are reachable only
    while online; a guest can likewise write only to visitors who are online.
    """
    cutoff = timezone.now() - ONLINE_WINDOW
    accounts = _visitors()
    if is_guest(user):
        return accounts.filter(profile__last_seen__gte=cutoff)
    return accounts.filter(
        Q(profile__is_guest=False) | Q(profile__last_seen__gte=cutoff)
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


def with_activity(conversations, viewer, *, start=None, end=None):
    """Annotate conversations with their latest message and the viewer's read marker.

    Threads without any message are left out: an empty thread is only a place to
    write from, so it is neither listed nor counted as unread. When ``start``
    and/or ``end`` are given, "latest" means the latest message inside that
    range and conversations without a message in the range are left out too.
    """
    latest = Message.objects.filter(conversation=OuterRef("pk"))
    if start is not None:
        latest = latest.filter(created_at__gte=start)
    if end is not None:
        latest = latest.filter(created_at__lte=end)
    latest = latest.order_by("-created_at", "-id")
    read = ConversationRead.objects.filter(conversation=OuterRef("pk"), user=viewer)
    return conversations.annotate(
        last_id=Subquery(latest.values("id")[:1]),
        last_at=Subquery(latest.values("created_at")[:1]),
        last_body=Subquery(latest.values("body")[:1]),
        last_sender_id=Subquery(latest.values("sender_id")[:1]),
        last_audio_path=Subquery(latest.values("audio_path")[:1]),
        last_audio_duration=Subquery(latest.values("audio_duration")[:1]),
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


def send_audio(
    conversation, sender, audio_path, audio_mime, duration=0, body=""
) -> Message:
    message = Message.objects.create(
        conversation=conversation,
        sender=sender,
        body=body or "",
        audio_path=audio_path,
        audio_mime=audio_mime,
        audio_duration=max(0, int(duration or 0)),
    )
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


def list_version(viewer, online=None) -> str:
    """A token that changes when a conversation gets a message, the viewer reads
    one, or the set of visitors online on the messages page changes."""
    latest = Message.objects.filter(conversation__in=visible_to(viewer)).aggregate(
        latest=Max("id")
    )["latest"]
    opened = ConversationRead.objects.filter(user=viewer).aggregate(opened=Max("last_read_at"))
    if online is None:
        online = online_visitors(viewer)
    present = ",".join(str(person.pk) for person in online)
    return f"{latest or 0}.{_stamp(opened['opened'])}.{present}"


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
