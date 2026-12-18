import base64
import binascii
import hashlib
from datetime import timedelta
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
from pathlib import Path

from urllib.parse import urlencode

from django.db import connection
from django.db.models import Count, Max, Q, Sum
from django.http import Http404, HttpResponse, JsonResponse, StreamingHttpResponse
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.http import require_GET, require_POST

from core.permissions import login_required, user_can_write, write_required

from .audio import (
    AudioExtractionError,
    as_seconds,
    duration_for_upload,
    extract_mp3,
    get_duration,
    materialize,
    prepare_mp3,
    youtube_info,
    youtube_ydl_options,
)
from .audio_tasks import clear_stale_jobs, schedule_audio_generation
from .duration_tasks import schedule_missing_durations
from .forms import OratorAlbumForm, VideoEditForm, VideoUploadForm
from .models import (
    Activity,
    Category,
    Comment,
    Orator,
    OratorAlbum,
    OratorPhoto,
    Playlist,
    PlaylistItem,
    SubtitleTrack,
    Video,
    VideoLike,
    VideoNote,
)
from .r2_storage import (
    StorageError,
    delete_file,
    get_object,
    is_configured,
    is_image,
    is_object_path,
    upload_audio,
    upload_thumbnail,
    upload_video,
)
from .subtitles import ALLOWED_SUBTITLE_EXTENSIONS, language_choices, label_for, normalize_to_vtt
from .transcription import (
    configuration_hint as subtitles_key_hint,
)
from .transcription import (
    is_configured as subtitles_configured,
)
from .transcription import (
    schedule_subtitle_generation,
)

logger = logging.getLogger(__name__)

# Where a viewer is sent when the library has nothing that matches. The same
# link works from every country and needs no API key: it is simply YouTube's
# own results page for the words the visitor typed.
YOUTUBE_SEARCH_URL = "https://www.youtube.com/results?"


def _register_play(request, video):
    """Count a view of ``video`` and start its MP3 if it has none yet.

    Shared by the watch page and the playback endpoint, so a video started from
    the queue (without its page being opened) counts the same as any other view.
    """
    video.views += 1
    video.save(update_fields=["views"])

    # Record a view for the daily usage dashboard.
    try:
        from dashboard.models import ActivityLog

        from dashboard.geo import get_client_ip, resolve_continent, resolve_country

        ip = get_client_ip(request)
        ActivityLog.objects.create(
            user=request.user if request.user.is_authenticated else None,
            video=video,
            kind=ActivityLog.KIND_VIEW,
            ip_address=ip,
            country=resolve_country(ip),
            continent=resolve_continent(ip),
        )
    except Exception:
        logger.debug("Could not record view activity", exc_info=True)

    # Play counts as "please give me the audio": if this video has no MP3 yet,
    # generate one in the background so the Listen / Download MP3 options show
    # up without the administrator having to do anything.
    if not video.has_audio and video.audio_status == "":
        if video.youtube_url:
            try:
                from .audio_tasks import schedule_youtube_audio

                schedule_youtube_audio(video.id)
            except Exception:  # noqa: BLE001
                pass
        else:
            schedule_audio_generation(video.id)

    # Lyrics and captions are just as useful as the MP3: generate them on the
    # first play when a back end is configured, so every video ends up with a
    # lyrics track without a manual run.
    try:
        if (
            video.has_audio
            and subtitles_configured()
            and not video.subtitle_tracks.exists()
        ):
            schedule_subtitle_generation(video.id)
    except Exception:  # noqa: BLE001
        pass


def _attach_card_orators(videos, orator=None):
    """Attach the orator (speaker) each video card should name.

    An administrator may assign an orator to a video by hand (the edit page
    and the Django admin); that assignment always wins. Otherwise the speaker
    is the orator whose category (or a sub-category of it) holds the video, or
    whose search terms appear in its title/description — the same rule
    ``Orator.related_videos`` uses, so a card names exactly the orator whose
    page lists the recording. The first orator in display order wins when
    several match; videos nobody claims get ``card_orator = None`` and their
    cards fall back to the uploader's name.
    Returns the videos as a list (materialising a queryset exactly once).
    """
    videos = list(videos)
    if orator is not None:
        for video in videos:
            video.card_orator = orator
        return videos

    orators = list(Orator.objects.select_related("category").order_by("order", "name"))
    if not orators:
        for video in videos:
            video.card_orator = None
        return videos

    # Each orator's category subtree, fetched in a single query. Subcategories
    # are followed to any depth, matching Orator.related_videos().
    subtrees = {o.category_id: {o.category_id} for o in orators if o.category_id}
    if subtrees:
        children = {}
        for category_id, parent_id in Category.objects.values_list(
            "id", "parent_id"
        ):
            children.setdefault(parent_id, []).append(category_id)
        for root_id, ids in subtrees.items():
            stack = list(children.get(root_id, []))
            while stack:
                child_id = stack.pop()
                if child_id not in ids:
                    ids.add(child_id)
                    stack.extend(children.get(child_id, []))

    # The categories each video sits in, also in a single query.
    video_categories = {}
    if videos:
        for video_id, category_id in Category.videos.through.objects.filter(
            video_id__in=[video.id for video in videos]
        ).values_list("video_id", "category_id"):
            video_categories.setdefault(video_id, set()).add(category_id)

    # Hand-assigned orators, fetched in one query for the videos that have one.
    assigned = {}
    assigned_ids = {
        video.orator_id for video in videos if getattr(video, "orator_id", None)
    }
    if assigned_ids:
        assigned = {
            orator.id: orator
            for orator in Orator.objects.filter(id__in=assigned_ids)
        }

    for video in videos:
        assigned_orator = assigned.get(getattr(video, "orator_id", None))
        if assigned_orator is not None:
            video.card_orator = assigned_orator
            continue
        haystack = "%s\n%s" % (video.title or "", video.description or "")
        haystack = haystack.lower()
        categories = video_categories.get(video.id, set())
        match = None
        for candidate in orators:
            if candidate.category_id and categories & subtrees.get(
                candidate.category_id, set()
            ):
                match = candidate
                break
            terms = [
                term.strip().lower()
                for term in (candidate.search_terms or [])
                if term and term.strip()
            ]
            if any(term in haystack for term in terms):
                match = candidate
                break
        video.card_orator = match
    return videos


def _playback_payload(video):
    """Everything the shared player needs to play ``video``.

    The watch page embeds this as JSON, and the playback endpoint returns it to
    the queue, so the two always describe a video the same way.
    """
    has_audio = video.has_audio
    orator = getattr(video, "card_orator", None)
    return {
        "id": video.id,
        "title": video.title,
        # The mini player names the speaker, not the account that uploaded it.
        "channel": orator.name if orator else video.user.username,
        "url": reverse("videos:detail", args=[video.id]),
        "playback_url": reverse("videos:playback", args=[video.id]),
        "thumbnail_url": video.display_thumbnail_url,
        "is_audio_only": video.is_audio_only,
        "video_url": "" if video.is_audio_only else video.playback_url,
        # The MP3 goes through our own route (see audio_stream), never the raw
        # presigned link, which would expire.
        "audio_url": reverse("videos:audio_stream", args=[video.id]) if has_audio else "",
        "subtitles": [
            {
                "lang": track.language_code,
                "label": track.display_label,
                "url": reverse("videos:subtitle_file", args=[video.id, track.language_code]),
                "is_lyrics": track.is_lyrics,
            }
            for track in video.subtitle_tracks.all()
        ],
    }


def _translate_description(text, target_language):
    text = (text or "").strip()
    if not text:
        return text
    target_language = (target_language or "").strip()
    if not target_language:
        return text

    from django.core.cache import cache

    cache_key = "video_desc_tr:" + hashlib.sha256(
        (text + "\x00" + target_language).encode("utf-8")
    ).hexdigest()
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    result = text
    try:
        from .transcription import (
            Segment,
            get_provider,
            get_translation_provider,
        )

        provider = get_provider()
        translator = get_translation_provider(provider)
        if translator is not None and getattr(translator, "supports_translation", True):
            translated = translator.translate(
                [Segment(0.0, 0.0, text)], target_language
            )
            if translated:
                candidate = (translated[0].text or "").strip()
                if candidate:
                    result = candidate
    except Exception:  # noqa: BLE001
        result = text

    cache.set(cache_key, result, 60 * 60 * 24)
    return result


def parse_chapters(description):
    """Parse 'M:SS Title' or 'H:MM:SS Title' lines from a description."""
    import re

    chapters = []
    if not description:
        return chapters
    pattern = re.compile(r"^\s*(\d{1,2}:\d{2}(?::\d{2})?)\s+(.+?)\s*$")
    for line in (description or "").splitlines():
        match = pattern.match(line)
        if not match:
            continue
        stamp, title = match.group(1), match.group(2).strip()
        parts = stamp.split(":")
        if len(parts) == 3:
            seconds = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        else:
            seconds = int(parts[0]) * 60 + int(parts[1])
        chapters.append({"time": seconds, "label": stamp, "title": title})
    return chapters


