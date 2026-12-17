from django.apps import AppConfig
import os
import sys


class MessagingConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "messaging"

    def ready(self):
        # Delete expired private messages automatically on the web process.
        # Gated so tests, migrations, shells and one-off commands are not affected.
        if os.environ.get("AUTO_PURGE_MESSAGES", "1") == "0":
            return
        argv = " ".join(sys.argv).lower()
        skip = (
            "test" in argv
            or "migrate" in argv
            or "makemigrations" in argv
            or "collectstatic" in argv
            or "shell" in argv
            or "createsuperuser" in argv
            or " check" in argv
            or argv.endswith(" check")
            or "purgemessages" in argv
            or "compiletranslations" in argv
        )
        if skip:
            return
        from . import retention

        retention.start_scheduler()
