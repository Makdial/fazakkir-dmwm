from django.db import migrations

# The ten categories of the dmwmusa.com blog. Names are given in English and in
# the other site languages; the admin can edit them at any time.
CATEGORIES = [
    ("islamic-knowledge", "📚", "Islamic Knowledge", {
        "fr": "Connaissances islamiques", "ar": "المعرفة الإسلامية",
        "wo": "Xam-xam ci Islaam", "es": "Conocimiento islámico", "it": "Conoscenza islamica",
    }),
    ("quran-and-tafsir", "📖", "Quran and Tafsir", {
        "fr": "Coran et tafsir", "ar": "القرآن والتفسير",
        "wo": "Alxuraan ak Tafsiir", "es": "Corán y tafsir", "it": "Corano e tafsir",
    }),
    ("hadith-and-sunnah", "📜", "Hadith and Sunnah", {
        "fr": "Hadith et Sunna", "ar": "الحديث والسنة",
        "wo": "Hadiis ak Sunna", "es": "Hadiz y Sunna", "it": "Hadith e Sunna",
    }),
    ("islamic-history", "🕌", "Islamic History", {
        "fr": "Histoire islamique", "ar": "التاريخ الإسلامي",
        "wo": "Taarixu Islaam", "es": "Historia islámica", "it": "Storia islamica",
    }),
    ("spiritual-development", "🌱", "Spiritual Development", {
        "fr": "Développement spirituel", "ar": "التزكية والتربية الروحية",
        "wo": "Yokkute ruhaani", "es": "Desarrollo espiritual", "it": "Crescita spirituale",
    }),
    ("islamic-education", "🎓", "Islamic Education", {
        "fr": "Éducation islamique", "ar": "التربية الإسلامية",
        "wo": "Njàng bu Islaam", "es": "Educación islámica", "it": "Educazione islamica",
    }),
    ("family-and-society", "🏡", "Family and Society", {
        "fr": "Famille et société", "ar": "الأسرة والمجتمع",
        "wo": "Njaboot ak Gëmmiñ", "es": "Familia y sociedad", "it": "Famiglia e società",
    }),
    ("daily-reminders", "🔔", "Daily Reminders", {
        "fr": "Rappels quotidiens", "ar": "تذكيرات يومية",
        "wo": "Yëgle bés bu nekk", "es": "Recordatorios diarios", "it": "Promemoria quotidiani",
    }),
    ("scholars-and-personalities", "👳", "Scholars and Islamic Personalities", {
        "fr": "Savants et personnalités islamiques", "ar": "العلماء والشخصيات الإسلامية",
        "wo": "Xam-xamkat ak Serin-ñi", "es": "Eruditos y personalidades islámicas",
        "it": "Studiosi e personalità islamiche",
    }),
    ("questions-and-answers", "❓", "Questions and Answers", {
        "fr": "Questions et réponses", "ar": "أسئلة وأجوبة",
        "wo": "Laaj ak Tontu", "es": "Preguntas y respuestas", "it": "Domande e risposte",
    }),
]


def seed_categories(apps, schema_editor):
    Category = apps.get_model("blog", "Category")
    if Category.objects.exists():
        return
    for position, (slug, icon, name, names) in enumerate(CATEGORIES):
        Category.objects.create(
            slug=slug,
            icon=icon,
            name=name,
            language="en",
            names=names,
            position=position,
        )


def remove_categories(apps, schema_editor):
    Category = apps.get_model("blog", "Category")
    Category.objects.filter(slug__in=[slug for slug, *_rest in CATEGORIES]).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("blog", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(seed_categories, remove_categories),
    ]