def video_detail(request, video_id):
    video = get_object_or_404(
        Video.objects.select_related("user", "orator"), id=video_id
    )

    # Show the description in the visitor's chosen language when a translation
    # back end is available, falling back to the original text otherwise.
    try:
        from django.utils.translation import get_language

        video.description = _translate_description(video.description, get_language())
    except Exception:  # noqa: BLE001
        pass

    if not video.duration_seconds:
        if video.is_youtube:
            try:
                from .audio import get_youtube_duration

                duration = get_youtube_duration(video.youtube_url)
                if duration > 0:
                    Video.objects.filter(id=video.id, duration_seconds=0).update(
                        duration_seconds=duration
                    )
                    video.duration_seconds = duration
            except Exception:  # noqa: BLE001
                schedule_missing_durations(Video.objects.filter(id=video.id))
        else:
            schedule_missing_durations(Video.objects.filter(id=video.id))

    # Schedule audio extraction in the background for YouTube videos that
    # still need an MP3 (non-blocking).
    if video.is_youtube and not video.has_audio and video.audio_status not in (
        "processing",
        "none",
    ):
        try:
            from .audio_tasks import schedule_youtube_audio

            schedule_youtube_audio(video.id, retry=True)
        except Exception:  # noqa: BLE001
            pass

    # When a video is opened from a playlist, remember which playlist it came
    # from so the player can queue the rest of that playlist and play them in
    # order when each video ends.
    playlist = None
    playlist_videos = []
    raw_playlist = request.GET.get("playlist")
    if raw_playlist:
        try:
            playlist = Playlist.objects.filter(id=int(raw_playlist)).first()
        except (TypeError, ValueError):
            playlist = None
        if playlist is not None:
            can_view = (
                playlist.is_public
                or (request.user.is_authenticated and playlist.user_id == request.user.id)
                or _can_moderate(request.user)
            )
            if can_view:
                playlist_videos = list(playlist.items.select_related("video__user").all())
            else:
                playlist = None
                playlist_videos = []

    _register_play(request, video)
    log_activity(request.user, Activity.VERB_WATCHED, video=video, title=video.title)

    audio_pending = not video.has_audio and video.audio_status in ("", "processing")
    audio_failed = not video.has_audio and video.audio_status == "failed"
    audio_none = not video.has_audio and video.audio_status == "none"

    user_vote = None
    if request.user.is_authenticated:
        like = VideoLike.objects.filter(user=request.user, video=video).first()
        if like:
            user_vote = like.value

    comments = video.comments.select_related("user").all()

    # "Up next": the most watched other recordings, which is what YouTube shows
    # down the right-hand side. Excluded from the query rather than filtered in
    # the template so the current video cannot appear in its own sidebar.
    related_videos = list(
        Video.objects.exclude(id=video.id)
        .select_related("user", "orator")
        .order_by("-views", "-created_at")[:24]
    )

    user_playlists = []
    playlist_ids_with_video = set()
    in_watch_later = False
    if request.user.is_authenticated:
        user_playlists = list(
            request.user.playlists.annotate(item_count=Count("items"))
        )
        playlist_ids_with_video = set(
            PlaylistItem.objects.filter(
                playlist__user=request.user, video=video
            ).values_list("playlist_id", flat=True)
        )
        wl = Playlist.objects.filter(user=request.user, title="Watch Later").first()
        if wl is not None:
            in_watch_later = PlaylistItem.objects.filter(playlist=wl, video=video).exists()

    # Absolute links a visitor can send to a friend. The MP3 is shared through
    # our own audio-stream route rather than the presigned download URL, because
    # a presigned link expires after 12 hours and would be dead on arrival.
    share_video_url = request.build_absolute_uri(
        reverse("videos:detail", args=[video.id])
    )
    share_audio_url = ""
    if video.has_audio:
        share_audio_url = request.build_absolute_uri(
            reverse("videos:audio_stream", args=[video.id])
        )

    # Name the speaker on this video, on every "Up next" card, and in the
    # playlist items handed to the shared player.
    _attach_card_orators(
        [video, *related_videos, *(item.video for item in playlist_videos)]
    )

    return render(
        request,
        "videos/detail.html",
        {
            "video": video,
            "playback": _playback_payload(video),
            "user_vote": user_vote,
            "comments": comments,
            "related_videos": related_videos,
            "comment_count": comments.count(),
            "user_playlists": user_playlists,
            "playlist_ids_with_video": playlist_ids_with_video,
            "in_watch_later": in_watch_later,
            "audio_pending": audio_pending,
            "audio_failed": audio_failed,
            "audio_none": audio_none,
            "share_video_url": share_video_url,
            "share_audio_url": share_audio_url,
            "is_audio_only": video.is_audio_only,
            "playlist": playlist,
            "playlist_videos": playlist_videos,
            "subtitles_configured": subtitles_configured(),
            "subtitles_pending": video.auto_subtitle_status
            in ("", "processing"),
            "subtitles_failed": video.auto_subtitle_status == "failed",
            "subtitle_tracks": video.subtitle_tracks.all(),
            "subtitle_choices": [(code, _(name)) for code, name in language_choices()],
            "chapters": parse_chapters(video.description),
            "video_notes": (
                VideoNote.objects.filter(user=request.user, video=video).order_by("-created_at")
                if request.user.is_authenticated
                else []
            ),
        },
    )


@require_GET
def video_meta(request, video_id):
    """Title and speaker (orator) for one video, without counting a view.

    The offline library refreshes its saved cards from this when online, so
    an orator reassigned by an administrator is reflected there too. The
    playback endpoint would do, but it registers a play on every fetch.
    """
    video = get_object_or_404(
        Video.objects.select_related("user", "orator"), id=video_id
    )
    _attach_card_orators([video])
    return JsonResponse(
        {
            "id": video.id,
            "title": video.title,
            "channel": video.card_orator.name
            if video.card_orator
            else video.user.username,
        }
    )


@require_GET
def video_playback(request, video_id):
    """What the player needs to start a video that is not open on a page.

    Used when a queued video plays in the mini player. Starting it counts as a
    view, just as opening its page does.
    """
    video = get_object_or_404(
        Video.objects.select_related("user", "orator"), id=video_id
    )
    _register_play(request, video)
    _attach_card_orators([video])
    return JsonResponse(_playback_payload(video))


def video_list(request):
    # Categories are shown in tree order, with subcategories nested inside
    # their parent category so visitors can see the hierarchy at a glance.
    categories = []
    category_tree = []
    stack = []
    for category, depth in Category.tree():
        category.depth = depth
        categories.append(category)
        row = {"category": category, "depth": depth, "children": []}
        if depth > 0 and len(stack) >= depth:
            del stack[depth:]
            stack[-1]["children"].append(row)
            stack.append(row)
        else:
            category_tree.append(row)
            stack = [row]
    by_slug = {category.slug: category for category in categories}
    selected = (request.GET.get("category") or "").strip()
    selected_category = by_slug.get(selected)
    if selected and selected_category is None:
        selected = ""

    videos = Video.objects.select_related("user", "orator").prefetch_related("categories")
    if selected_category is not None:
        # Choosing a parent category includes the videos filed under any of
        # its subcategories, at any depth.
        videos = videos.filter(
            categories__id__in=selected_category.subtree_ids()
        )

    # Old uploads have no length yet; measure the ones on this page in the
    # background so the badge fills in without the administrator doing anything.
    # YouTube link videos are measured through yt-dlp, which does not need
    # object storage, so include every one still missing a length.
    schedule_missing_durations(
        videos | Video.objects.filter(youtube_url__gt="").filter(duration_seconds=0)
    )

    if selected_category is not None:
        videos = list(videos.distinct())
        # Direct videos follow this category's arranged order. Videos filed
        # under a subcategory follow their own subcategory's arrangement
        # after them, so rearranging a subcategory card moves its videos
        # here too; anything unlisted keeps the default order beneath.
        order = selected_category.video_order or []
        rank = {int(v): i for i, v in enumerate(order)}
        subtree_ids = selected_category.subtree_ids()
        own_ranks = {
            category.id: {
                int(v): i for i, v in enumerate(category.video_order or [])
            }
            for category in categories
            if category.id in subtree_ids
        }

        def arranged_key(video):
            own = [
                own_ranks[category_id][video.id]
                for category_id in (c.id for c in video.categories.all())
                if category_id in own_ranks and video.id in own_ranks[category_id]
            ]
            return (
                rank.get(video.id, len(rank)),
                min(own) if own else float("inf"),
            )

        videos.sort(key=arranged_key)

    videos = _attach_card_orators(videos)

    return render(
        request,
        "videos/list.html",
        {
            "videos": videos,
            "categories": categories,
            "category_tree": category_tree,
            "selected_category": selected,
        },
    )


def video_search(request):
    """Search videos by any word in the title or description, the uploader's
    name, or the year they were uploaded.

    Typing a bare year such as "2000" finds everything uploaded that year even
    though no field stores the year as text. Each word is matched separately so
    "mame 2000" narrows to the 2000 recordings by that uploader rather than
    looking for the literal phrase.
    """
    query = (request.GET.get("q") or "").strip()
    words = [w for w in re.split(r"\s+", query) if w]

    # With nothing typed there is no search to run, so show no results rather
    # than quietly dumping the whole library under an empty search box.
    videos = Video.objects.none() if not words else Video.objects.select_related("user", "orator")

    for word in words:
        clause = (
            Q(title__icontains=word)
            | Q(description__icontains=word)
            | Q(user__username__icontains=word)
        )
        # A four-digit run inside a plausible range is treated as an upload
        # year; anything else (a title that happens to contain digits) is left
        # to the text search above.
        if word.isdigit() and len(word) == 4:
            year = int(word)
            if 1900 <= year <= 2200:
                clause = clause | Q(created_at__year=year)
        videos = videos.filter(clause)

    videos = videos.distinct()
    schedule_missing_durations(videos)
    videos = _attach_card_orators(videos.prefetch_related("categories"))

    # When the library has nothing to offer, hand the visitor off to YouTube
    # rather than leaving them at a dead end. The query is passed through
    # verbatim so the search they already typed is the search that runs there.
    youtube_url = ""
    if query:
        youtube_url = YOUTUBE_SEARCH_URL + urlencode({"search_query": query})

    return render(
        request,
        "videos/search.html",
        {
            "videos": videos,
            "query": query,
            "words": words,
            "youtube_url": youtube_url,
        },
    )


def channel_videos(request, username):
    videos = Video.objects.filter(user__username=username).select_related(
        "user", "orator"
    ).prefetch_related("categories")
    schedule_missing_durations(videos)
    videos = _attach_card_orators(videos)
    return render(request, "videos/channel.html", {"videos": videos, "channel_name": username})


def orator_list(request):
    """The three featured orators, for visitors arriving from their portraits."""
    orators = list(
        Orator.objects.select_related("category")
        .annotate(
            album_count=Count("albums", distinct=True),
            photo_count=Count("albums__photos", distinct=True),
        )
        .order_by("order", "name")
    )
    for orator in orators:
        videos = orator.related_videos()
        orator.video_count = videos.count()
        orator.total_views = videos.aggregate(total=Sum("views"))["total"] or 0
    return render(request, "videos/orators.html", {"orators": orators})


