import csv

from django.contrib import admin
from django.http import HttpResponse

from .models import AiUsage, AuditLog, Country, FxRate, JobRun


DIFFERENCE_KINDS = {
    "quantity_differences": "Quantity differs",
    "price_differences": "Price differs",
    "only_on_platform": "Only on the platform",
    "only_in_our_stock": "Only in our stock",
    "unmapped_items": "Item not mapped yet",
    "ambiguous": "Several lots fit",
}
DIFFERENCE_COLUMNS = ["channel", "difference", "item", "color_id", "condition", "completeness", "lot_id", "external_id",
                      "our_quantity", "remote_quantity", "base_price", "our_price", "remote_price", "sku"]


@admin.action(description="Download the differences as a spreadsheet (CSV)")
def download_differences(modeladmin, request, queryset):
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="shadow-differences.csv"'
    response.write("\ufeff")  # so Excel opens it as UTF-8
    writer = csv.DictWriter(response, fieldnames=DIFFERENCE_COLUMNS, extrasaction="ignore", delimiter=";")
    writer.writeheader()
    for job in queryset.filter(name__startswith="shadow_compare:"):
        examples = (job.summary or {}).get("examples", {})
        for kind, label in DIFFERENCE_KINDS.items():
            for row in examples.get(kind, []):
                writer.writerow({**row, "channel": job.summary.get("channel", ""), "difference": label})
    return response


@admin.action(description="Mark as stopped (a run that stays 'running' after its process ended)")
def mark_stopped(modeladmin, request, queryset):
    from django.utils import timezone
    n = queryset.filter(status=JobRun.Status.RUNNING).update(
        status=JobRun.Status.FAILED, finished_at=timezone.now(), error="Marked as stopped by hand")
    modeladmin.message_user(request, f"{n} run(s) marked as stopped.")


@admin.register(JobRun)
class JobRunAdmin(admin.ModelAdmin):
    list_display = ["name", "started_at", "finished_at", "status"]
    list_filter = ["status", "name"]
    readonly_fields = ["name", "started_at", "finished_at", "status", "summary", "error"]
    actions = [download_differences, mark_stopped]


@admin.register(FxRate)
class FxRateAdmin(admin.ModelAdmin):
    list_display = ["date", "currency", "rate_to_eur", "source"]
    list_filter = ["currency"]


@admin.register(Country)
class CountryAdmin(admin.ModelAdmin):
    list_display = ["code", "name", "is_eu", "standard_vat_rate"]


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ["at", "actor", "action", "object_type", "object_id"]


@admin.register(AiUsage)
class AiUsageAdmin(admin.ModelAdmin):
    list_display = ("at", "shop", "feature", "model", "input_tokens", "output_tokens", "cost_usd", "cost_eur", "ok",
                    "purchase", "note")
    list_filter = ("feature", "ok", "model", "shop")
    date_hierarchy = "at"
    readonly_fields = [f.name for f in AiUsage._meta.fields]
