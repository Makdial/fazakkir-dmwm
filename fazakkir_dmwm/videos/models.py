import logging
import re
from pathlib import Path

from django.contrib.auth.models import User
from django.db import models
from django.utils.translation import gettext_lazy as _

from . import r2_storage
from .subtitles import CAPTION_LANGUAGES, language_choices

logger = logging.getLogger(__name__)


YOUTUBE_ID_PATTERNS = (
    r"youtube\.com/watch\?v=([A-Za-z0-9_-]{11})",
    r"youtu\.be/([A-Za-z0-9_-]{11})",
    r"youtube\.com/embed/([A-Za-z0-9_-]{11})",
    r"youtube\.com/shorts/([A-Za-z0-9_-]{11})",
)


def youtube_id_from_url(url):
    """The 11-character YouTube video id in ``url``, or an empty string."""
    url = (url or "").strip()
    for pattern in YOUTUBE_ID_PATTERNS:
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    return ""


class Video(models.Model):
    # ``user`` is the administrator who uploaded the video. Videos are public
    # and visible to every visitor regardless of who uploaded them.
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="videos")

    # The orator (speaker) an administrator picked for this recording. Cards
    # name this orator first; blank means "work it out" from the orator's
    # category / search terms, the way Orator.related_videos groups them.
    orator = models.ForeignKey(
        "Orator",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="assigned_videos",
        verbose_name=_("Orator"),
    )
    title = models.CharField(max_length=120)
    description = models.TextField(blank=True)

    # An audio-only upload (a recitation with no recording) has no video file
    # at all, so these two are blank for it and ``media_type`` says so.
    MEDIA_TYPE_CHOICES = [
        ("video", _("Video")),
        ("audio", _("Audio only")),
    ]
    media_type = models.CharField(
        max_length=10, choices=MEDIA_TYPE_CHOICES, default="video"
    )

    # ``file_id`` stores the Cloudflare R2 object path (used for deletion),
    # while ``video_url`` is the public URL used by the player.
    file_id = models.CharField(max_length=200, blank=True, default="")
    video_url = models.URLField(max_length=500, blank=True, default="")

    # Optional YouTube source. When set, the video can be played from YouTube
    # (embedded player) even before it has been imported into R2, and an
    # administrator can trigger an import to make it a first-class recording
    # with MP3 extraction, subtitles and offline support.
    youtube_url = models.URLField(max_length=500, blank=True, default="")

    # Same idea for the optional/auto-generated thumbnail.
    thumbnail_file_id = models.CharField(max_length=200, blank=True, default="")
    thumbnail_url = models.URLField(max_length=500, blank=True)

    # Extracted MP3 audio track. Empty when the video has no audio stream.
    audio_file_id = models.CharField(max_length=200, blank=True, default="")
    audio_url = models.URLField(max_length=500, blank=True)

    # Video/audio duration in seconds. 0 means not computed yet.
    duration_seconds = models.FloatField(default=0.0, blank=True)

    # Status of the automatic MP3 extraction (see ``audio_tasks``).
    AUDIO_STATUS_CHOICES = [
        ("", _("Not generated")),
        ("processing", _("Generating")),
        ("ready", _("Ready")),
        ("none", _("No audio track")),
        ("failed", _("Failed")),
    ]
    audio_status = models.CharField(
        max_length=12, choices=AUDIO_STATUS_CHOICES, blank=True, default=""
    )
    audio_error = models.CharField(max_length=500, blank=True, default="")

    # Status of the automatic subtitle + translation run (see ``transcription``).
    AUTO_SUBTITLE_STATUS_CHOICES = [
        ("", _("Not generated")),
        ("processing", _("Generating")),
        ("ready", _("Ready")),
        ("failed", _("Failed")),
    ]
    auto_subtitle_status = models.CharField(
        max_length=12, choices=AUTO_SUBTITLE_STATUS_CHOICES, blank=True, default=""
    )
    auto_subtitle_error = models.CharField(max_length=500, blank=True, default="")

    # When the current MP3 / subtitle job started. A host that sleeps or
    # restarts can kill the worker mid-job, so a "processing" flag older than
    # the stale threshold is treated as abandoned and may be retried.
    job_started_at = models.DateTimeField(null=True, blank=True)

    views = models.PositiveIntegerField(default=0)
    likes = models.PositiveIntegerField(default=0)
    dislikes = models.PositiveIntegerField(default=0)

    # Manual position on the home page. Administrators drag the rows on the
    # dashboard's "Home order" page and each one is numbered from 1. Left at 0
    # it means "not arranged yet", so it sorts ahead of the arranged rows and
    # the newest upload still comes first on its own.
    position = models.PositiveIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["position", "-created_at"]

    def __str__(self):
        return self.title

    @property
    def playback_url(self):
        """A URL the browser can play: the public URL or a presigned link."""
        return r2_storage.resolve_url(self.file_id, self.video_url)

    @property
    def display_thumbnail_url(self):
        """Public or presigned thumbnail URL, or an empty string."""
        url = r2_storage.resolve_url(self.thumbnail_file_id, self.thumbnail_url)
        if url:
            return url
        # Fall back to YouTube's thumbnail for recordings sourced from a link.
        if self.youtube_video_id:
            return f"https://img.youtube.com/vi/{self.youtube_video_id}/hqdefault.jpg"
        return ""

    @property
    def has_audio(self):
        """True when an MP3 audio track is available for this video."""
        return bool(self.audio_file_id)

    @property
    def is_audio_only(self):
        """True for an audio upload with no picture behind it."""
        return self.media_type == "audio" or not self.file_id

    @property
    def has_video(self):
        """True when there is a picture to play."""
        return not self.is_audio_only and bool(self.file_id)

    @property
    def is_youtube(self):
        """True when this recording came from a YouTube link."""
        return bool(self.youtube_url)

    @property
    def youtube_video_id(self):
        """Extract the 11-character video id from a YouTube URL, or ''."""
        return youtube_id_from_url(self.youtube_url)

    @property
    def youtube_embed_url(self):
        vid = self.youtube_video_id
        if not vid:
            return ""
        return f"https://www.youtube.com/embed/{vid}"

    @property
    def audio_playback_url(self):
        """A URL the browser can play the MP3 from, or an empty string."""
        return r2_storage.resolve_url(self.audio_file_id, self.audio_url)

    @property
    def video_download_url(self):
        """A URL that downloads the video, or an empty string for audio-only."""
        if not self.file_id:
            return ""
        suffix = Path(self.file_id).suffix or ".mp4"
        return r2_storage.download_url(
            self.file_id, f"{self.title}{suffix}", self.video_url
        )

    @property
    def audio_download_url(self):
        """A URL that downloads the MP3, or an empty string when there is none."""
        if not self.audio_file_id:
            return ""
        return r2_storage.download_url(
            self.audio_file_id, f"{self.title}.mp3", self.audio_url
        )

    @property
    def duration_formatted(self):
        """Format duration as M:SS or H:MM:SS."""
        total = int(round(self.duration_seconds or 0))
        if total < 0:
            total = 0
        hours, remainder = divmod(total, 3600)
        minutes, seconds = divmod(remainder, 60)
        if hours:
            return f"{hours}:{minutes:02d}:{seconds:02d}"
        return f"{minutes}:{seconds:02d}"

    def delete_stored_files(self) -> None:
        """Best-effort removal of every R2 object that belongs to this video.

        Called whenever a video is deleted (directly, or because its owner's
        account was removed) so the bucket does not keep orphaned files.
        """
        for path in (self.thumbnail_file_id, self.audio_file_id, self.file_id):
            if not path:
                continue
            try:
                r2_storage.delete_file(path)
            except Exception:  # noqa: BLE001 - storage cleanup must never block a delete
                logger.warning("Could not remove R2 object %r", path, exc_info=True)


