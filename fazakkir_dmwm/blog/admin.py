from django.contrib import admin

from . import services
from .models import (
    BlogSettings,
    Category,
    Post,
    PostComment,
    PostTranslation,
    PostView,
    Subscriber,
)


class PostTranslationInline(admin.TabularInline):
    model = PostTranslation
    extra = 0
    can_delete = False
    fields = ("language", "status", "is_manual", "provider", "translated_at", "error")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False


class PostViewInline(admin.TabularInline):
    model = PostView
    extra = 0
    can_delete = False
    fields = ("day", "language", "views")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Post)
class PostAdmin(admin.ModelAdmin):
    list_display = ("title", "status", "language", "category", "author_name", "is_featured", "views", "published_at")
    list_filter = ("status", "language", "is_featured", "category")
    search_fields = ("title", "excerpt", "body", "tags", "author_name")
    readonly_fields = ("slug", "views", "source_hash", "cover_key", "created_at", "updated_at")
    date_hierarchy = "published_at"
    inlines = [PostTranslationInline, PostViewInline]
    actions = ["publish", "archive", "feature", "unfeature", "translate"]

    def save_model(self, request, obj, form, change):
        previous = Post.objects.filter(pk=obj.pk).values_list("status", flat=True).first() if change else None
        super().save_model(request, obj, form, change)
        services.after_post_saved(
            obj,
            newly_published=previous != Post.STATUS_PUBLISHED and obj.status == Post.STATUS_PUBLISHED,
            base_url=request.build_absolute_uri("/"),
        )

    @admin.action(description="Publish selected articles")
    def publish(self, request, queryset):
        for post in queryset:
            previous = post.status
            post.status = Post.STATUS_PUBLISHED
            post.save()
            services.after_post_saved(
                post,
                newly_published=previous != Post.STATUS_PUBLISHED,
                base_url=request.build_absolute_uri("/"),
            )

    @admin.action(description="Archive selected articles")
    def archive(self, request, queryset):
        for post in queryset:
            post.status = Post.STATUS_ARCHIVED
            post.save()

    @admin.action(description="Feature selected articles")
    def feature(self, request, queryset):
        queryset.update(is_featured=True)

    @admin.action(description="Remove selected articles from featured")
    def unfeature(self, request, queryset):
        queryset.update(is_featured=False)

    @admin.action(description="Translate selected articles now")
    def translate(self, request, queryset):
        for post in queryset:
            services.schedule_translations(post)


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "icon", "language", "position", "slug")
    list_editable = ("position",)
    search_fields = ("name", "description")
    readonly_fields = ("slug", "names")

    def save_model(self, request, obj, form, change):
        previous = Category.objects.filter(pk=obj.pk).values_list("name", flat=True).first() if change else None
        super().save_model(request, obj, form, change)
        if obj.name != previous:
            services.schedule_category_names(obj)


@admin.register(PostComment)
class PostCommentAdmin(admin.ModelAdmin):
    list_display = ("author_name", "post", "is_approved", "created_at")
    list_filter = ("is_approved",)
    search_fields = ("author_name", "body", "post__title")
    actions = ["approve", "hide"]

    @admin.action(description="Approve selected comments")
    def approve(self, request, queryset):
        queryset.update(is_approved=True)

    @admin.action(description="Hide selected comments")
    def hide(self, request, queryset):
        queryset.update(is_approved=False)


@admin.register(Subscriber)
class SubscriberAdmin(admin.ModelAdmin):
    list_display = ("email", "language", "is_active", "created_at")
    list_filter = ("is_active", "language")
    search_fields = ("email",)
    actions = ["activate", "deactivate"]

    @admin.action(description="Activate selected subscribers")
    def activate(self, request, queryset):
        queryset.update(is_active=True)

    @admin.action(description="Deactivate selected subscribers")
    def deactivate(self, request, queryset):
        queryset.update(is_active=False)


@admin.register(BlogSettings)
class BlogSettingsAdmin(admin.ModelAdmin):
    list_display = ("auto_translate", "accept_submissions", "allow_comments", "notify_subscribers", "updated_at")

    def has_add_permission(self, request):
        return not BlogSettings.objects.exists()


@admin.register(PostView)
class PostViewAdmin(admin.ModelAdmin):
    list_display = ("post", "day", "language", "views")
    list_filter = ("language", "day")
    search_fields = ("post__title",)
    readonly_fields = ("post", "day", "language", "views")

    def has_add_permission(self, request):
        return False
