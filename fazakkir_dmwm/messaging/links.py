"""Links in private messages.

A message shows each link as clickable text. Its first link also gets a card: a
video on this site or on YouTube shows its picture and title, and any other link
shows its site name. Cards are built from the link alone, so opening a thread
never makes the server or the browser visit another page first.
"""
import re
from urllib.parse import urlsplit

from django.db.models import Q
from django.urls import reverse
from django.utils.translation import gettext as _

from videos.models import Video, youtube_id_from_url

PICKER_LIMIT = 8
URL_PATTERN = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
SITE_VIDEO_PATH = re.compile(r"/(\d+)")
CLOSING_BRACKETS = {")": "(", "]": "[", "}": "{"}
TRAILING_PUNCTUATION = ".,;:!?"
YOUTUBE_THUMBNAIL = "https://img.youtube.com/vi/{}/hqdefault.jpg"


def _trimmed(url):
    """Leave out the punctuation that ends a sentence, not the link itself."""
    while url:
        last = url[-1]
        if last in TRAILING_PUNCTUATION:
            url = url[:-1]
        elif last in CLOSING_BRACKETS and url.count(last) > url.count(CLOSING_BRACKETS[last]):
            url = url[:-1]
        else:
            break
    return url


def _is_web_address(url):
    try:
        return bool(urlsplit(url).hostname)
    except ValueError:
        return False


def _text(value):
    return {"text": value, "url": "", "external": False}


def split_message(body, host):
    """The message as plain text and links, in order.

    Each part has ``text``, ``url`` (empty for plain text) and ``external``, which
    is true when the link leaves this site.
    """
    parts = []
    position = 0
    for match in URL_PATTERN.finditer(body):
        url = _trimmed(match.group(0))
        if not _is_web_address(url):
            continue
        if match.start() > position:
            parts.append(_text(body[position : match.start()]))
        parts.append(
            {
                "text": url,
                "url": url,
                "external": urlsplit(url).netloc.lower() != host.lower(),
            }
        )
        position = match.start() + len(url)
    if position < len(body):
        parts.append(_text(body[position:]))
    return parts


def site_video_id(url, host):
    """The id of the video a link on this site opens (``/<id>``), or None."""
    parts = urlsplit(url)
    if parts.netloc.lower() != host.lower():
        return None
    match = SITE_VIDEO_PATH.fullmatch(parts.path)
    return int(match.group(1)) if match else None


def channel_name(video):
    """Who a video is credited to: its orator when one is set, otherwise its uploader."""
    return video.orator.name if video.orator_id else video.user.username


def preview_label(body, host):
    """'Video link' or 'Link' when a message is nothing but one link, otherwise ''."""
    parts = split_message((body or "").strip(), host)
    found = [part for part in parts if part["url"]]
    words = [
        part
        for part in parts
        if not part["url"] and part["text"].strip(" \t\r\n" + TRAILING_PUNCTUATION)
    ]
    if len(found) != 1 or words:
        return ""
    url = found[0]["url"]
    if site_video_id(url, host) is not None or youtube_id_from_url(url):
        return _("Video link")
    return _("Link")


def attach_links(entries, host):
    """Give each message its parts and its card, in place.

    Only the first link of a message gets a card, so a message with several links
    stays easy to read.
    """
    pending = []
    site_ids = set()
    youtube_ids = set()
    for entry in entries:
        entry["parts"] = split_message(entry["body"], host)
        entry["card"] = None
        url = next((part["url"] for part in entry["parts"] if part["url"]), "")
        if not url:
            continue
        site_id = site_video_id(url, host)
        youtube_id = youtube_id_from_url(url)
        if site_id is not None:
            site_ids.add(site_id)
        if youtube_id:
            youtube_ids.add(youtube_id)
        pending.append((entry, url, site_id, youtube_id))
    if not pending:
        return
    videos = {video.pk: video for video in _videos_by_id(site_ids)}
    imported = _imported_by_youtube(youtube_ids)
    for entry, url, site_id, youtube_id in pending:
        entry["card"] = _card(url, site_id, youtube_id, videos, imported)


def _videos_by_id(ids):
    if not ids:
        return []
    return Video.objects.select_related("user", "orator").filter(pk__in=ids)


def _imported_by_youtube(youtube_ids):
    """Videos on this site that were imported from one of these YouTube links."""
    if not youtube_ids:
        return {}
    condition = Q()
    for youtube_id in youtube_ids:
        condition |= Q(youtube_url__contains=youtube_id)
    found = {}
    for video in Video.objects.select_related("user", "orator").filter(condition):
        video_id = youtube_id_from_url(video.youtube_url)
        if video_id in youtube_ids:
            found.setdefault(video_id, video)
    return found


def _card(url, site_id, youtube_id, videos, imported):
    video = videos.get(site_id) if site_id is not None else None
    if video is None and youtube_id:
        video = imported.get(youtube_id)
        if video is None:
            return {
                "kind": "youtube",
                "label": "YouTube",
                "title": _("YouTube video"),
                "image": YOUTUBE_THUMBNAIL.format(youtube_id),
                "detail": "",
                "href": url,
                "external": True,
            }
    if video is not None:
        return {
            "kind": "video",
            "label": _("Video"),
            "title": video.title,
            "image": video.display_thumbnail_url,
            "detail": channel_name(video),
            "href": reverse("videos:detail", args=[video.pk]),
            "external": False,
        }
    return {
        "kind": "link",
        "label": _("Link"),
        "title": (urlsplit(url).hostname or "").removeprefix("www."),
        "image": "",
        "detail": url.split("://", 1)[-1],
        "href": url,
        "external": True,
    }