class Category(models.Model):
    """A grouping of videos, managed by administrators.

    Videos can belong to several categories, so the relation is many-to-many:
    the admin picks which videos go into each category from the category page.
    """

    name = models.CharField(max_length=80, unique=True)
    slug = models.SlugField(max_length=90, unique=True, blank=True)
    parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.CASCADE, related_name="children"
    )
    order = models.PositiveIntegerField(default=0)
    videos = models.ManyToManyField(
        "Video", related_name="categories", blank=True
    )
    # Ordered list of video ids for this category, so the dashboard can
    # reorder the videos without a separate through model.
    video_order = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["order", "name"]
        verbose_name_plural = "categories"

    def __str__(self):
        return self.name

    @classmethod
    def tree(cls):
        """Return ``(category, depth)`` pairs in parent-before-child order.

        Siblings keep the model ordering (display order then name). Categories
        left outside the tree by stray data are still yielded at depth 0 so the
        administrator can always manage them.
        """
        categories = list(cls.objects.all())
        children = {}
        for category in categories:
            children.setdefault(category.parent_id, []).append(category)
        ordered = []
        seen = set()

        def visit(parent_id, depth):
            for child in children.get(parent_id, []):
                if child.pk in seen:
                    continue
                seen.add(child.pk)
                ordered.append((child, depth))
                visit(child.pk, depth + 1)

        visit(None, 0)
        for category in categories:
            if category.pk not in seen:
                ordered.append((category, 0))
        return ordered

    def descendant_ids(self) -> set[int]:
        """Ids of every subcategory below this category, at any depth."""
        if not self.pk:
            return set()
        children = {}
        for category_id, parent_id in type(self).objects.values_list(
            "id", "parent_id"
        ):
            children.setdefault(parent_id, []).append(category_id)
        found = set()
        stack = list(children.get(self.pk, []))
        while stack:
            category_id = stack.pop()
            if category_id in found:
                continue
            found.add(category_id)
            stack.extend(children.get(category_id, []))
        return found

    def subtree_ids(self) -> set[int]:
        """This category's id together with all its subcategories' ids."""
        return {self.pk} | self.descendant_ids()

    def save(self, *args, **kwargs):
        if not self.slug:
            from django.utils.text import slugify

            base = slugify(self.name) or "category"
            slug = base
            i = 2
            while Category.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug = "%s-%d" % (base, i)
                i += 1
            self.slug = slug
        super().save(*args, **kwargs)


