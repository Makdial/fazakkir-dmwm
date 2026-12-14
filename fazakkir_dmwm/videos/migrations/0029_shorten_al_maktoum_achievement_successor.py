from django.db import migrations


# The achievement line naming Serigne Cheikh Ahmad Tidiane Sy Al Maktoum's
# successor now ends at "Serigne Mouhamadou Moustapha Sy" (without the
# "Al Maktoum" suffix). Only the achievements change; the biography's
# closing sentence keeps the full name.
OLD_ACHIEVEMENT_SUCCESSOR = "Serigne Mouhamadou Moustapha Sy Al Maktoum"
NEW_ACHIEVEMENT_SUCCESSOR = "Serigne Mouhamadou Moustapha Sy"


def _rename_achievement_successor(apps, old, new):
    Orator = apps.get_model("videos", "Orator")
    orator = Orator.objects.filter(slug="sy-al-maktoum").first()
    if orator is None:
        return
    achievements = [
        (achievement or "").replace(old, new)
        for achievement in (orator.achievements or [])
    ]
    orator.achievements = achievements
    orator.save(update_fields=["achievements"])


def shorten_successor(apps, schema_editor):
    _rename_achievement_successor(
        apps, OLD_ACHIEVEMENT_SUCCESSOR, NEW_ACHIEVEMENT_SUCCESSOR
    )


def restore_successor(apps, schema_editor):
    _rename_achievement_successor(
        apps, NEW_ACHIEVEMENT_SUCCESSOR, OLD_ACHIEVEMENT_SUCCESSOR
    )


class Migration(migrations.Migration):
    dependencies = [
        ("videos", "0028_update_al_maktoum_successor"),
    ]

    operations = [
        migrations.RunPython(shorten_successor, restore_successor),
    ]
