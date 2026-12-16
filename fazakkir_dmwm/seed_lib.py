import os
import sys

sys.path.insert(
    0, r"C:\Users\makhf\OneDrive\Desktop\fazakkir\fazakkir\fazakkir_dmwm"
)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "fazakkir_dmwm.settings")
import django

django.setup()
from django.contrib.auth.models import User

from library.models import Book, Category

user, _ = User.objects.get_or_create(username="libshot")
Book.objects.filter(uploader=user).delete()
cat, _ = Category.objects.get_or_create(name="Tijaniyya")
Book.objects.create(
    uploader=user,
    title="Featured Book of Patience and Gratitude",
    author="A. Scholar",
    description="A featured description that helps visitors decide what to read next.",
    category=cat,
    language="fr",
    page_count=210,
    views=45,
    rating_sum=9,
    rating_count=2,
    is_featured=True,
    cover_url="/static/img/dmwm-logo-usa.jpg",
)
Book.objects.create(
    uploader=user,
    title="Plain Book Without Cover",
    author="B. Writer",
    description="Short plain description.",
    category=cat,
    language="ar",
    page_count=96,
    views=12,
)
Book.objects.create(
    uploader=user,
    title="Third Book About the Path",
    author="C. Author",
    cover_url="/static/img/dmwm-logo-usa.jpg",
    language="en",
    page_count=320,
    views=900,
    rating_sum=19,
    rating_count=4,
)
print("seeded books")