class Orator(models.Model):
    """A featured orator profile page (Ask DMWM hero portraits link here).

    The page describes the orator and lists their related recordings. A
    recording counts as related when it sits in the orator's category (or a
    sub-category of it) or when its title/description mentions one of the
    orator's search terms — uploads are not always categorised, and titles
    almost always name the speaker.
    """

    name = models.CharField(max_length=160, unique=True)
    slug = models.SlugField(max_length=120, unique=True)
    tagline = models.CharField(max_length=200, blank=True, default="")
    summary = models.TextField(blank=True, default="")
    biography = models.TextField(blank=True, default="", help_text="Paragraphs separated by blank lines.")
    achievements = models.JSONField(default=list, blank=True, help_text="List of short achievement strings.")
    image_path = models.CharField(max_length=200, blank=True, default="", help_text="Static path, e.g. img/orators/sy-al-maktoum.jpg.")
    # An uploaded profile photo in object storage (R2), like album pictures.
    # When set it wins over the static image_path above, so an administrator
    # can change the photo from the dashboard without a redeploy.
    profile_photo_file_id = models.CharField(max_length=200, blank=True, default="", help_text="Uploaded profile photo (storage path).")
    profile_photo_url = models.URLField(max_length=500, blank=True, default="", help_text="Stored URL of the uploaded profile photo.")
    wikipedia_url = models.URLField(max_length=500, blank=True, default="")
    category = models.ForeignKey(
        "Category", null=True, blank=True, on_delete=models.SET_NULL, related_name="orators"
    )
    search_terms = models.JSONField(default=list, blank=True, help_text="Title/description phrases identifying this orator's recordings.")
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "name"]

    def __str__(self):
        return self.name

    def delete_stored_file(self):
        """Remove the uploaded profile photo from storage, if there is one."""
        if self.profile_photo_file_id:
            try:
                r2_storage.delete_file(self.profile_photo_file_id)
            except Exception:  # noqa: BLE001 - cleanup must never block a delete
                pass

    def delete(self, *args, **kwargs):
        self.delete_stored_file()
        return super().delete(*args, **kwargs)

    @property
    def portrait_url(self):
        """URL of the portrait, or "" when no portrait file exists.

        An uploaded profile photo wins; otherwise the static ``image_path``
        is used. That path is whatever an administrator typed, and it may
        point at a file that was never added to the static files. Rendering
        it through ``{% static %}`` then raises ``ValueError`` under the
        manifest storage and 500s every page that lists orators, so
        templates must use this instead: "" falls back to the initials
        avatar they already draw behind the portrait.
        """
        if self.profile_photo_file_id or self.profile_photo_url:
            return r2_storage.resolve_url(
                self.profile_photo_file_id, self.profile_photo_url
            )
        if not self.image_path:
            return ""
        from django.contrib.staticfiles import finders
        from django.contrib.staticfiles.storage import staticfiles_storage
        from django.templatetags.static import get_static_prefix

        if not finders.find(self.image_path):
            return ""
        try:
            return staticfiles_storage.url(self.image_path)
        except (OSError, ValueError):
            return f"{get_static_prefix()}{self.image_path}"

    def related_videos(self):
        from django.db.models import Q

        ids = set()
        # Recordings an administrator assigned to this orator by hand always
        # belong to their page, whatever their title or category says.
        ids.update(
            Video.objects.filter(orator_id=self.pk).values_list("id", flat=True)
        )
        if self.category_id:
            category_ids = self.category.subtree_ids()
            ids.update(
                Video.objects.filter(categories__id__in=category_ids).values_list("id", flat=True)
            )
        query = Q()
        for term in self.search_terms or []:
            term = (term or "").strip()
            if term:
                query |= Q(title__icontains=term) | Q(description__icontains=term)
        if query:
            ids.update(Video.objects.filter(query).values_list("id", flat=True))
        return (
            Video.objects.filter(pk__in=ids)
            .select_related("user")
            .order_by("-views", "-created_at")
            .distinct()
        )


