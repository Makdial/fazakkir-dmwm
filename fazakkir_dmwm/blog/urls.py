from django.urls import path

from . import manage_views as manage
from . import views

app_name = "blog"

urlpatterns = [
    path("", views.index, name="index"),
    path("article/<slug:slug>/", views.article, name="article"),
    path("article/<slug:slug>/comment/", views.add_comment, name="comment"),
    path("category/<slug:slug>/", views.category, name="category"),
    path("category/<slug:slug>/feed/", views.category_feed, name="category_feed"),
    path("author/<str:username>/", views.author, name="author"),
    path("write/", views.write, name="write"),
    path("my-articles/", views.my_articles, name="my_articles"),
    path("my-articles/<int:pk>/edit/", views.edit_own, name="edit_own"),
    path("subscribe/", views.subscribe, name="subscribe"),
    path("unsubscribe/<str:token>/", views.unsubscribe, name="unsubscribe"),
    path("feed/", views.feed, name="feed"),
    path("media/<path:key>", views.media, name="media"),
    path("manage/", manage.home, name="manage_home"),
    path("manage/translate-all/", manage.translate_all, name="manage_translate_all"),
    path("manage/posts/", manage.posts, name="manage_posts"),
    path("manage/posts/new/", manage.post_form, name="manage_post_new"),
    path("manage/posts/bulk/", manage.posts_bulk, name="manage_posts_bulk"),
    path("manage/posts/<int:pk>/", manage.post_form, name="manage_post_edit"),
    path("manage/posts/<int:pk>/<str:action>/", manage.post_action, name="manage_post_action"),
    path(
        "manage/posts/<int:pk>/translations/<str:language>/",
        manage.post_translation,
        name="manage_translation",
    ),
    path("manage/comments/", manage.comments, name="manage_comments"),
    path("manage/comments/<int:pk>/<str:action>/", manage.comment_action, name="manage_comment_action"),
    path("manage/categories/", manage.categories, name="manage_categories"),
    path("manage/categories/new/", manage.category_form, name="manage_category_new"),
    path("manage/categories/<int:pk>/", manage.category_form, name="manage_category_edit"),
    path("manage/categories/<int:pk>/delete/", manage.category_delete, name="manage_category_delete"),
    path("manage/subscribers/", manage.subscribers, name="manage_subscribers"),
    path("manage/subscribers/<int:pk>/delete/", manage.subscriber_delete, name="manage_subscriber_delete"),
    path("manage/settings/", manage.settings_view, name="manage_settings"),
]
