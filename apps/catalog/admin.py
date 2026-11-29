from django.contrib import admin

from .models import CatalogItem, Category, Color


@admin.register(CatalogItem)
class CatalogItemAdmin(admin.ModelAdmin):
    list_display = ("item_type", "number", "name", "category", "source")
    list_filter = ("item_type", "source")
    search_fields = ("number", "name", "ean")


admin.site.register(Color)
admin.site.register(Category)