class OratorAlbum(models.Model):
    """A photo album on an orator's profile page.

    Administrators (read & write staff) create albums and upload pictures
    into them; visitors browse them from the orator's page and open each
    picture in a lightbox. The pictures themselves live in R2, exactly like
    playlist covers and video thumbnails.
    """

    orator = models.ForeignKey(
        Orator, on_delete=models.CASCADE, related_name="albums"
    )
    title = models.CharField(max_length=160)
    slug = models.SlugField(max_length=170, unique=True, blank=True)
    description = models.TextField(blank=True, default="")
    # The picture shown on album cards. Empty means "the first picture in
    # the album", the way a playlist falls back to its first video.
    cover_photo = models.ForeignKey(
        "OratorPhoto",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    created_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="orator_albums"
    )
    order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["order", "-created_at"]

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        if not self.slug:
            from django.utils.text import slugify

            base = (slugify(self.title) or "album")[:160]
            slug = base
            i = 2
            while OratorAlbum.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                suffix = "-%d" % i
                slug = base[: 170 - len(suffix)] + suffix
                i += 1
            self.slug = slug
        super().save(*args, **kwargs)

    # List pages annotate ``photo_count`` (see videos.views._annotated_albums);
    # a property of the same name would clash with the annotation.

    @property
    def display_cover_url(self):
        """The picture to show for the album, or an empty string."""
        if self.cover_photo_id:
            url = self.cover_photo.display_url
            if url:
                return url
        for photo in self.photos.all():
            if photo.display_url:
                return photo.display_url
        return ""

    def delete_stored_files(self) -> None:
        """Best-effort removal of every R2 object that belongs to this album."""
        for photo in self.photos.all():
            photo.delete_stored_file()


