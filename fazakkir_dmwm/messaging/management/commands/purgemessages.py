"""Delete private messages older than the retention period.

The web process already sweeps expired messages hourly; this command does the
same on demand and is handy for an external cron job on hosts that sleep::

    python manage.py purgemessages
"""
from django.core.management.base import BaseCommand

from messaging import retention
from messaging.models import Message


class Command(BaseCommand):
    help = "Delete private messages older than the retention period (7 days by default)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--days",
            type=int,
            default=None,
            help="Delete messages older than this many days (default: MESSAGE_RETENTION_DAYS).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Count the messages that would be deleted without deleting anything.",
        )

    def handle(self, *args, **options):
        days = options["days"]
        if days is None:
            days = retention.retention_days()
        if days <= 0:
            self.stdout.write("Message retention is disabled (days <= 0).")
            return
        if options["dry_run"]:
            cutoff = retention.cutoff_for(days=days)
            count = Message.objects.filter(created_at__lt=cutoff).count()
            self.stdout.write(
                f"{count} message(s) older than {days} day(s) would be deleted."
            )
            return
        deleted = retention.purge_old_messages(days=days)
        self.stdout.write(
            self.style.SUCCESS(f"Deleted {deleted} message(s) older than {days} day(s).")
        )
