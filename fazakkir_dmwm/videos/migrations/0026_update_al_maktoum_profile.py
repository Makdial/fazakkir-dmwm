from django.db import migrations


# Serigne Cheikh Ahmad Tidiane Sy Al Maktoum's profile no longer presents him
# as "5e Khalife général de la confrérie Tidiane (2012–2017)"; he is now
# described as the grandfather of all the Moustarchidina and Moustarchidaty.
NEW_TAGLINE = "Grand-père de tous les Moustarchidina et Moustarchidaty"
OLD_TAGLINE = "5e Khalife général de la confrérie Tidiane (2012–2017)"

NEW_SUMMARY = (
    "Grand-père de tous les Moustarchidina et Moustarchidaty, "
    "intellectuel surnommé le « marabout intellectuel », fils de "
    "Serigne Babacar Sy et petit-fils d'El Hadji Malick Sy, "
    "fondateur de Tivaouane."
)
OLD_SUMMARY = (
    "Khalife général de la confrérie Tidiane du Sénégal, intellectuel "
    "surnommé le « marabout intellectuel », fils de Serigne Babacar Sy "
    "et petit-fils d'El Hadji Malick Sy, fondateur de Tivaouane."
)

NEW_BIOGRAPHY = (
    "Né le 29 décembre 1925 à Saint-Louis du Sénégal, Serigne Cheikh "
    "Ahmed Tidiane Sy Al Maktoum est le fils de Serigne Babacar Sy et "
    "de Sokhna Astou Kane, et le petit-fils d'El Hadji Malick Sy, qui "
    "fit de Tivaouane le cœur de la Tijaniyya au Sénégal. Il porte le "
    "nom du fondateur de la voie Tidiane, Sidi Ahmed Tidiane.\n\n"
    "Homme de savoir et d'action, il a été surnommé le « marabout "
    "intellectuel du Sénégal ». Au début des années 1960, il a servi "
    "son pays comme ambassadeur du Sénégal en Égypte, tout en "
    "poursuivant son engagement de prédicateur, d'enseignant et "
    "d'homme d'affaires.\n\n"
    "Grand-père de tous les Moustarchidina et Moustarchidaty, il "
    "œuvre à l'unité des disciples et au rayonnement spirituel de "
    "la voie, prônant la fidélité aux enseignements du Prophète ﷺ "
    "et l'éducation des jeunes.\n\n"
    "Il s'éteint le 15 mars 2017 et transmet le flambeau à Serigne "
    "Abdoul Aziz Sy Al Amine. Son héritage spirituel et intellectuel "
    "continue de nourrir les disciples tidianes au Sénégal et dans "
    "le monde."
)
OLD_BIOGRAPHY = (
    "Né le 29 décembre 1925 à Saint-Louis du Sénégal, Serigne Cheikh "
    "Ahmed Tidiane Sy Al Maktoum est le fils de Serigne Babacar Sy et "
    "de Sokhna Astou Kane, et le petit-fils d'El Hadji Malick Sy, qui "
    "fit de Tivaouane le cœur de la Tijaniyya au Sénégal. Il porte le "
    "nom du fondateur de la voie Tidiane, Sidi Ahmed Tidiane.\n\n"
    "Homme de savoir et d'action, il a été surnommé le « marabout "
    "intellectuel du Sénégal ». Au début des années 1960, il a servi "
    "son pays comme ambassadeur du Sénégal en Égypte, tout en "
    "poursuivant son engagement de prédicateur, d'enseignant et "
    "d'homme d'affaires.\n\n"
    "En 2012, après son frère Serigne Mansour Sy, il devient le 5e "
    "Khalife général de la confrérie Tidiane. Il œuvre à l'unité des "
    "disciples et au rayonnement spirituel de la voie, prônant la "
    "fidélité aux enseignements du Prophète ﷺ et l'éducation des jeunes.\n\n"
    "Il s'éteint le 15 mars 2017 et transmet le flambeau à Serigne "
    "Abdoul Aziz Sy Al Amine. Son héritage spirituel et intellectuel "
    "continue de nourrir les disciples tidianes au Sénégal et dans "
    "le monde."
)

NEW_ACHIEVEMENTS = [
    "Grand-père de tous les Moustarchidina et Moustarchidaty",
    "Ambassadeur du Sénégal en Égypte au début des années 1960",
    "Cofondateur du Parti de la Solidarité Sénégalaise (PSS)",
    "Surnommé le « marabout intellectuel du Sénégal »",
    "Apôtre de l'unité de la confrérie et du rayonnement de la Tijaniyya",
    "Héritage transmis en 2017 à Serigne Abdoul Aziz Sy Al Amine",
]
OLD_ACHIEVEMENTS = [
    "5e Khalife général de la confrérie Tidiane du Sénégal (2012–2017)",
    "Ambassadeur du Sénégal en Égypte au début des années 1960",
    "Cofondateur du Parti de la Solidarité Sénégalaise (PSS)",
    "Surnommé le « marabout intellectuel du Sénégal »",
    "Apôtre de l'unité de la confrérie et du rayonnement de la Tijaniyya",
    "Héritage transmis en 2017 à Serigne Abdoul Aziz Sy Al Amine",
]

# The same mention also appeared in Serigne Cheikh Ahmad Tidiane Sy
# Capitaine's biography; drop it there too.
OLD_CAPITAINE_MENTION = (
    "Serigne Cheikh Ahmed Tidiane Sy Al Maktoum, 5e Khalife général des Tidianes."
)
NEW_CAPITAINE_MENTION = "Serigne Cheikh Ahmed Tidiane Sy Al Maktoum."


def _update_al_maktoum_profile(apps, tagline, summary, biography, achievements):
    Orator = apps.get_model("videos", "Orator")
    Orator.objects.filter(slug="sy-al-maktoum").update(
        tagline=tagline,
        summary=summary,
        biography=biography,
        achievements=achievements,
    )


def _update_capitaine_biography(apps, old, new):
    Orator = apps.get_model("videos", "Orator")
    capitaine = Orator.objects.filter(slug="sy-capitaine").first()
    if capitaine is not None and old in capitaine.biography:
        capitaine.biography = capitaine.biography.replace(old, new)
        capitaine.save(update_fields=["biography"])


def update_profile(apps, schema_editor):
    _update_al_maktoum_profile(
        apps, NEW_TAGLINE, NEW_SUMMARY, NEW_BIOGRAPHY, NEW_ACHIEVEMENTS
    )
    _update_capitaine_biography(
        apps, OLD_CAPITAINE_MENTION, NEW_CAPITAINE_MENTION
    )


def restore_profile(apps, schema_editor):
    _update_al_maktoum_profile(
        apps, OLD_TAGLINE, OLD_SUMMARY, OLD_BIOGRAPHY, OLD_ACHIEVEMENTS
    )
    _update_capitaine_biography(
        apps, NEW_CAPITAINE_MENTION, OLD_CAPITAINE_MENTION
    )


class Migration(migrations.Migration):
    dependencies = [
        ("videos", "0025_seed_orators"),
    ]

    operations = [
        migrations.RunPython(update_profile, restore_profile),
    ]