class OratorPhoto(models.Model):
    """One picture inside an :class:`OratorAlbum`."""

    album = models.ForeignKey(
        OratorAlbum, on_delete=models.CASCADE, related_name="photos"
    )
    # ``file_id`` stores the Cloudflare R2 object path (used for deletion),
    # while ``url`` is the public URL used by the browser.
    file_id = models.CharField(max_length=200, blank=True, default="")
    url = models.URLField(max_length=500, blank=True, default="")
    caption = models.CharField(max_length=200, blank=True, default="")
    order = models.PositiveIntegerField(default=0)
    uploaded_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="orator_photos"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["order", "created_at", "id"]

    def __str__(self):
        return self.caption or f"Photo {self.pk}"

    @property
    def display_url(self):
        """Public or presigned URL for this picture, or an empty string."""
        return r2_storage.resolve_url(self.file_id, self.url)

    @property
    def download_url(self):
        """A URL that downloads the picture under its caption, if it has one."""
        if not self.file_id:
            return self.url
        suffix = Path(self.file_id).suffix or ".jpg"
        name = self.caption or "photo"
        return r2_storage.download_url(self.file_id, f"{name}{suffix}", self.url)

    def delete_stored_file(self) -> None:
        """Best-effort removal of this picture's R2 object."""
        if not self.file_id:
            return
        try:
            r2_storage.delete_file(self.file_id)
        except Exception:  # noqa: BLE001 - storage cleanup must never block a delete
            logger.warning(
                "Could not remove R2 object %r", self.file_id, exc_info=True
            )


class SubtitleTrack(models.Model):
    """A subtitle or lyrics track attached to a video.

    The WebVTT text is stored in the database (these files are tiny) and served
    from Django so the browser never has to make a cross-origin request for it.
    """

    LANGUAGE_CHOICES = language_choices()

    video = models.ForeignKey(Video, on_delete=models.CASCADE, related_name="subtitle_tracks")
    language_code = models.CharField(max_length=10, choices=LANGUAGE_CHOICES)
    label = models.CharField(max_length=50)
    content = models.TextField(help_text="WebVTT subtitle/lyrics text.")
    is_lyrics = models.BooleanField(default=False)
    is_enabled_by_default = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["language_code"]
        unique_together = ("video", "language_code")

    def __str__(self):
        return f"{self.video.title} - {self.label}"

    @property
    def display_label(self):
        """Translated label shown in the player UI."""
        from django.utils.translation import gettext

        # Translate the English name for known languages; anything else (a
        # caption language without a catalogue entry) falls back to the stored
        # label, which itself defaults to the code.
        name = CAPTION_LANGUAGES.get(self.language_code)
        if name is None:
            return self.label
        return gettext(name)


class VideoLike(models.Model):
    LIKE = 1
    DISLIKE = -1
    LIKE_CHOICES = [
        (LIKE, "Like"),
        (DISLIKE, "Dislike"),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE)
    video = models.ForeignKey(Video, on_delete=models.CASCADE, related_name="user_likes")
    value = models.SmallIntegerField(choices=LIKE_CHOICES)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ["user", "video"]

    def __str__(self):
        action = "liked" if self.value == self.LIKE else "disliked"
        return f"{self.user.username} {action} {self.video.title}"


class Playlist(models.Model):
    """A named collection of videos owned by one user.

    Every signed-in account (administrators included) can keep playlists.
    """

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="playlists")
    title = models.CharField(max_length=120)
    description = models.TextField(blank=True)
    is_public = models.BooleanField(
        default=False,
        help_text=_("Public playlists can be viewed by anyone."),
    )

    # The picture the owner picked for the playlist. ``cover_file_id`` is the
    # R2 object path (needed to delete it), ``cover_url`` its public address.
    cover_file_id = models.CharField(max_length=200, blank=True, default="")
    cover_url = models.URLField(max_length=500, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]

    def __str__(self):
        return self.title

    @property
    def video_count(self):
        return self.items.count()

    @property
    def display_cover_url(self):
        """The picture to show for the playlist, or an empty string.

        The owner's own cover wins. Without one, the first video in the list
        that has a picture stands in for it, the way YouTube does.
        """
        chosen = r2_storage.resolve_url(self.cover_file_id, self.cover_url)
        if chosen:
            return chosen
        for item in self.items.all():
            thumbnail = item.video.display_thumbnail_url
            if thumbnail:
                return thumbnail
        return ""

    def contains(self, video) -> bool:
        return self.items.filter(video=video).exists()