def _annotated_albums(orator):
    """An orator's albums with their photo counts, newest covers ready to use."""
    return (
        orator.albums.select_related("cover_photo")
        .prefetch_related("photos")
        .annotate(photo_count=Count("photos", distinct=True))
        .order_by("order", "-created_at")
    )


def orator_detail(request, slug):
    """One orator's page: portrait, biography, achievements, albums, recordings."""
    orator = get_object_or_404(
        Orator.objects.select_related("category"), slug=slug
    )
    videos_qs = orator.related_videos()
    schedule_missing_durations(videos_qs)
    videos = _attach_card_orators(
        videos_qs.prefetch_related("categories"), orator=orator
    )
    albums = list(_annotated_albums(orator))
    return render(
        request,
        "videos/orator_detail.html",
        {
            "orator": orator,
            "videos": videos,
            "albums": albums,
            "album_count": len(albums),
            "photo_count": sum(album.photo_count for album in albums),
            "video_count": len(videos),
            "total_views": sum(v.views for v in videos),
            "ask_question": f"Who is {orator.name}? Tell me about his life, his teachings and his main achievements.",
        },
    )


# --- Orator photo albums ----------------------------------------------------
#
# Visitors browse an orator's albums from the profile page and open each
# picture in a lightbox. Only administrators (read & write staff) may create
# albums or upload, caption, cover or delete pictures.

MAX_PHOTO_BYTES = 12 * 1024 * 1024  # 12 MB per picture, like video thumbnails


def _get_album_or_404(orator, album_slug):
    return get_object_or_404(
        OratorAlbum.objects.select_related("orator", "cover_photo"),
        orator=orator,
        slug=album_slug,
    )


def _store_orator_photos(request, album):
    """Upload every picture in the ``photos`` file field into ``album``.

    Returns ``(added_count, error_messages)``. A picture that is too large,
    is not really a picture, or cannot be stored is skipped and reported, so
    one bad file never blocks the rest of the batch. The optional ``caption``
    field captions the whole batch; without one, each picture is captioned
    from its file name.
    """
    uploads = [upload for upload in request.FILES.getlist("photos") if upload]
    if not uploads:
        return 0, [_("Choose at least one picture to upload.")]

    caption = (request.POST.get("caption") or "").strip()[:200]
    next_order = album.photos.aggregate(value=Max("order"))["value"] or 0
    added = 0
    first_added = None
    errors = []

    for upload in uploads:
        name = upload.name or "photo.jpg"
        if upload.size and upload.size > MAX_PHOTO_BYTES:
            errors.append(
                _("%(name)s is too large. Please choose pictures under 12 MB.")
                % {"name": name}
            )
            continue
        raw = upload.read()
        if not raw or not is_image(raw):
            errors.append(
                _("%(name)s is not a picture the site can show. Please choose a JPEG, PNG, WebP or GIF image.")
                % {"name": name}
            )
            continue
        try:
            result = upload_thumbnail(
                file_data=raw, file_name=name, folder="orator-photos"
            )
        except StorageError as exc:
            errors.append(str(exc))
            continue

        next_order += 1
        photo_caption = caption or re.sub(
            r"[-_]+", " ", Path(name).stem
        ).strip()
        photo = OratorPhoto.objects.create(
            album=album,
            file_id=result["path"],
            url=result["url"],
            caption=photo_caption[:200],
            order=next_order,
            uploaded_by=request.user if request.user.is_authenticated else None,
        )
        if first_added is None:
            first_added = photo
        added += 1

    # The first picture of a fresh album becomes its cover straight away.
    if added and first_added is not None and not album.cover_photo_id:
        album.cover_photo = first_added
        album.save(update_fields=["cover_photo", "updated_at"])
    return added, errors


def _report_photo_upload(request, added, errors):
    if added:
        messages.success(
            request,
            ngettext(
                "%(count)d photo added.",
                "%(count)d photos added.",
                added,
            )
            % {"count": added},
        )
    for error in errors:
        messages.error(request, error)


def orator_albums(request, slug):
    """All photo albums of one orator, as cover cards."""
    orator = get_object_or_404(Orator, slug=slug)
    albums = list(_annotated_albums(orator))
    return render(
        request,
        "videos/orator_albums.html",
        {
            "orator": orator,
            "albums": albums,
            "album_count": len(albums),
            "photo_count": sum(album.photo_count for album in albums),
        },
    )


def orator_album_detail(request, slug, album_slug):
    """One album: a responsive gallery with a lightbox for every picture."""
    orator = get_object_or_404(Orator, slug=slug)
    album = _get_album_or_404(orator, album_slug)
    photos = list(album.photos.all())
    return render(
        request,
        "videos/orator_album_detail.html",
        {
            "orator": orator,
            "album": album,
            "photos": photos,
        },
    )


@write_required
def orator_album_create(request, slug):
    """Create an album for an orator, optionally with its first pictures."""
    orator = get_object_or_404(Orator, slug=slug)
    if request.method == "POST":
        form = OratorAlbumForm(request.POST)
        if form.is_valid():
            album = form.save(commit=False)
            album.orator = orator
            album.created_by = request.user
            album.save()
            if request.FILES.getlist("photos"):
                added, errors = _store_orator_photos(request, album)
                _report_photo_upload(request, added, errors)
            messages.success(request, _("Album created."))
            return redirect(
                "videos:orator_album_detail", slug=orator.slug, album_slug=album.slug
            )
    else:
        form = OratorAlbumForm()
    return render(
        request,
        "videos/orator_album_form.html",
        {"orator": orator, "form": form, "editing": False},
    )


@write_required
def orator_album_edit(request, slug, album_slug):
    """Rename an album or change its description."""
    orator = get_object_or_404(Orator, slug=slug)
    album = _get_album_or_404(orator, album_slug)
    if request.method == "POST":
        form = OratorAlbumForm(request.POST, instance=album)
        if form.is_valid():
            form.save()
            messages.success(request, _("Album updated."))
            return redirect(
                "videos:orator_album_detail", slug=orator.slug, album_slug=album.slug
            )
    else:
        form = OratorAlbumForm(instance=album)
    return render(
        request,
        "videos/orator_album_form.html",
        {"orator": orator, "album": album, "form": form, "editing": True},
    )


@write_required
@require_POST
def orator_album_delete(request, slug, album_slug):
    """Delete an album and every picture stored for it."""
    orator = get_object_or_404(Orator, slug=slug)
    album = _get_album_or_404(orator, album_slug)
    album.delete_stored_files()
    album.delete()
    messages.success(request, _("Album deleted."))
    return redirect("videos:orator_albums", slug=orator.slug)


@write_required
@require_POST
def orator_album_photo_upload(request, slug, album_slug):
    """Add pictures to an album from its upload panel."""
    orator = get_object_or_404(Orator, slug=slug)
    album = _get_album_or_404(orator, album_slug)
    added, errors = _store_orator_photos(request, album)
    _report_photo_upload(request, added, errors)
    return redirect(
        "videos:orator_album_detail", slug=orator.slug, album_slug=album.slug
    )


def _get_album_photo_or_404(album, photo_id):
    return get_object_or_404(OratorPhoto, album=album, id=photo_id)


@write_required
@require_POST
def orator_photo_delete(request, slug, album_slug, photo_id):
    """Remove one picture from an album (and from R2)."""
    orator = get_object_or_404(Orator, slug=slug)
    album = _get_album_or_404(orator, album_slug)
    photo = _get_album_photo_or_404(album, photo_id)
    photo.delete_stored_file()
    photo.delete()
    messages.success(request, _("Photo deleted."))
    return redirect(
        "videos:orator_album_detail", slug=orator.slug, album_slug=album.slug
    )


@write_required
@require_POST
def orator_photo_cover(request, slug, album_slug, photo_id):
    """Make one picture the album's cover."""
    orator = get_object_or_404(Orator, slug=slug)
    album = _get_album_or_404(orator, album_slug)
    album.cover_photo = _get_album_photo_or_404(album, photo_id)
    album.save(update_fields=["cover_photo", "updated_at"])
    messages.success(request, _("Cover updated."))
    return redirect(
        "videos:orator_album_detail", slug=orator.slug, album_slug=album.slug
    )


@write_required
@require_POST
def orator_photo_caption(request, slug, album_slug, photo_id):
    """Change one picture's caption."""
    orator = get_object_or_404(Orator, slug=slug)
    album = _get_album_or_404(orator, album_slug)
    photo = _get_album_photo_or_404(album, photo_id)
    photo.caption = (request.POST.get("caption") or "").strip()[:200]
    photo.save(update_fields=["caption"])
    messages.success(request, _("Caption updated."))
    return redirect(
        "videos:orator_album_detail", slug=orator.slug, album_slug=album.slug
    )


def offline_library(request):
    """A client-rendered list of the MP3s this device saved for offline use."""
    return render(request, "videos/offline.html")


# Chunk size used while streaming media back from R2.
AUDIO_CHUNK_SIZE = 64 * 1024


def _stream_r2_object(obj, fallback_content_type):
    """Wrap an R2 ``get_object`` result in a streaming HTTP response.

    A request without a Range header gets the whole object with status 200;
    a Range request gets exactly that slice with status 206. Keeping the
    full-object response clearly distinguishable matters for offline saves:
    the browser only caches a download as a complete offline copy when it
    received status 200 and every byte the server announced.
    """
    body = obj.get("Body")
    content_range = obj.get("ContentRange")
    length = obj.get("ContentLength")

    def chunks():
        try:
            for chunk in body.iter_chunks(chunk_size=AUDIO_CHUNK_SIZE):
                yield chunk
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()

    response = StreamingHttpResponse(
        chunks(),
        status=206 if content_range else 200,
        content_type=obj.get("ContentType") or fallback_content_type,
    )
    response["Accept-Ranges"] = "bytes"
    if length is not None:
        response["Content-Length"] = str(length)
    if content_range:
        response["Content-Range"] = content_range
    response["Cache-Control"] = "public, max-age=3600"
    return response


