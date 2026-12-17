"""Unread message count for the navigation bar and the dashboard tabs."""
from __future__ import annotations

from . import services


def inbox(request):
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return {"unread_messages": 0}
    return {"unread_messages": services.unread_count(user)}
