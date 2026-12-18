"""Translate published blog articles and category names, in the foreground.

Missing and outdated translations are made. Translations written by hand are
kept unless --force is given.
"""
from django.core.management.base import BaseCommand

from blog import services, tasks
from blog.models import Category, Post


class Command(BaseCommand):
    help = "Translate published blog articles and category names into every site language."

    def add_arguments(self, parser):
        parser.add_argument("--slug", help="Only translate the article with this address.")
        parser.add_argument(
            "--force",
            action="store_true",
            help="Also replace translations that were written by hand.",
        )
        parser.add_argument(
            "--no-categories",
            action="store_true",
            help="Skip the category names.",
        )

    def handle(self, *args, **options):
        posts = Post.objects.filter(status=Post.STATUS_PUBLISHED)
        if options["slug"]:
            posts = posts.filter(slug=options["slug"])

        total = 0
        for post in posts:
            queued = services.queue_translations(post, force=options["force"])
            if not queued:
                continue
            self.stdout.write(f"{post.slug}: {', '.join(queued)}")
            tasks.run_translations(post.pk, queued)
            total += len(queued)

        if not options["no_categories"] and not options["slug"]:
            for category in Category.objects.all():
                tasks.run_category_names(category.pk)
                self.stdout.write(f"category {category.name}: done")

        self.stdout.write(self.style.SUCCESS(f"Finished {total} article translation(s)."))
