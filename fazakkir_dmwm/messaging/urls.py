from django.urls import path

from . import views

app_name = "messaging"

urlpatterns = [
    path("", views.inbox, name="inbox"),
    path("administrators/", views.open_administrators, name="administrators"),
    path("start/", views.start, name="start"),
    path("notifications/", views.notifications, name="notifications"),
    path("updates/", views.list_updates, name="list_updates"),
    path("videos/", views.video_search, name="video_search"),
    path("audio/<int:message_id>/", views.message_audio, name="audio"),
    path("<int:conversation_id>/", views.thread, name="thread"),
    path("<int:conversation_id>/send/", views.send, name="send"),
    path("<int:conversation_id>/updates/", views.updates, name="updates"),
]