class PlaylistItem(models.Model):
    """A single video inside a :class:`Playlist`."""

    playlist = models.ForeignKey(
        Playlist, on_delete=models.CASCADE, related_name="items"
    )
    video = models.ForeignKey(
        Video, on_delete=models.CASCADE, related_name="playlist_items"
    )
    position = models.PositiveIntegerField(default=0)
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["position", "added_at"]
        unique_together = ("playlist", "video")

    def __str__(self):
        return f"{self.playlist.title} - {self.video.title}"


class Comment(models.Model):
    """A viewer's comment on a video."""

    video = models.ForeignKey(Video, on_delete=models.CASCADE, related_name="comments")
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="comments")
    body = models.TextField(max_length=2000)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.user.username} on {self.video.title}"

    def can_delete(self, user) -> bool:
        """Authors may delete their own comments; staff may delete any."""
        if not user or not user.is_authenticated:
            return False
        if self.user_id == user.id:
            return True
        from core.permissions import user_can_write

        return user_can_write(user)


class VideoNote(models.Model):
    """A personal note a viewer takes on a video.

    Notes belong to the account that wrote them (guest or registered). They can
    be anchored to a playback position so a viewer can jump back to the moment
    a thought came to them, the way YouTube's "save note" feature works.
    """

    VERB_CHOICES = [
        ("note", "Note"),
    ]

    user = models.ForeignKey(
        "auth.User", on_delete=models.CASCADE, related_name="video_notes"
    )
    video = models.ForeignKey(Video, on_delete=models.CASCADE, related_name="notes")
    timestamp_seconds = models.FloatField(default=0.0, blank=True)
    body = models.TextField(max_length=4000)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.user.username} note on {self.video.title}"

    @property
    def timestamp_formatted(self):
        total = int(round(self.timestamp_seconds or 0))
        if total < 0:
            total = 0
        hours, remainder = divmod(total, 3600)
        minutes, seconds = divmod(remainder, 60)
        if hours:
            return f"{hours}:{minutes:02d}:{seconds:02d}"
        return f"{minutes}:{seconds:02d}"


class Activity(models.Model):
    """A record of something a viewer did on the site.

    Used to build the "My activity" page: every watch, like, comment, note,
    playlist change and upload leaves a row here so the viewer can look back at
    what they have been doing.
    """

    VERB_WATCHED = "watched"
    VERB_LIKED = "liked"
    VERB_DISLIKED = "disliked"
    VERB_COMMENTED = "commented"
    VERB_NOTED = "noted"
    VERB_PLAYLIST_ADD = "playlist_add"
    VERB_UPLOADED = "uploaded"
    VERB_DOWNLOADED = "downloaded"
    VERB_CHOICES = [
        (VERB_WATCHED, "Watched"),
        (VERB_LIKED, "Liked"),
        (VERB_DISLIKED, "Disliked"),
        (VERB_COMMENTED, "Commented"),
        (VERB_NOTED, "Noted"),
        (VERB_PLAYLIST_ADD, "Added to playlist"),
        (VERB_UPLOADED, "Uploaded"),
        (VERB_DOWNLOADED, "Downloaded"),
    ]

    user = models.ForeignKey(
        "auth.User", on_delete=models.CASCADE, related_name="activities"
    )
    verb = models.CharField(max_length=20, choices=VERB_CHOICES)
    video = models.ForeignKey(
        Video, on_delete=models.CASCADE, null=True, blank=True, related_name="activities"
    )
    title = models.CharField(max_length=200, blank=True, default="")
    detail = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.user.username} {self.verb} {self.title}"
