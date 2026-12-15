from django.urls import path

from knowledge import views as knowledge_views

from . import composition_views, views

app_name = "videos"

urlpatterns = [
    path("composition/", composition_views.composition_page, name="composition"),
    path("composition/start/", composition_views.composition_start, name="composition_start"),
    path(
        "composition/status/<uuid:job_id>/",
        composition_views.composition_status,
        name="composition_status",
    ),
    path(
        "composition/download/<uuid:job_id>/",
        composition_views.composition_download,
        name="composition_download",
    ),
    path(
        "composition/discard/<uuid:job_id>/",
        composition_views.composition_discard,
        name="composition_discard",
    ),
    path("", views.video_list, name="list"),
    path("search/", views.video_search, name="search"),
    path("offline/", views.offline_library, name="offline"),
    path("upload/", views.video_upload_page, name="upload"),
    path("upload/submit/", views.video_upload, name="upload_submit"),
    path("upload/youtube/", views.youtube_import, name="youtube_import"),
    path("playlists/", views.playlist_list, name="playlists"),
    path("watch-later/", views.watch_later, name="watch_later"),
    path("playlists/new/", views.playlist_create, name="playlist_create"),
    path("playlists/<int:playlist_id>/", views.playlist_detail, name="playlist_detail"),
    path("playlists/<int:playlist_id>/delete/", views.playlist_delete, name="playlist_delete"),
    path("playlists/<int:playlist_id>/update/", views.playlist_update, name="playlist_update"),
    path("playlists/<int:playlist_id>/toggle/", views.playlist_toggle_video, name="playlist_toggle"),
    path(
        "playlists/<int:playlist_id>/remove/<int:video_id>/",
        views.playlist_remove_video,
        name="playlist_remove",
    ),
    path("comments/<int:comment_id>/delete/", views.comment_delete, name="comment_delete"),
    path("<int:video_id>", views.video_detail, name="detail"),
    path("<int:video_id>/duration/", views.save_duration, name="save_duration"),
    path("debug-audio-one/", views.debug_audio_one, name="debug_audio_one"),
    path("notes/<int:note_id>/delete/", views.note_delete, name="note_delete"),
    path("notes/", views.my_notes, name="my_notes"),
    path("ask/", views.ask, name="ask"),
    path("ask/send/", views.ask_send, name="ask_send"),
    path("ask/result/<int:interaction_id>/", views.ask_result, name="ask_result"),
    path("ask/feedback/", knowledge_views.feedback, name="ask_feedback"),
    path("activity/", views.my_activity, name="my_activity"),
    path("<int:video_id>/playback/", views.video_playback, name="playback"),
    path("<int:video_id>/meta/", views.video_meta, name="video_meta"),
    path("<int:video_id>/thumbnail/", views.video_thumbnail, name="video_thumbnail"),
    path("<int:video_id>/video-stream/", views.video_stream, name="video_stream"),
    path("<int:video_id>/audio-stream/", views.audio_stream, name="audio_stream"),
    path("<int:video_id>/audio-status/", views.audio_status, name="audio_status"),
    path("<int:video_id>/audio-generate/", views.audio_generate, name="audio_generate"),
    path("<int:video_id>/youtube-audio/", views.youtube_audio, name="youtube_audio"),
    path("channel/<str:username>/", views.channel_videos, name="channel"),
    path("orators/", views.orator_list, name="orator_list"),
    path("orators/<slug:slug>/", views.orator_detail, name="orator_detail"),
    path("orators/<slug:slug>/albums/", views.orator_albums, name="orator_albums"),
    path(
        "orators/<slug:slug>/albums/new/",
        views.orator_album_create,
        name="orator_album_create",
    ),
    path(
        "orators/<slug:slug>/albums/<slug:album_slug>/",
        views.orator_album_detail,
        name="orator_album_detail",
    ),
    path(
        "orators/<slug:slug>/albums/<slug:album_slug>/edit/",
        views.orator_album_edit,
        name="orator_album_edit",
    ),
    path(
        "orators/<slug:slug>/albums/<slug:album_slug>/delete/",
        views.orator_album_delete,
        name="orator_album_delete",
    ),
    path(
        "orators/<slug:slug>/albums/<slug:album_slug>/photos/",
        views.orator_album_photo_upload,
        name="orator_album_photo_upload",
    ),
    path(
        "orators/<slug:slug>/albums/<slug:album_slug>/photos/<int:photo_id>/delete/",
        views.orator_photo_delete,
        name="orator_photo_delete",
    ),
    path(
        "orators/<slug:slug>/albums/<slug:album_slug>/photos/<int:photo_id>/cover/",
        views.orator_photo_cover,
        name="orator_photo_cover",
    ),
    path(
        "orators/<slug:slug>/albums/<slug:album_slug>/photos/<int:photo_id>/caption/",
        views.orator_photo_caption,
        name="orator_photo_caption",
    ),
    path("<int:video_id>/delete/", views.delete_video, name="delete"),
    path("<int:video_id>/edit/", views.video_edit, name="edit"),
    path("<int:video_id>/vote/", views.video_vote, name="vote"),
    path("<int:video_id>/watch-later/", views.watch_later_toggle, name="watch_later"),
    path("<int:video_id>/comments/add/", views.comment_add, name="comment_add"),
    path(
        "<int:video_id>/subtitles/<str:language_code>.vtt",
        views.subtitle_file,
        name="subtitle_file",
    ),
    path(
        "<int:video_id>/subtitles/upload/",
        views.subtitle_upload,
        name="subtitle_upload",
    ),
    path(
        "<int:video_id>/subtitles/<str:language_code>/delete/",
        views.subtitle_delete,
        name="subtitle_delete",
    ),
    path(
        "<int:video_id>/subtitles/generate/",
        views.subtitles_generate,
        name="subtitles_generate",
    ),
    path(
        "<int:video_id>/subtitles/status/",
        views.subtitles_status,
        name="subtitles_status",
    ),
]
