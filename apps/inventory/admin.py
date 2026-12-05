import logging
import subprocess
import sys
import tempfile
from pathlib import Path

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.template.response import TemplateResponse
from django.urls import path

from apps.bricqer.importer import ImportFormatError, import_export
from apps.channels.models import Channel

from .models import Location, Lot, StockBatch, StockMovement

logger = logging.getLogger(__name__)


class StockBatchInline(admin.TabularInline):
    model = StockBatch
    extra = 0
    fields = ("received_at", "quantity_received", "quantity_remaining", "unit_cost", "purchase_line")
    readonly_fields = fields


@admin.register(Lot)
class LotAdmin(admin.ModelAdmin):
    list_display = ("item", "color", "condition", "completeness", "price", "managed_by", "status")
    list_filter = ("item__item_type", "condition", "managed_by", "status")
    search_fields = ("item__number", "item__name")
    inlines = [StockBatchInline]
    raw_id_fields = ("item",)

    def get_urls(self):
        return [path("import-bricqer/", self.admin_site.admin_view(self.import_bricqer),
                     name="inventory_lot_import_bricqer")] + super().get_urls()

    def import_bricqer(self, request):
        form = BricqerUploadForm(request.POST or None, request.FILES or None)
        report, compares = None, []
        if request.method == "POST" and form.is_valid():
            with tempfile.NamedTemporaryFile(suffix=".csv") as tmp:
                for chunk in form.cleaned_data["file"].chunks():
                    tmp.write(chunk)
                tmp.flush()
                try:
                    report = import_export(Path(tmp.name), refresh=True, force=form.cleaned_data["partial_ok"])
                except (ImportFormatError, ValueError, KeyError) as exc:
                    form.add_error("file", str(exc))
                except Exception as exc:  # show it on the page; nothing was changed (one transaction)
                    logger.exception("Bricqer import failed")
                    form.add_error("file", f"Import stopped, nothing was changed: {type(exc).__name__}: {exc}")
            if report is not None:
                messages.success(request, "Bricqer export imported")
                if form.cleaned_data["compare"]:
                    compares = start_shadow_compares()
        context = {**self.admin_site.each_context(request), "form": form, "report": report, "compares": compares,
                   "title": "Import a Bricqer export", "opts": self.model._meta}
        return TemplateResponse(request, "admin/inventory/lot/import_bricqer.html", context)


class BricqerUploadForm(forms.Form):
    file = forms.FileField(label="Bricqer export (CSV)")
    compare = forms.BooleanField(required=False, initial=True,
                                 label="Then compare with every platform (in the background)")
    partial_ok = forms.BooleanField(required=False, label="Partial file is OK (don't stop at 20% emptied)")


def start_shadow_compares() -> list[str]:
    """Run shadow_compare for every channel that isn't paused in its own process, so the page doesn't wait for the platforms."""
    from apps.channels.status import HIDDEN_KINDS

    names = list(Channel.objects.exclude(mode=Channel.Mode.PAUSED).exclude(kind__in=HIDDEN_KINDS).order_by("name")
                 .values_list("name", flat=True))
    for name in names:
        subprocess.Popen([sys.executable, str(Path(settings.BASE_DIR) / "manage.py"), "shadow_compare", name],
                         cwd=settings.BASE_DIR, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    return names


@admin.register(StockMovement)
class StockMovementAdmin(admin.ModelAdmin):
    list_display = ("at", "lot", "kind", "quantity", "unit_cost", "reference")
    list_filter = ("kind",)
    raw_id_fields = ("lot", "batch")


admin.site.register(Location)
