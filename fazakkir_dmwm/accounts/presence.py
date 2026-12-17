"""Track when guest visitors are active anywhere on the platform.

The visitor messenger has its own presence (``Profile.last_seen``) for the
"Online now" list, updated only while the Messages page is open. The
administrator messages desk also lists every guest with whether they are
online anywhere on the site, when they were last active, how long they have
spent online and where they are from. This module records that from the
middleware on guest requests.
"""
from __future__ import annotations

from datetime import timedelta

from django.db.models import F, Q
from django.utils import timezone

from .models import Profile

# A guest counts as online while they made a request within this window.
ONLINE_WINDOW = timedelta(minutes=2)
# Skip the database write when the guest was recorded recently; the time since
# the previous request is still added to their total time online.
WRITE_INTERVAL = timedelta(seconds=15)


def touch_guest_activity(user, request=None) -> None:
    """Record a guest's request, accumulate their time online and their location."""
    if not (user and getattr(user, "is_authenticated", False)):
        return
    row = (
        Profile.objects.filter(user=user, is_guest=True)
        .values("pk", "last_active", "country", "continent")
        .first()
    )
    if row is None:
        return

    now = timezone.now()
    stale = now - WRITE_INTERVAL
    previous = row["last_active"]
    if previous is None or previous < stale:
        added = 0
        if previous is not None:
            gap = (now - previous).total_seconds()
            # Only count time inside one continuous visit; a long gap means
            # the guest left and came back later.
            if 0 < gap <= ONLINE_WINDOW.total_seconds():
                added = int(gap)
        # Re-check the condition in the UPDATE so two simultaneous requests
        # cannot add the same gap twice.
        Profile.objects.filter(pk=row["pk"]).filter(
            Q(last_active__isnull=True) | Q(last_active__lt=stale)
        ).update(last_active=now, online_seconds=F("online_seconds") + added)

    if request is not None and not row["country"] and not row["continent"]:
        try:
            from dashboard.geo import get_client_ip, resolve_location

            country, continent = resolve_location(get_client_ip(request))
        except Exception:  # noqa: BLE001
            return
        Profile.objects.filter(pk=row["pk"], country="", continent="").update(
            country=(country or "")[:64],
            continent=(continent or "")[:64],
        )
