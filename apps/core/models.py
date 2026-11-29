from django.conf import settings
from django.db import models


def money_field(**kwargs):
    """Money amount with 4 decimals, so per-unit part prices (EUR 0.0123) keep their precision."""
    kwargs.setdefault("max_digits", 14)
    kwargs.setdefault("decimal_places", 4)
    return models.DecimalField(**kwargs)


class TimeStamped(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class Country(models.Model):
    """VAT settings per country. EU membership and the standard rate drive VAT treatment."""

    code = models.CharField(max_length=2, primary_key=True)  # ISO 3166-1 alpha-2
    name = models.CharField(max_length=100)
    is_eu = models.BooleanField(default=False)
    standard_vat_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    # Postal-code prefixes that sit outside the EU VAT area (e.g. FR overseas departments 971-976).
    vat_excluded_postcode_prefixes = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["name"]
        verbose_name_plural = "countries"

    def __str__(self):
        return f"{self.name} ({self.code})"

    def in_eu_vat_area(self, postal_code: str = "") -> bool:
        if not self.is_eu:
            return False
        code = (postal_code or "").replace(" ", "")
        return not any(code.startswith(p) for p in self.vat_excluded_postcode_prefixes)


class FxRate(models.Model):
    """Daily exchange rates (ECB). Stored forever so a past order always converts the same way."""

    date = models.DateField()
    currency = models.CharField(max_length=3)
    rate_to_eur = models.DecimalField(
        max_digits=18, decimal_places=8, help_text="Amount in EUR for 1 unit of the currency."
    )
    source = models.CharField(max_length=20, default="ecb")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["date", "currency"], name="fx_rate_unique_date_currency")
        ]
        ordering = ["-date", "currency"]

    def __str__(self):
        return f"{self.date} {self.currency}={self.rate_to_eur} EUR"


class JobRun(models.Model):
    """Every background job (sync, import, repricing, catalogue refresh) writes one row."""

    class Status(models.TextChoices):
        RUNNING = "running"
        OK = "ok"
        FAILED = "failed"

    name = models.CharField(max_length=100)
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.RUNNING)
    summary = models.JSONField(default=dict, blank=True)
    error = models.TextField(blank=True)

    class Meta:
        ordering = ["-started_at"]

    def __str__(self):
        return f"{self.name} {self.started_at:%Y-%m-%d %H:%M} {self.status}"


class AuditLog(models.Model):
    """Who changed what and why. Written for every manual change to stock, price, cost, purchase or order."""

    at = models.DateTimeField(auto_now_add=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL
    )
    actor = models.CharField(max_length=50, default="user", help_text="user, system or api_key:<name>")
    action = models.CharField(max_length=50)
    object_type = models.CharField(max_length=50)
    object_id = models.CharField(max_length=50)
    before = models.JSONField(null=True, blank=True)
    after = models.JSONField(null=True, blank=True)
    reason = models.TextField(blank=True)

    class Meta:
        ordering = ["-at"]
        indexes = [models.Index(fields=["object_type", "object_id"])]
