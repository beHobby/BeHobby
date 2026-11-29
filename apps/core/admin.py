from django.contrib import admin

from .models import AuditLog, Country, FxRate, JobRun


@admin.register(JobRun)
class JobRunAdmin(admin.ModelAdmin):
    list_display = ["name", "started_at", "finished_at", "status"]
    list_filter = ["status", "name"]
    readonly_fields = ["name", "started_at", "finished_at", "status", "summary", "error"]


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
