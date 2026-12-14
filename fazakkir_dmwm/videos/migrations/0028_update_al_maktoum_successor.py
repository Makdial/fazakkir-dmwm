from django.db import migrations


# Serigne Cheikh Ahmad Tidiane Sy Al Maktoum's biography closed with the
# flambeau passing to Serigne Abdoul Aziz Sy Al Amine in 2017. The successor
# is now named as Serigne Mouhamadou Moustapha Sy Al Maktoum, in the closing
# sentence of the biography and in the matching achievement line.
OLD_SUCCESSOR = "Serigne Abdoul Aziz Sy Al Amine"
NEW_SUCCESSOR = "Serigne Mouhamadou Moustapha Sy Al Maktoum"


def _rename_successor(apps, old, new):
    Orator = apps.get_model("videos", "Orator")
    orator = Orator.objects.filter(slug="sy-al-maktoum").first()
    if orator is None:
        return
    biography = (orator.biography or "").replace(old, new)
    achievements = [
        (achievement or "").replace(old, new)
        for achievement in (orator.achievements or [])
    ]
    orator.biography = biography
    orator.achievements = achievements
    orator.save(update_fields=["biography", "achievements"])


def update_successor(apps, schema_editor):
    _rename_successor(apps, OLD_SUCCESSOR, NEW_SUCCESSOR)


def restore_successor(apps, schema_editor):
    _rename_successor(apps, NEW_SUCCESSOR, OLD_SUCCESSOR)


class Migration(migrations.Migration):
    dependencies = [
        ("videos", "0027_orator_albums"),
    ]

    operations = [
        migrations.RunPython(update_successor, restore_successor),
    ]
