"""The blog newsletter: signed unsubscribe links and new-article e-mails."""
from __future__ import annotations

import logging

from django.conf import settings
from django.core import signing
from django.core.mail import send_mail
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import override

from . import content
from .models import Post, Subscriber

logger = logging.getLogger(__name__)

TOKEN_SALT = "blog-unsubscribe"


def unsubscribe_token(email: str) -> str:
    return signing.dumps(email.strip().lower(), salt=TOKEN_SALT)


def unsubscribe_email(token: str) -> str | None:
    try:
        return signing.loads(token, salt=TOKEN_SALT)
    except signing.BadSignature:
        return None


def send_newsletter(post_id: int, base_url: str) -> int:
    """Tell every active subscriber about an article, in their own language."""
    post = Post.objects.filter(pk=post_id).first()
    if post is None or not post.is_public:
        return 0
    base = base_url.rstrip("/")
    sent = 0
    for subscriber in Subscriber.objects.filter(is_active=True).order_by("pk"):
        language = subscriber.language
        text = content.localize(post, language)
        with override(language):
            article_url = base + reverse("blog:article", args=[post.slug])
            if text.translated:
                article_url += f"?lang={language}"
            unsubscribe_url = base + reverse(
                "blog:unsubscribe", args=[unsubscribe_token(subscriber.email)]
            )
            message = "\n\n".join(
                [
                    text.excerpt,
                    f"{_('Read the article')}: {article_url}",
                    "---",
                    _("You receive this because you subscribed to the Fazakkir blog.")
                    + f" {_('To stop receiving these e-mails, open')}: {unsubscribe_url}",
                ]
            )
            try:
                send_mail(
                    subject=text.title,
                    message=message,
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=[subscriber.email],
                )
            except Exception:  # noqa: BLE001 - one bad address must not stop the others
                logger.warning("Could not e-mail the article to %s", subscriber.email, exc_info=True)
                continue
        sent += 1
    return sent
