from django import forms
from django.contrib import admin, messages
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse

from .bricklink_download import CatalogFileError, import_catalog
from .models import CatalogItem, Category, Color
from django.utils.translation import gettext


class MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    def __init__(self, *args, **kwargs):
        kwargs.setdefault("widget", MultipleFileInput())
        super().__init__(*args, **kwargs)

    def clean(self, data, initial=None):
        single = super().clean
        return [single(d, initial) for d in data] if isinstance(data, (list, tuple)) else [single(data, initial)]


class CatalogUploadForm(forms.Form):
    files = MultipleFileField(label="BrickLink catalogue files (XML, or a zip of them)")


@admin.register(CatalogItem)
class CatalogItemAdmin(admin.ModelAdmin):
    list_display = ("item_type", "number", "name", "category", "theme", "subtheme", "year_released", "weight_g",
                    "source")
    list_filter = ("item_type", "source")
    search_fields = ("number", "name", "ean", "theme", "subtheme")
    change_list_template = "admin/catalog/catalogitem/change_list.html"

    def get_urls(self):
        return [path("import-bricklink/", self.admin_site.admin_view(self.import_bricklink),
                     name="catalog_catalogitem_import_bricklink")] + super().get_urls()

    def import_bricklink(self, request):
        form = CatalogUploadForm(request.POST or None, request.FILES or None)
        report = None
        if request.method == "POST" and form.is_valid():
            try:
                report = import_catalog([(f.name, f.read()) for f in form.cleaned_data["files"]])
            except CatalogFileError as exc:
                form.add_error("files", str(exc))
            else:
                messages.success(request, gettext("BrickLink catalogue imported"))
        context = {**self.admin_site.each_context(request), "form": form, "report": report,
                   "title": "Import the BrickLink catalogue", "opts": self.model._meta}
        return TemplateResponse(request, "admin/catalog/catalogitem/import_bricklink.html", context)


admin.site.register(Color)
@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ("id", "name", "parent")
    search_fields = ("name",)