@require_GET
def audio_stream(request, video_id):
    """Stream a video's MP3 from R2 through this same origin.

    Serving the audio from our own domain (instead of the expiring, cross-origin
    R2 URL) lets the browser seek normally and lets the offline service worker
    cache the file, so it can be replayed without a connection.
    """
    video = get_object_or_404(Video.objects, id=video_id)
    if not video.audio_file_id:
        raise Http404("This video has no audio track.")

    # Legacy records keep their previously stored (external) URL.
    if not is_object_path(video.audio_file_id):
        if video.audio_url:
            return redirect(video.audio_url)
        raise Http404("This video has no audio track.")

    range_header = request.headers.get("Range")
    # Record one audio play per initial request (skip range/seek follow-ups).
    if not range_header or range_header.strip().lower() in ("bytes=0-", "bytes=0-0"):
        try:
            from dashboard.models import ActivityLog

            from dashboard.geo import get_client_ip, resolve_continent, resolve_country

            ip = get_client_ip(request)
            ActivityLog.objects.create(
                user=request.user if request.user.is_authenticated else None,
                video=video,
                kind=ActivityLog.KIND_AUDIO,
                ip_address=ip,
                country=resolve_country(ip),
                continent=resolve_continent(ip),
            )
        except Exception:
            logger.debug("Could not record audio activity", exc_info=True)
    try:
        obj = get_object(range_header=range_header, path=video.audio_file_id)
    except StorageError:
        # Fall back to a presigned URL so playback still works if the direct
        # stream fails (for example when the R2 credentials are wrong).
        fallback = video.audio_playback_url
        if fallback:
            return redirect(fallback)
        raise Http404("Audio is not available right now.")

    return _stream_r2_object(obj, "audio/mpeg")


@require_GET
def video_stream(request, video_id):
    """Stream a video's entire file from R2 through this same origin.

    Mirrors ``audio_stream`` for the picture file: serving it from our own
    domain lets the offline service worker cache the complete video (not
    just its extracted MP3), so a saved video can be watched offline with
    sound and picture. A request without a Range header receives the whole
    file; the player's Range requests receive exactly the slice they asked
    for.
    """
    video = get_object_or_404(Video.objects, id=video_id)
    if not video.file_id:
        raise Http404("This recording has no video file.")

    # Legacy records keep their previously stored (external) URL.
    if not is_object_path(video.file_id):
        if video.video_url:
            return redirect(video.video_url)
        raise Http404("This recording has no video file.")

    range_header = request.headers.get("Range")
    try:
        obj = get_object(range_header=range_header, path=video.file_id)
    except StorageError:
        # Fall back to a presigned URL so playback still works if the direct
        # stream fails (for example when the R2 credentials are wrong).
        fallback = video.playback_url
        if fallback:
            return redirect(fallback)
        raise Http404("Video is not available right now.")

    return _stream_r2_object(obj, "video/mp4")


@require_GET
def video_thumbnail(request, video_id):
    """Redirect to the recording's current thumbnail URL.

    A stable same-origin address for the picture: offline saves store this
    URL, so the thumbnail keeps working long after any presigned R2 link
    used to fetch it has expired. The service worker caches the image
    served here next to the saved recording.
    """
    video = get_object_or_404(Video.objects, id=video_id)
    url = video.display_thumbnail_url
    if not url:
        raise Http404("This recording has no thumbnail.")
    response = redirect(url)
    response["Cache-Control"] = "private, max-age=300"
    return response


@require_GET
def audio_status(request, video_id):
    """JSON endpoint the video page polls while an MP3 is being generated."""
    # A sleeping host can kill the worker; release any job it abandoned.
    clear_stale_jobs()
    video = get_object_or_404(Video.objects, id=video_id)
    return JsonResponse(
        {
            "has_audio": video.has_audio,
            "status": video.audio_status,
            "pending": not video.has_audio
            and video.audio_status in ("", "processing"),
            "audio_url": reverse("videos:audio_stream", args=[video.id])
            if video.has_audio
            else "",
            "download_url": video.audio_download_url if video.has_audio else "",
        }
    )


@require_POST
def audio_generate(request, video_id):
    """Retry MP3 generation for a video whose first attempt failed."""
    video = get_object_or_404(Video.objects, id=video_id)
    if video.has_audio:
        return JsonResponse({"success": True, "started": False, "status": "ready"})
    started = schedule_audio_generation(video.id, retry=True)
    return JsonResponse(
        {"success": True, "started": started, "status": "processing"}
    )


@write_required
def video_upload_page(request):
    from .models import Category

    return render(
        request,
        "videos/upload.html",
        {
            "form": VideoUploadForm(),
            "storage_ready": is_configured(),
            "categories": Category.objects.all(),
            "orators": Orator.objects.order_by("order", "name"),
        },
    )


@write_required
@require_POST
def youtube_import(request):
    """Import a video from a YouTube link.

    With ``mode=import`` (the default) the footage is downloaded with yt-dlp and
    stored in R2, so it gets every feature the site offers (MP3, subtitles,
    offline, downloads). With ``mode=link`` only the URL is saved and the video
    is played through YouTube's embedded player, with no download.
    """
    youtube_url = (request.POST.get("youtube_url") or "").strip()
    title = (request.POST.get("title") or "").strip()
    description = (request.POST.get("description") or "").strip()
    mode = (request.POST.get("mode") or "import").strip().lower()
    category_id = (request.POST.get("category") or "").strip()
    category = None
    if category_id:
        try:
            from .models import Category

            category = Category.objects.get(pk=category_id)
        except (Category.DoesNotExist, ValueError):
            category = None

    # The orator the administrator picked (blank = detect automatically).
    # An unknown id is ignored, like an unknown category, rather than
    # rejecting an import that may have taken minutes to download.
    orator = None
    orator_id = (request.POST.get("orator") or "").strip()
    if orator_id:
        try:
            orator = Orator.objects.get(pk=orator_id)
        except (Orator.DoesNotExist, ValueError):
            orator = None

    if not youtube_url:
        return JsonResponse(
            {"success": False, "error": _("Paste a YouTube link first.")}, status=400
        )

    # Minimal validation that this looks like a YouTube URL.
    if "youtube.com" not in youtube_url and "youtu.be" not in youtube_url:
        return JsonResponse(
            {"success": False, "error": _("That does not look like a YouTube link.")},
            status=400,
        )

    if not title:
        title = "YouTube video"

    # Link-only mode: no download, play through YouTube's embed.
    if mode == "link":
        # The length comes from YouTube's own details, so the badge can show from
        # the start. A blank description is filled in from the same details.
        info = youtube_info(youtube_url)
        if not description:
            description = (info.get("description") or "").strip()
        duration = as_seconds(info.get("duration"))
        video = Video.objects.create(
            user=request.user,
            title=title[:120],
            description=description,
            media_type="video",
            youtube_url=youtube_url,
            duration_seconds=duration,
            orator=orator,
        )
        if category is not None:
            category.videos.add(video)
            order = list(category.video_order or [])
            if video.id not in order:
                order.append(video.id)
            category.video_order = order
            category.save(update_fields=["video_order"])
        # Start extracting the MP3 in the background so link-only YouTube
        # recordings get audio without a manual click.
        try:
            from .audio_tasks import schedule_youtube_audio

            schedule_youtube_audio(video.id)
        except Exception:  # noqa: BLE001
            pass
        log_activity(
            request.user, Activity.VERB_UPLOADED, video=video, title=video.title
        )
        return JsonResponse(
            {"success": True, "video_id": video.id, "mode": "link",
             "message": _("YouTube link added.")}
        )

    # Import mode: download the footage and store it in R2.
    try:
        import yt_dlp
    except ImportError:
        return JsonResponse(
            {
                "success": False,
                "error": _(
                    "yt-dlp is not installed on this server, so importing is "
                    "unavailable. Use 'Add as YouTube link' instead, or install "
                    "yt-dlp."
                ),
            },
            status=400,
        )

    if not is_configured():
        return JsonResponse(
            {
                "success": False,
                "error": _("Video storage is not configured yet."),
            },
            status=400,
        )

    import os
    import tempfile

    tmpdir = tempfile.mkdtemp()
    outtmpl = os.path.join(tmpdir, "video.%(ext)s")
    ydl_opts = youtube_ydl_options(
        format="bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        outtmpl=outtmpl,
        merge_output_format="mp4",
    )
    # yt-dlp needs ffmpeg to merge the separate video/audio streams. On the
    # production image it is on PATH; locally (and on minimal hosts) it may only
    # exist through imageio-ffmpeg, whose binary is renamed, so expose a copy
    # named ffmpeg.exe for yt-dlp to find.
    try:
        import shutil

        if not shutil.which("ffmpeg"):
            import imageio_ffmpeg

            ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
            ffmpeg_dir = os.path.join(tmpdir, "ffmpeg-bin")
            os.makedirs(ffmpeg_dir, exist_ok=True)
            target = os.path.join(ffmpeg_dir, "ffmpeg.exe")
            if not os.path.exists(target):
                import shutil as _shutil

                _shutil.copyfile(ffmpeg_exe, target)
            ydl_opts["ffmpeg_location"] = ffmpeg_dir
    except Exception:  # noqa: BLE001
        pass

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(youtube_url, download=True)
            downloaded = ydl.prepare_filename(info)
            # merge_output_format may change the extension.
            if not os.path.exists(downloaded):
                candidates = [
                    os.path.join(tmpdir, f)
                    for f in os.listdir(tmpdir)
                    if f.startswith("video.")
                ]
                if candidates:
                    downloaded = candidates[0]
    except Exception as exc:  # noqa: BLE001
        logger.warning("YouTube download failed", exc_info=True)
        return JsonResponse(
            {"success": False, "error": _("Could not download that video: %(err)s")
             % {"err": str(exc)[:200]}},
            status=400,
        )

    if not os.path.exists(downloaded):
        return JsonResponse(
            {"success": False, "error": _("The download did not produce a file.")},
            status=400,
        )

    # Measure the length and extract the MP3, like a normal upload. When the file
    # does not state its length, YouTube's own figure is used instead.
    duration = get_duration(downloaded) or as_seconds(info.get("duration"))

    # Upload the video to R2.
    try:
        with open(downloaded, "rb") as handle:
            result = upload_video(file_data=handle, file_name=os.path.basename(downloaded))
    except StorageError as exc:
        return JsonResponse({"success": False, "error": str(exc)}, status=400)

    # Extract MP3.
    audio_file_id, audio_url, audio_status = "", "", ""
    try:
        mp3_path = os.path.join(tmpdir, "audio.mp3")
        if extract_mp3(downloaded, mp3_path):
            with open(mp3_path, "rb") as mp3_file:
                audio_result = upload_audio(mp3_file, title + ".mp3")
            audio_file_id = audio_result["path"]
            audio_url = audio_result["url"]
            audio_status = "ready"
        else:
            audio_status = "none"
        _remove_path(mp3_path)
    except Exception:  # noqa: BLE001
        audio_status = ""

    thumbnail_file_id, thumbnail_url, warning = "", "", ""
    # Use YouTube's thumbnail when nothing else is available.
    vid_id = ""
    try:
        import re

        for pattern in (
            r"youtube\.com/watch\?v=([A-Za-z0-9_-]{11})",
            r"youtu\.be/([A-Za-z0-9_-]{11})",
        ):
            m = re.search(pattern, youtube_url)
            if m:
                vid_id = m.group(1)
                break
    except Exception:
        pass
    if vid_id:
        thumbnail_url = f"https://img.youtube.com/vi/{vid_id}/hqdefault.jpg"

    video = Video.objects.create(
        user=request.user,
        title=title[:120],
        description=description or (info.get("description") or "").strip(),
        media_type="video",
        orator=orator,
        file_id=result["path"],
        video_url=result["url"],
        thumbnail_file_id=thumbnail_file_id,
        thumbnail_url=thumbnail_url,
        audio_file_id=audio_file_id,
        audio_url=audio_url,
        audio_status=audio_status,
        duration_seconds=duration,
        youtube_url=youtube_url,
    )
    if category is not None:
        category.videos.add(video)
        order = list(category.video_order or [])
        if video.id not in order:
            order.append(video.id)
        category.video_order = order
        category.save(update_fields=["video_order"])
    _notify_storage_after_upload()
    log_activity(request.user, Activity.VERB_UPLOADED, video=video, title=video.title)

    # Clean up temp files.
    try:
        for f in os.listdir(tmpdir):
            _remove_path(os.path.join(tmpdir, f))
        os.rmdir(tmpdir)
    except OSError:
        pass

    payload = {"success": True, "video_id": video.id, "mode": "import",
               "message": _("YouTube video imported.")}
    if warning:
        payload["warning"] = warning
    if audio_status == "":
        schedule_audio_generation(video.id)
    return JsonResponse(payload)


