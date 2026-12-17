"""Private messages between visitors and the administrators, and between members.

A :class:`Conversation` is one private thread. It links two accounts (a direct
conversation between members) or one visitor with the administrators, in which
case ``second_user`` stays empty and every administrator can read and answer it.
"""
from django.conf import settings
from django.db import models
from django.db.models import Q

MAX_MESSAGE_LENGTH = 2000


class Conversation(models.Model):
    first_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="+",
    )
    second_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="+",
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["first_user", "second_user"],
                condition=Q(second_user__isnull=False),
                name="unique_direct_conversation",
            ),
            models.UniqueConstraint(
                fields=["first_user"],
                condition=Q(second_user__isnull=True),
                name="unique_administrators_conversation",
            ),
        ]

    def __str__(self):
        return f"Conversation {self.pk}"

    @property
    def is_administrators(self) -> bool:
        """True for a thread with the administrators, False for a member-to-member one."""
        return self.second_user_id is None

    def includes(self, user) -> bool:
        """True when ``user`` is one of the two people in this thread."""
        if not (user and user.is_authenticated):
            return False
        return user.pk in (self.first_user_id, self.second_user_id)


class Message(models.Model):
    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        related_name="messages",
    )
    # Cleared if the sender's account is deleted, so an administrator's reply
    # stays in the visitor's thread instead of disappearing with the account.
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sent_messages",
    )
    body = models.TextField(max_length=MAX_MESSAGE_LENGTH, blank=True, default="")
    # Voice notes live in private storage (Cloudflare R2 in production, media
    # storage locally). Only the storage key is kept here; the audio endpoint
    # streams it for the people in the conversation.
    audio_path = models.CharField(max_length=255, blank=True, default="")
    audio_mime = models.CharField(max_length=80, blank=True, default="")
    audio_duration = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self):
        if self.audio_path and not self.body:
            return "Voice message"
        return self.body[:60]

    @property
    def has_audio(self) -> bool:
        return bool(self.audio_path)


class ConversationRead(models.Model):
    """When one participant last opened a conversation. Newer messages are unread for them."""

    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        related_name="reads",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="conversation_reads",
    )
    last_read_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["conversation", "user"],
                name="unique_conversation_read",
            ),
        ]

    def __str__(self):
        return f"{self.user} read {self.conversation_id} at {self.last_read_at}"
