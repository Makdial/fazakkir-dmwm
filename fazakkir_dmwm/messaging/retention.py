"""Delete private messages after a week.

Every message on the Messages page - text and voice notes - is kept for
``MESSAGE_RETENTION_DAYS`` days (7 by default). A daemon thread in the web
process sweeps expired messages hourly, and ``python manage.py purgemessages``
does the same on demand for hosts that prefer an external cron job. Voice-note
files are removed from storage at the same time as their database rows.
"""
from __future__ import annotations

import logging
import threading
import time
from datetime import timedelta

from django.conf import settings
from django.db import close_old_connections
from django.utils import timezone

from . import audio
from .models import Message

logger = logging.getLogger(__name__)

DEFAULT_RETENTION_DAYS = 7
SWEEP_INTERVAL_SECONDS = 60 * 60
STARTUP_DELAY_SECONDS = 30
BATCH_SIZE = 500

_scheduler_lock = threading.Lock()
_scheduler_started = False


def retention_days() -> int:
    try:
        return int(getattr(settings, "MESSAGE_RETENTION_DAYS", DEFAULT_RETENTION_DAYS))
    except (TypeError, ValueError):
        return DEFAULT_RETENTION_DAYS


def cutoff_for(days=None, now=None):
    """The moment before which messages count as expired, or ``None`` if disabled."""
    if days is None:
        days = retention_days()
    if days <= 0:
        return None
    return (now or timezone.now()) - timedelta(days=days)


def _delete_audio(path: str) -> None:
    try:
        audio.delete_audio(path)
    except audio.AudioError:
        # The database row still goes away; only the stored file is left behind.
        logger.warning("Could not delete voice message file %s", path, exc_info=True)


def purge_old_messages(now=None, days=None) -> int:
    """Delete expired messages (and their voice notes) and return how many went."""
    cutoff = cutoff_for(days=days, now=now)
    if cutoff is None:
        return 0
    deleted = 0
    while True:
        batch = list(
            Message.objects.filter(created_at__lt=cutoff)
            .values_list("pk", "audio_path")
            .order_by("pk")[:BATCH_SIZE]
        )
        if not batch:
            break
        for _pk, path in batch:
            if path:
                _delete_audio(path)
        pks = [pk for pk, _path in batch]
        deleted += Message.objects.filter(pk__in=pks).delete()[0]
        if len(batch) < BATCH_SIZE:
            break
    if deleted:
        logger.info("Deleted %s expired private message(s)", deleted)
    return deleted


def _sweep_loop() -> None:
    time.sleep(STARTUP_DELAY_SECONDS)
    while True:
        try:
            close_old_connections()
            purge_old_messages()
        except Exception:  # noqa: BLE001
            logger.warning("Could not delete expired private messages", exc_info=True)
        finally:
            close_old_connections()
        time.sleep(SWEEP_INTERVAL_SECONDS)


def start_scheduler() -> bool:
    """Start the hourly cleanup thread once per process."""
    global _scheduler_started
    with _scheduler_lock:
        if _scheduler_started:
            return False
        _scheduler_started = True
    threading.Thread(
        target=_sweep_loop, name="message-retention", daemon=True
    ).start()
    return True