# The cover travels either as a streamed file part (preferred) or, from an older
# page, as a base64 data URL inside a normal form field. A phone photo is many
# megabytes, and Django refuses a request whose fields are too large before any
# view runs, which used to look like an unexplained failure.
MAX_THUMBNAIL_CHARS = 4 * 1024 * 1024
MAX_THUMBNAIL_BYTES = 8 * 1024 * 1024  # the same limit the image form allows


def _thumbnail_payload(request) -> bytes | str:
    """Return the chosen cover, or "" when none was chosen.

    Raises ``ValueError`` with a message the uploader can act on. A file part is
    preferred; the base64 field is still read so an older page keeps working.
    """
    upload = request.FILES.get("thumbnail_file")
    if upload is not None:
        if upload.size > MAX_THUMBNAIL_BYTES:
            raise ValueError(_("That picture is too large. Please choose a smaller one."))
        raw = upload.read()
        if not raw or not is_image(raw):
            raise ValueError(
                _("That file is not a picture the site can show. Please choose a JPEG or PNG image.")
            )
        return raw

    data = (request.POST.get("thumbnail_data") or "").strip()
    if not data:
        return ""
    if not data.startswith("data:image"):
        raise ValueError(_("That thumbnail is not a picture. Please choose an image."))
    if len(data) > MAX_THUMBNAIL_CHARS:
        raise ValueError(_("That picture is too large. Please choose a smaller one."))

    encoded = data.split(",", 1)[1] if "," in data else ""
    try:
        raw = base64.b64decode(encoded)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(
            _("That picture could not be read. Please choose another one.")
        ) from exc

    if not raw or not is_image(raw):
        raise ValueError(
            _("That file is not a picture the site can show. Please choose a JPEG or PNG image.")
        )
    return raw


def _store_thumbnail(thumbnail: bytes | str, base_name: str) -> tuple[str, str, str]:
    """Store an already validated cover.

    Returns ``(file_id, url, warning)``. A cover that cannot be stored must not
    throw away the media that was just uploaded, so the failure comes back as a
    warning the page can show instead of an error.
    """
    if not thumbnail:
        return "", "", ""
    try:
        thumb = upload_thumbnail(
            file_data=thumbnail, file_name=base_name + "_thumb.jpg"
        )
    except StorageError:
        logger.warning(
            "Storing the chosen thumbnail failed for %r", base_name, exc_info=True
        )
        return "", "", _("The file was saved, but its picture could not be stored.")
    return thumb["path"], thumb["url"], ""


@write_required
@require_POST
def video_upload(request):
    form = VideoUploadForm(request.POST, request.FILES)
    if not form.is_valid():
        errors = []
        for field, field_errors in form.errors.items():
            for error in field_errors:
                errors.append(error if field == "__all__" else f"{field}: {error}")
        return JsonResponse({"success": False, "errors": "; ".join(errors)})

    video_file = form.cleaned_data.get("video_file")
    audio_file = form.cleaned_data.get("audio_file")
    media_type = form.cleaned_data["media_type"]

    # Checked first, so a bad cover cannot reject an upload that already spent
    # minutes on the wire.
    try:
        thumbnail = _thumbnail_payload(request)
    except ValueError as exc:
        return JsonResponse({"success": False, "error": str(exc)})

    # Audio-only upload: store the MP3 itself, with no picture behind it.
    if media_type == "audio":
        base_name = Path(audio_file.name or "").stem or "audio"
        try:
            # An MP3 is kept as it is; anything else is converted, because the
            # site only ever streams and offers MP3.
            mp3_path, removals = prepare_mp3(audio_file, base_name)
        except AudioExtractionError as exc:
            return JsonResponse({"success": False, "error": str(exc)})

        try:
            duration = get_duration(mp3_path)
            with open(mp3_path, "rb") as handle:
                result = upload_audio(handle, base_name + ".mp3")
        except (StorageError, OSError) as exc:
            return JsonResponse({"success": False, "error": str(exc)})
        finally:
            for path in removals:
                _remove_path(path)

        # An audio upload has no frame to sample, so the picture is the one
        # the owner chose on the upload page (if any).
        thumbnail_file_id, thumbnail_url, warning = _store_thumbnail(
            thumbnail, base_name
        )

        video = Video.objects.create(
            user=request.user,
            title=form.cleaned_data["title"],
            description=form.cleaned_data["description"],
            media_type="audio",
            orator=form.cleaned_data.get("orator"),
            file_id="",
            video_url="",
            thumbnail_file_id=thumbnail_file_id,
            thumbnail_url=thumbnail_url,
            audio_file_id=result["path"],
            audio_url=result["url"],
            audio_status="ready",
            duration_seconds=duration,
        )
        if form.cleaned_data.get("category"):
            category = form.cleaned_data["category"]
            category.videos.add(video)
            order = list(category.video_order or [])
            if video.id not in order:
                order.append(video.id)
            category.video_order = order
            category.save(update_fields=["video_order"])
        _notify_storage_after_upload()
        log_activity(request.user, Activity.VERB_UPLOADED, video=video, title=video.title)
        payload = {
            "success": True,
            "video_id": video.id,
            "message": _("Audio uploaded successfully"),
        }
        if warning:
            payload["warning"] = warning
        return JsonResponse(payload)

    # Extract the audio first: uploading the video to R2 closes the temporary
    # file Django saved the upload to, so it is gone afterwards. The duration is
    # read at the same time, for the same reason.
    duration = duration_for_upload(video_file)
    audio_file_id, audio_url, audio_status = _extract_audio_track(
        video_file, video_file.name
    )

    try:
        video_file.seek(0)
        result = upload_video(file_data=video_file, file_name=video_file.name)
    except StorageError as exc:
        # Do not leave the MP3 orphaned if the video itself could not be stored.
        if audio_file_id:
            try:
                delete_file(audio_file_id)
            except StorageError:
                pass
        return JsonResponse({"success": False, "error": str(exc)})

    # Stored after the video, and never fatal: the footage is what matters.
    thumbnail_file_id, thumbnail_url, warning = _store_thumbnail(
        thumbnail, video_file.name.rsplit(".", 1)[0]
    )

    video = Video.objects.create(
        user=request.user,
        title=form.cleaned_data["title"],
        description=form.cleaned_data["description"],
        media_type="video",
        orator=form.cleaned_data.get("orator"),
        file_id=result["path"],
        video_url=result["url"],
        thumbnail_file_id=thumbnail_file_id,
        thumbnail_url=thumbnail_url,
        audio_file_id=audio_file_id,
        audio_url=audio_url,
        audio_status=audio_status,
        duration_seconds=duration,
    )
    # The category was offered on the form for video uploads too, so file it
    # the same way the audio branch above does instead of dropping it.
    if form.cleaned_data.get("category"):
        category = form.cleaned_data["category"]
        category.videos.add(video)
        order = list(category.video_order or [])
        if video.id not in order:
            order.append(video.id)
        category.video_order = order
        category.save(update_fields=["video_order"])

    _notify_storage_after_upload()
    log_activity(request.user, Activity.VERB_UPLOADED, video=video, title=video.title)

    payload = {
        "success": True,
        "video_id": video.id,
        "message": _("Video uploaded successfully"),
    }
    if warning:
        payload["warning"] = warning
    return JsonResponse(payload)


