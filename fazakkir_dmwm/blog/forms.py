"""Forms for writing, commenting, subscribing and managing the blog."""
from __future__ import annotations

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from . import storage
from .models import BlogSettings, Category, Post, PostComment, PostTranslation

LANGUAGE_CHOICES = list(settings.LANGUAGES)
MAX_BODY_CHARS = 100_000


def _honeypot() -> forms.CharField:
    """A field people never see; automated form fillers complete it."""
    return forms.CharField(
        required=False,
        label="",
        widget=forms.TextInput(attrs={"tabindex": "-1", "autocomplete": "off", "class": "bl-hp"}),
    )


class HoneypotMixin:
    def clean_website(self):
        if self.cleaned_data.get("website"):
            raise ValidationError(_("Your message could not be accepted."))
        return ""


def _style(form: forms.Form) -> None:
    for field in form.fields.values():
        if isinstance(field.widget, (forms.CheckboxInput, forms.FileInput)):
            continue
        field.widget.attrs.setdefault("class", "form-input")


class ArticleForm(HoneypotMixin, forms.ModelForm):
    """Writing an article. Visitors see the writing fields; staff also see the review fields."""

    cover = forms.FileField(
        required=False,
        label=_("Picture"),
        help_text=_("Optional. JPG, PNG, WebP or GIF, up to 5 MB."),
        widget=forms.FileInput(attrs={"accept": "image/*"}),
    )
    clear_cover = forms.BooleanField(required=False, label=_("Remove the picture"))
    website = _honeypot()

    class Meta:
        model = Post
        fields = [
            "title", "category", "language", "author_name", "excerpt", "body",
            "references", "tags", "status", "is_featured", "allow_comments",
            "published_at", "review_note",
        ]
        widgets = {
            "title": forms.TextInput(attrs={"maxlength": 200}),
            "author_name": forms.TextInput(attrs={"maxlength": 120}),
            "excerpt": forms.Textarea(attrs={"rows": 3}),
            "body": forms.Textarea(attrs={"rows": 20, "class": "form-input bl-editor"}),
            "references": forms.Textarea(attrs={"rows": 4}),
            "tags": forms.TextInput(),
            "review_note": forms.Textarea(attrs={"rows": 3}),
            "published_at": forms.DateTimeInput(
                attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"
            ),
        }

    REVIEW_FIELDS = ("status", "is_featured", "allow_comments", "published_at", "review_note")

    def __init__(self, *args, staff: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self.staff = staff
        self.cover_payload = None
        if not staff:
            for name in self.REVIEW_FIELDS:
                self.fields.pop(name, None)
            self.fields["author_name"].required = True
        self.fields["body"].required = True
        self.fields["category"].queryset = Category.objects.all()
        _style(self)

    def clean_body(self):
        body = (self.cleaned_data.get("body") or "").strip()
        if len(body) > MAX_BODY_CHARS:
            raise ValidationError(_("The article is too long (100,000 characters at most)."))
        return body

    def clean_cover(self):
        upload = self.cleaned_data.get("cover")
        self.cover_payload = storage.read_cover(upload) if upload else None
        return upload


class CommentForm(HoneypotMixin, forms.ModelForm):
    website = _honeypot()

    class Meta:
        model = PostComment
        fields = ["author_name", "body"]
        widgets = {
            "author_name": forms.TextInput(attrs={"maxlength": 80}),
            "body": forms.Textarea(attrs={"rows": 4, "maxlength": 1000}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _style(self)


class SubscribeForm(HoneypotMixin, forms.Form):
    email = forms.EmailField(max_length=254, widget=forms.EmailInput())
    language = forms.ChoiceField(choices=LANGUAGE_CHOICES, required=False)
    website = _honeypot()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _style(self)


class CategoryForm(forms.ModelForm):
    class Meta:
        model = Category
        fields = ["name", "icon", "description", "language", "position"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _style(self)


class BlogSettingsForm(forms.ModelForm):
    class Meta:
        model = BlogSettings
        fields = ["auto_translate", "accept_submissions", "allow_comments", "notify_subscribers"]


class TranslationForm(forms.ModelForm):
    class Meta:
        model = PostTranslation
        fields = ["title", "excerpt", "body"]
        widgets = {
            "excerpt": forms.Textarea(attrs={"rows": 3}),
            "body": forms.Textarea(attrs={"rows": 22, "class": "form-input bl-editor"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["title"].required = True
        self.fields["body"].required = True
        _style(self)