def _notify_storage_after_upload() -> None:
    """Warn the administrator when the storage is getting full.

    Imported lazily to avoid an import cycle, and never allowed to break the
    upload itself.
    """
    try:
        from dashboard.storage import check_and_notify

        check_and_notify()
    except Exception:  # noqa: BLE001 - a storage check must not fail an upload
        logger.warning("Storage check after upload failed", exc_info=True)


def _extract_audio_track(uploaded_file, original_name: str) -> tuple[str, str, str]:
    """Best-effort extraction of a video's audio track as an R2-hosted MP3.

    Returns ``(audio_file_id, audio_url, audio_status)``. On success the status
    is ``"ready"``; when the video has no audio stream it is ``"none"`` (so the
    video page will not keep retrying); on a transient failure it is ``""`` (so
    the next page view retries).
    """
    try:
        source_path, cleanup_source = materialize(uploaded_file)
    except Exception:
        logger.warning("Could not read the upload for MP3 extraction", exc_info=True)
        return "", "", ""

    mp3_path = ""
    try:
        base_name = Path(original_name or "").stem or "audio"
        handle_fd, mp3_path = tempfile.mkstemp(suffix=".mp3")
        os.close(handle_fd)

        if not extract_mp3(source_path, mp3_path):
            logger.info("Video %r has no audio track; skipping MP3.", original_name)
            return "", "", "none"

        with open(mp3_path, "rb") as mp3_file:
            result = upload_audio(mp3_file, base_name + ".mp3")
        return result["path"], result["url"], "ready"
    except (AudioExtractionError, StorageError, OSError):
        logger.warning("MP3 extraction failed for %r", original_name, exc_info=True)
        return "", "", ""
    finally:
        _remove_path(mp3_path)
        _remove_path(cleanup_source)


def _remove_path(path):
    if path:
        try:
            os.remove(path)
        except OSError:
            pass


@write_required
def video_edit(request, video_id):
    """Edit every editable field of an existing video.

    Text fields are always saved. The thumbnail and the video file are only
    touched when a new file is supplied, so correcting a typo never re-uploads
    a large file. Replacing the video discards the derived media (MP3 and
    subtitles) because they describe the footage that was just removed.
    """
    video = get_object_or_404(Video, id=video_id)

    if request.method == "POST":
        form = VideoEditForm(request.POST, request.FILES)
        if not form.is_valid():
            return render(
                request,
                "videos/edit.html",
                {"video": video, "form": form},
                status=400,
            )

        video.title = form.cleaned_data["title"].strip()
        video.description = form.cleaned_data["description"]
        video.orator = form.cleaned_data.get("orator")
        if "youtube_url" in form.cleaned_data:
            video.youtube_url = (form.cleaned_data.get("youtube_url") or "").strip()

        new_thumbnail = form.cleaned_data.get("thumbnail_file")
        new_video = form.cleaned_data.get("video_file")
        remove_thumbnail = form.cleaned_data.get("remove_thumbnail")

        if new_video:
            # Measure the duration before the upload closes the file.
            new_duration = duration_for_upload(new_video)
            audio_file_id, audio_url, audio_status = _extract_audio_track(
                new_video, new_video.name
            )
            try:
                new_video.seek(0)
                result = upload_video(
                    file_data=new_video, file_name=new_video.name
                )
            except StorageError as exc:
                # The MP3 just built from the new file would otherwise be left
                # orphaned in the bucket.
                if audio_file_id:
                    try:
                        delete_file(audio_file_id)
                    except StorageError:
                        pass
                form.add_error("video_file", str(exc))
                return render(
                    request,
                    "videos/edit.html",
                    {"video": video, "form": form},
                    status=400,
                )

            # Everything derived from the old footage is now wrong.
            delete_file(video.file_id)
            delete_file(video.audio_file_id)
            video.subtitle_tracks.all().delete()

            video.file_id = result["path"]
            video.video_url = result["url"]
            video.audio_file_id = audio_file_id
            video.audio_url = audio_url
            video.audio_status = audio_status
            video.audio_error = ""
            video.auto_subtitle_status = ""
            video.auto_subtitle_error = ""
            video.job_started_at = None
            video.duration_seconds = new_duration
            video.save()

            if not audio_file_id and audio_status == "":
                schedule_audio_generation(video.id)
        elif new_thumbnail:
            try:
                thumb = upload_thumbnail(
                    file_data=new_thumbnail.read(),
                    file_name=new_thumbnail.name or "thumbnail.jpg",
                )
            except StorageError as exc:
                form.add_error("thumbnail_file", str(exc))
                return render(
                    request,
                    "videos/edit.html",
                    {"video": video, "form": form},
                    status=400,
                )

            old_thumbnail = video.thumbnail_file_id
            video.thumbnail_file_id = thumb["path"]
            video.thumbnail_url = thumb["url"]
            video.save()
            if old_thumbnail:
                delete_file(old_thumbnail)
        elif remove_thumbnail:
            old_thumbnail = video.thumbnail_file_id
            video.thumbnail_file_id = ""
            video.thumbnail_url = ""
            video.save()
            if old_thumbnail:
                delete_file(old_thumbnail)
        else:
            video.save()

        return redirect(f"{reverse('videos:detail', args=[video.id])}?saved=1")

    return render(
        request,
        "videos/edit.html",
        {
            "video": video,
            "form": VideoEditForm(
                initial={
                    "title": video.title,
                    "description": video.description,
                    "orator": video.orator_id,
                    "youtube_url": video.youtube_url,
                }
            ),
        },
    )


@write_required
@require_POST
def delete_video(request, video_id):
    video = get_object_or_404(Video, id=video_id)

    # Remove the R2 objects first; the database row (and, via CASCADE, its
    # comments, subtitle tracks and playlist entries) is deleted right after.
    video.delete_stored_files()
    video.delete()

    return JsonResponse({"success": True, "message": _("Video deleted")})


@require_POST
def video_vote(request, video_id):
    if not request.user.is_authenticated:
        return JsonResponse(
            {"success": False, "error": _("You must be signed in to vote.")},
            status=403,
        )

    video = get_object_or_404(Video, id=video_id)
    vote_type = request.POST.get("vote")

    if vote_type not in ["like", "dislike"]:
        return JsonResponse({"success": False, "error": _("Invalid vote")}, status=400)

    value = VideoLike.LIKE if vote_type == "like" else VideoLike.DISLIKE

    existing_vote = VideoLike.objects.filter(user=request.user, video=video).first()

    if existing_vote:
        if existing_vote.value == value:
            if value == VideoLike.LIKE:
                video.likes -= 1
            else:
                video.dislikes -= 1
            existing_vote.delete()
            user_vote = None
        else:
            if value == VideoLike.LIKE:
                video.likes += 1
                video.dislikes -= 1
            else:
                video.likes -= 1
                video.dislikes += 1
            existing_vote.value = value
            existing_vote.save()
            user_vote = value
    else:
        VideoLike.objects.create(user=request.user, video=video, value=value)
        if value == VideoLike.LIKE:
            video.likes += 1
        else:
            video.dislikes += 1
        user_vote = value

    video.save(update_fields=["likes", "dislikes"])

    if user_vote == VideoLike.LIKE:
        log_activity(request.user, Activity.VERB_LIKED, video=video, title=video.title)
    elif user_vote == VideoLike.DISLIKE:
        log_activity(request.user, Activity.VERB_DISLIKED, video=video, title=video.title)

    return JsonResponse({
        "likes": video.likes,
        "dislikes": video.dislikes,
        "user_vote": user_vote,
    })


# --- Subtitles / lyrics ----------------------------------------------------

def subtitle_file(request, video_id, language_code):
    """Serve a stored WebVTT track from Django (always same-origin)."""
    track = get_object_or_404(
        SubtitleTrack, video_id=video_id, language_code=language_code
    )
    response = HttpResponse(track.content, content_type="text/vtt; charset=utf-8")
    response["Cache-Control"] = "public, max-age=3600"
    return response


@write_required
@require_POST
def subtitle_upload(request, video_id):
    video = get_object_or_404(Video, id=video_id)

    language_code = (request.POST.get("language_code") or "").strip()
    if language_code not in dict(SubtitleTrack.LANGUAGE_CHOICES):
        return JsonResponse(
            {"success": False, "error": _("Choose a valid language.")}, status=400
        )

    upload = request.FILES.get("subtitle_file")
    if not upload:
        return JsonResponse(
            {"success": False, "error": _("Please choose a subtitle file.")},
            status=400,
        )

    if Path(upload.name).suffix.lower() not in ALLOWED_SUBTITLE_EXTENSIONS:
        return JsonResponse(
            {"success": False, "error": _("Only .vtt, .srt or .txt files are supported.")},
            status=400,
        )

    try:
        content = normalize_to_vtt(upload.read())
    except ValueError as exc:
        return JsonResponse({"success": False, "error": str(exc)}, status=400)

    SubtitleTrack.objects.update_or_create(
        video=video,
        language_code=language_code,
        defaults={
            "label": label_for(language_code),
            "content": content,
            "is_lyrics": language_code == "lyrics",
        },
    )

    return JsonResponse({"success": True, "message": _("Subtitle saved")})


@write_required
@require_POST
def subtitle_delete(request, video_id, language_code):
    track = get_object_or_404(
        SubtitleTrack, video_id=video_id, language_code=language_code
    )
    track.delete()
    return JsonResponse({"success": True, "message": _("Subtitle removed")})


@write_required
@require_POST
def subtitles_generate(request, video_id):
    """Start generating subtitles for a video without uploading anything."""
    video = get_object_or_404(Video, id=video_id)

    if not subtitles_configured():
        return JsonResponse(
            {
                "success": False,
                "error": _(
                    "Automatic subtitles are not configured. "
                    "Set %(key)s in the .env file to enable them."
                )
                % {"key": subtitles_key_hint()},
            },
            status=400,
        )

    if not video.has_audio:
        return JsonResponse(
            {
                "success": False,
                "error": _(
                    "This video has no audio track yet. "
                    "Generate its MP3 first, then create the subtitles."
                ),
            },
            status=400,
        )

    started = schedule_subtitle_generation(video.id, retry=True)
    return JsonResponse(
        {
            "success": True,
            "started": started,
            "message": _("Generating subtitles in the background.")
            if started
            else _("A subtitle run is already in progress for this video."),
        }
    )


@require_GET
def subtitles_status(request, video_id):
    """Report the state of the automatic subtitle run for a video."""
    clear_stale_jobs()
    video = get_object_or_404(Video, id=video_id)
    return JsonResponse(
        {
            "status": video.auto_subtitle_status,
            "error": video.auto_subtitle_error,
            "pending": video.auto_subtitle_status in ("", "processing"),
            "languages": [
                track.language_code for track in video.subtitle_tracks.all()
            ],
        }
    )


# --- Comments --------------------------------------------------------------

def _can_moderate(user) -> bool:
    return user_can_write(user)


@require_POST
def comment_add(request, video_id):
    if not request.user.is_authenticated:
        return JsonResponse(
            {"success": False, "error": _("You must be signed in to comment.")},
            status=403,
        )

    video = get_object_or_404(Video, id=video_id)
    body = (request.POST.get("body") or "").strip()

    if not body:
        return JsonResponse(
            {"success": False, "error": _("Write something first.")}, status=400
        )

    comment = Comment.objects.create(video=video, user=request.user, body=body[:2000])

    log_activity(
        request.user,
        Activity.VERB_COMMENTED,
        video=video,
        title=video.title,
        detail=body[:120],
    )

    display_name = comment.user.first_name or comment.user.username
    return JsonResponse(
        {
            "success": True,
            "comment": {
                "id": comment.id,
                "user": display_name,
                "initial": display_name[:1].upper(),
                "body": comment.body,
                "created": comment.created_at.strftime("%b %d, %Y %H:%M"),
                "can_delete": True,
            },
            "comment_count": video.comments.count(),
        }
    )


@require_POST
def comment_delete(request, comment_id):
    if not request.user.is_authenticated:
        return JsonResponse(
            {"success": False, "error": _("You must be signed in.")}, status=403
        )

    comment = get_object_or_404(Comment.objects.select_related("video"), id=comment_id)
    if not comment.can_delete(request.user):
        return JsonResponse(
            {"success": False, "error": _("You cannot delete this comment.")},
            status=403,
        )

    video = comment.video
    comment.delete()

    return JsonResponse({"success": True, "comment_count": video.comments.count()})


# --- Playlists -------------------------------------------------------------

@login_required
def playlist_list(request):
    playlists = (
        request.user.playlists.annotate(item_count=Count("items"))
        .prefetch_related("items__video")
    )
    return render(request, "videos/playlists.html", {"playlists": playlists})


@login_required
@require_POST
def playlist_create(request):
    title = (request.POST.get("title") or "").strip()
    if not title:
        return JsonResponse(
            {"success": False, "error": _("Give your playlist a name.")}, status=400
        )

    playlist = Playlist.objects.create(
        user=request.user,
        title=title[:120],
        description=(request.POST.get("description") or "").strip(),
        is_public=request.POST.get("is_public") == "1",
    )

    video_ids = request.POST.get("video_ids") or request.POST.get("video_id") or ""
    for vid in [v.strip() for v in str(video_ids).split(",") if v.strip()]:
        video = Video.objects.filter(id=vid).first()
        if video:
            PlaylistItem.objects.get_or_create(playlist=playlist, video=video)

    # A picture chosen while creating the playlist becomes its cover.
    cover_error = _store_playlist_cover(playlist, request.POST.get("cover_data", ""))

    return JsonResponse(
        {
            "success": True,
            "playlist": {
                "id": playlist.id,
                "title": playlist.title,
                "url": reverse("videos:playlist_detail", args=[playlist.id]),
            },
            "cover_error": cover_error,
        }
    )


def _get_owned_playlist(request, playlist_id):
    """Return the playlist if it belongs to the current user, else None."""
    return Playlist.objects.filter(id=playlist_id, user=request.user).first()


def _store_playlist_cover(playlist, cover_data):
    """Upload a ``data:image`` picture and make it the playlist's cover.

    Returns an error message when the upload fails, or an empty string on
    success. The picture being replaced is removed from the bucket so covers
    do not pile up every time the owner changes their mind.
    """
    if not (cover_data or "").startswith("data:image"):
        return ""

    try:
        result = upload_thumbnail(
            file_data=cover_data,
            file_name=f"playlist_{playlist.id}.jpg",
            folder="playlist-covers",
        )
    except StorageError as exc:
        return str(exc)

    previous = playlist.cover_file_id
    playlist.cover_file_id = result["path"]
    playlist.cover_url = result["url"]
    playlist.save(update_fields=["cover_file_id", "cover_url"])

    if previous and previous != result["path"]:
        try:
            delete_file(previous)
        except StorageError:
            pass
    return ""


@login_required
def playlist_detail(request, playlist_id):
    playlist = (
        Playlist.objects.filter(id=playlist_id)
        .prefetch_related("items__video__user", "items__video__orator")
        .first()
    )
    if playlist is None:
        return render(request, "videos/playlist_not_found.html", status=404)

    is_owner = playlist.user_id == request.user.id
    if not playlist.is_public and not is_owner and not _can_moderate(request.user):
        return render(request, "videos/playlist_not_found.html", status=403)

    items = playlist.items.all()
    _attach_card_orators([item.video for item in items])
    try:
        from django.utils.translation import get_language

        playlist.description = _translate_description(playlist.description, get_language())
    except Exception:  # noqa: BLE001
        pass
    return render(
        request,
        "videos/playlist_detail.html",
        {"playlist": playlist, "items": items, "is_owner": is_owner},
    )


@login_required
@require_POST
def playlist_delete(request, playlist_id):
    playlist = _get_owned_playlist(request, playlist_id)
    if playlist is None:
        return JsonResponse(
            {"success": False, "error": _("Playlist not found.")}, status=404
        )
    if playlist.cover_file_id:
        try:
            delete_file(playlist.cover_file_id)
        except StorageError:
            pass
    playlist.delete()
    return JsonResponse({"success": True, "message": _("Playlist deleted")})


@login_required
@require_POST
def playlist_update(request, playlist_id):
    playlist = _get_owned_playlist(request, playlist_id)
    if playlist is None:
        return JsonResponse(
            {"success": False, "error": _("Playlist not found.")}, status=404
        )

    cover_data = request.POST.get("cover_data", "")
    error = _store_playlist_cover(playlist, cover_data)
    if error:
        return JsonResponse({"success": False, "error": error})

    title = (request.POST.get("title") or "").strip()
    if title:
        playlist.title = title[:120]
    if "description" in request.POST:
        playlist.description = (request.POST.get("description") or "").strip()
    if "is_public" in request.POST:
        playlist.is_public = request.POST.get("is_public") == "1"
    playlist.save()

    return JsonResponse({"success": True, "message": _("Playlist updated")})


@login_required
@require_POST
def playlist_toggle_video(request, playlist_id):
    """Add the video to the playlist, or remove it when it is already in."""
    playlist = _get_owned_playlist(request, playlist_id)
    if playlist is None:
        return JsonResponse(
            {"success": False, "error": _("Playlist not found.")}, status=404
        )

    video = get_object_or_404(Video, id=request.POST.get("video_id"))
    item = PlaylistItem.objects.filter(playlist=playlist, video=video).first()

    if item:
        item.delete()
        added = False
    else:
        PlaylistItem.objects.create(playlist=playlist, video=video)
        added = True
        log_activity(
            request.user,
            Activity.VERB_PLAYLIST_ADD,
            video=video,
            title=video.title,
            detail=playlist.title,
        )

    playlist.save(update_fields=["updated_at"])

    return JsonResponse(
        {"success": True, "added": added, "count": playlist.items.count()}
    )


@login_required
@require_POST
def playlist_remove_video(request, playlist_id, video_id):
    playlist = _get_owned_playlist(request, playlist_id)
    if playlist is None:
        return JsonResponse(
            {"success": False, "error": _("Playlist not found.")}, status=404
        )

    PlaylistItem.objects.filter(playlist=playlist, video_id=video_id).delete()
    playlist.save(update_fields=["updated_at"])
    return JsonResponse({"success": True, "message": _("Removed from playlist")})


@write_required
@require_POST
def youtube_audio(request, video_id):
    """Start extracting an MP3 from a YouTube link in the background."""
    video = get_object_or_404(Video.objects, id=video_id)
    if not video.youtube_url:
        return JsonResponse(
            {"success": False, "error": _("This video is not from YouTube.")},
            status=400,
        )
    if video.has_audio:
        return JsonResponse({"success": True, "started": False, "status": "ready"})

    try:
        import yt_dlp
    except ImportError:
        return JsonResponse(
            {"success": False, "error": _("yt-dlp is not installed on this server.")},
            status=400,
        )
    if not is_configured():
        return JsonResponse(
            {"success": False, "error": _("Video storage is not configured yet.")},
            status=400,
        )

    from .audio_tasks import schedule_youtube_audio

    started = schedule_youtube_audio(video.id, retry=True)
    return JsonResponse(
        {"success": True, "started": started, "status": "processing"}
    )


# --- Notes & activity ---------------------------------------------------------

def log_activity(user, verb, video=None, title="", detail=""):
    """Best-effort record of a viewer action. Never breaks the request."""
    if not getattr(user, "is_authenticated", False):
        return
    try:
        Activity.objects.create(
            user=user,
            verb=verb,
            video=video,
            title=title or (video.title if video is not None else ""),
            detail=detail or "",
        )
    except Exception:  # noqa: BLE001
        logger.debug("Could not record activity", exc_info=True)


@require_POST
@require_POST
def save_duration(request, video_id):
    """Record a YouTube video's length, as reported by the browser player.

    Used as a fallback when the server-side lookup (yt-dlp) is unavailable,
    so the thumbnail badge can still be filled in.
    """
    video = get_object_or_404(Video, id=video_id)
    if video.duration_seconds:
        return JsonResponse({"success": True, "duration": video.duration_seconds})
    try:
        duration = float(request.POST.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        return JsonResponse({"success": False, "error": "invalid"}, status=400)
    Video.objects.filter(id=video_id, duration_seconds=0).update(
        duration_seconds=duration
    )
    return JsonResponse({"success": True, "duration": duration})


def note_add(request, video_id):
    if not request.user.is_authenticated:
        return JsonResponse(
            {"success": False, "error": _("You must be signed in to take notes.")},
            status=403,
        )

    video = get_object_or_404(Video, id=video_id)
    body = (request.POST.get("body") or "").strip()
    if not body:
        return JsonResponse(
            {"success": False, "error": _("Write something first.")}, status=400
        )

    try:
        timestamp = float(request.POST.get("timestamp") or 0)
    except (TypeError, ValueError):
        timestamp = 0.0
    if timestamp < 0:
        timestamp = 0.0

    note = VideoNote.objects.create(
        user=request.user, video=video, timestamp_seconds=timestamp, body=body[:4000]
    )

    log_activity(
        request.user,
        Activity.VERB_NOTED,
        video=video,
        title=video.title,
        detail=f"at {note.timestamp_formatted}: {note.body[:120]}",
    )

    return JsonResponse(
        {
            "success": True,
            "note": {
                "id": note.id,
                "body": note.body,
                "timestamp": note.timestamp_seconds,
                "timestamp_formatted": note.timestamp_formatted,
                "created": note.created_at.strftime("%b %d, %Y %H:%M"),
            },
        }
    )


@require_POST
def note_delete(request, note_id):
    if not request.user.is_authenticated:
        return JsonResponse(
            {"success": False, "error": _("You must be signed in.")}, status=403
        )
    note = get_object_or_404(VideoNote, id=note_id)
    if note.user_id != request.user.id and not _can_moderate(request.user):
        return JsonResponse(
            {"success": False, "error": _("You cannot delete this note.")},
            status=403,
        )
    note.delete()
    return JsonResponse({"success": True})


def my_notes(request):
    if not request.user.is_authenticated:
        return redirect("accounts:login")
    notes = list(
        VideoNote.objects.filter(user=request.user)
        .select_related("video__user", "video__orator")
        .order_by("-created_at")
    )
    _attach_card_orators([note.video for note in notes])
    return render(request, "videos/my_notes.html", {"notes": notes})


def ask(request):
    """Page where visitors can ask questions about Islam and the orators.

    Open to every visitor (guest accounts included): administrators control
    it through the AskSettings switch and the hourly limit in the answer
    service, not by gating the page itself. A ``?q=`` parameter pre-fills
    the question box (used by the orator pages' "Ask DMWM" call to action).
    """
    from knowledge.answer import chat_provider
    from knowledge.models import AskSettings

    ask_settings = AskSettings.load()
    return render(
        request,
        "videos/ask.html",
        {
            "ask_configured": chat_provider() is not None,
            "ask_enabled": ask_settings.is_enabled,
            "external_search_enabled": ask_settings.external_search_enabled,
            # The hero portraits follow the orator records, so a rename or a
            # new portrait in the dashboard is reflected here at once.
            "hero_orators": list(Orator.objects.order_by("order", "name")),
            "initial_question": (request.GET.get("q") or "")[:500],
        },
    )


# At most two generations at a time per worker process. An answer can take
# tens of seconds (library scan + web research + model call); without a cap,
# a handful of concurrent questions occupy every worker thread and the whole
# site — pictures included — starts failing with "no healthy upstream".
_ASK_CONCURRENCY = threading.BoundedSemaphore(2)


@require_POST
def ask_send(request):
    """Start answering a question in the background; return the job id at once.

    Generation (library scan + web research + model call) routinely takes
    longer than production ingresses allow a single request to live, which
    used to surface in the browser as a generic "Network error" — and, with
    every worker thread held by slow generations, took the whole site down
    with it. So this returns immediately with a processing AskInteraction
    row; a worker thread fills it in while the page polls ask_result. The
    concurrency cap ensures Ask can never occupy every worker thread.
    """
    from knowledge.answer import clean_history
    from knowledge.models import AskInteraction

    question = (request.POST.get("question") or "").strip()
    if not question:
        return JsonResponse(
            {"success": False, "error": _("Ask a question first.")}, status=400
        )
    language = (request.POST.get("language") or request.LANGUAGE_CODE or "en").strip()
    history = clean_history(request.POST.get("history"))

    if not _ASK_CONCURRENCY.acquire(blocking=False):
        return JsonResponse(
            {
                "success": False,
                "error": _("Ask DMWM is busy right now. Please try again in a moment."),
            },
            status=429,
        )

    job = AskInteraction.objects.create(
        user=request.user if request.user.is_authenticated else None,
        question=question,
        language=language[:12],
        status=AskInteraction.STATUS_PROCESSING,
        progress_stage="searching",
    )

    def progress(stage):
        AskInteraction.objects.filter(pk=job.pk).update(progress_stage=stage)

    def run():
        from knowledge.answer import answer_question

        try:
            answer_question(
                question=question,
                language=language,
                history=history,
                user=request.user,
                progress=progress,
                interaction=job,
            )
        except Exception:  # noqa: BLE001
            logger.exception("Ask DMWM failed")
            AskInteraction.objects.filter(pk=job.pk).update(
                status=AskInteraction.STATUS_ERROR,
                error=_("The assistant could not complete that request. Please try again."),
                progress_stage="",
            )
        finally:
            _ASK_CONCURRENCY.release()
            connection.close()

    threading.Thread(target=run, daemon=True, name="ask-dmwm").start()
    return JsonResponse({"job_id": job.pk, "status": "processing", "success": True})


@require_GET
def ask_result(request, interaction_id):
    """Poll one Ask job: processing stage, or the finished answer payload."""
    from knowledge.models import AskInteraction

    job = get_object_or_404(AskInteraction, pk=interaction_id)
    if job.user_id and job.user_id != getattr(request.user, "id", None) \
            and not getattr(request.user, "is_staff", False):
        raise Http404("Unknown job.")
    if job.status == AskInteraction.STATUS_PROCESSING:
        return JsonResponse(
            {"status": "processing", "stage": job.progress_stage or "thinking"}
        )
    failed = job.status == AskInteraction.STATUS_ERROR
    return JsonResponse(
        {
            "status": "done",
            "success": not failed,
            "answer": job.answer,
            # Visitors see a plain retry message; the provider-by-provider
            # detail stays on the interaction for the admin dashboard.
            "error": (
                _("The assistant could not complete that request. Please try again.")
                if failed
                else job.error
            ),
            "references": job.references or [],
            "interaction_id": job.pk,
            "used_internal": job.used_internal,
            "used_external": job.used_external,
        }
    )


def my_activity(request):
    if not request.user.is_authenticated:
        return redirect("accounts:login")

    # Optional ?verb= filter (for example ?verb=watched). An unknown value is
    # ignored rather than erroring, so a stale bookmark just shows everything.
    verb_labels = dict(Activity.VERB_CHOICES)
    selected_verb = request.GET.get("verb", "")
    if selected_verb not in verb_labels:
        selected_verb = ""

    user_activities = Activity.objects.filter(user=request.user)

    # Filter chips with their counts, in the model's verb order.
    counts = {
        row["verb"]: row["n"] for row in user_activities.values("verb").annotate(n=Count("id"))
    }
    verb_filters = [
        {"verb": verb, "label": label, "count": counts[verb]}
        for verb, label in Activity.VERB_CHOICES
        if verb in counts
    ]

    if selected_verb:
        user_activities = user_activities.filter(verb=selected_verb)

    activities = list(
        user_activities.select_related("video", "video__orator")
        .order_by("-created_at")[:200]
    )
    _attach_card_orators(
        [activity.video for activity in activities if activity.video_id]
    )

    today = timezone.localdate()
    return render(
        request,
        "videos/my_activity.html",
        {
            "activities": activities,
            "verb_filters": verb_filters,
            "active_verb": selected_verb,
            "total_count": sum(counts.values()),
            "today": today,
            "yesterday": today - timedelta(days=1),
        },
    )


# --- Watch Later ---------------------------------------------------------------

def _watch_later_playlist(user):
    """Get or create the user's private 'Watch Later' playlist."""
    playlist = Playlist.objects.filter(user=user, title="Watch Later").first()
    if playlist is None:
        playlist = Playlist.objects.create(
            user=user, title="Watch Later", is_public=False
        )
    return playlist


def watch_later(request):
    if not request.user.is_authenticated:
        return redirect("accounts:login")
    playlist = _watch_later_playlist(request.user)
    items = playlist.items.all()
    _attach_card_orators([item.video for item in items])
    return render(
        request, "videos/playlist_detail.html",
        {"playlist": playlist, "items": items, "is_owner": True},
    )


@require_POST
def watch_later_toggle(request, video_id):
    if not request.user.is_authenticated:
        return JsonResponse(
            {"success": False, "error": _("You must be signed in.")}, status=403
        )
    video = get_object_or_404(Video, id=video_id)
    playlist = _watch_later_playlist(request.user)
    item = PlaylistItem.objects.filter(playlist=playlist, video=video).first()
    if item:
        item.delete()
        added = False
    else:
        PlaylistItem.objects.create(playlist=playlist, video=video)
        added = True
        log_activity(
            request.user, Activity.VERB_PLAYLIST_ADD, video=video,
            title=video.title, detail="Watch Later",
        )
    playlist.save(update_fields=["updated_at"])
    return JsonResponse({"success": True, "added": added})
@require_GET
def debug_audio_one(request):
    """Temporary: extract audio for one YouTube video and return the result."""
    video_id = request.GET.get("id")
    if not video_id:
        return JsonResponse({"error": "missing id"}, status=400)
    try:
        video_id = int(video_id)
    except ValueError:
        return JsonResponse({"error": "bad id"}, status=400)
    from videos.models import Video
    from videos.audio_tasks import generate_youtube_audio

    video = Video.objects.filter(id=video_id).first()
    if video is None:
        return JsonResponse({"error": "not found"}, status=404)
    before = video.audio_status
    result = generate_youtube_audio(video_id)
    video.refresh_from_db()
    return JsonResponse(
        {
            "result": result,
            "before": before,
            "after_status": video.audio_status,
            "audio_file_id": video.audio_file_id,
            "audio_error": video.audio_error,
        }
    )
