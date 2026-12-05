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
    vat_rate = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True,
                                   help_text="VAT % BeSync charges buyers here (Settings › VAT); empty = the shop's own")
    margin_scheme = models.BooleanField(default=False, help_text="Used goods sold here under the VAT margin scheme")
    label_name = models.CharField(max_length=100, blank=True,
                                  help_text="Country name printed on address labels, e.g. Deutschland")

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


class ShopProfile(TimeStamped):
    """The shop using BeSync: its name and logo, shown on the home page. One row; the shop edits it in
    Settings > My shop. The logo is kept in the database (small, resized on upload), so it needs no file storage."""

    name = models.CharField(max_length=100, blank=True, help_text="The name buyers know, e.g. BeHobby")
    legal_name = models.CharField(max_length=150, blank=True, help_text="Company or owner name for invoices")
    street = models.CharField(max_length=150, blank=True)
    postcode = models.CharField(max_length=20, blank=True)
    city = models.CharField(max_length=100, blank=True)
    country = models.CharField(max_length=2, blank=True, default="BE", help_text="ISO code, e.g. BE")
    vat_number = models.CharField(max_length=30, blank=True)
    company_number = models.CharField(max_length=30, blank=True, help_text="e.g. the KBO/BCE number")
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=40, blank=True)
    website = models.URLField(blank=True)
    iban = models.CharField(max_length=40, blank=True, help_text="For bank transfers on invoices")
    oss_registered = models.BooleanField(
        default=False, help_text="Registered for the EU One-Stop Shop: EU consumers pay their own country's VAT")
    logo = models.BinaryField(null=True, blank=True, editable=False)
    logo_type = models.CharField(max_length=30, blank=True)

    MAX_UPLOAD = 2 * 1024 * 1024
    MAX_SIZE = (800, 300)  # px, the logo is shown at most 400 x 150

    @classmethod
    def current(cls) -> "ShopProfile":
        return cls.objects.order_by("pk").first() or cls.objects.create()

    def set_logo(self, upload) -> None:
        """Check and shrink an uploaded image (PNG, JPEG, WebP or GIF); raises ValueError with a readable reason."""
        import io

        from PIL import Image, UnidentifiedImageError

        if upload.size > self.MAX_UPLOAD:
            raise ValueError("The logo is too big: 2 MB at most.")
        try:
            img = Image.open(upload)
            img.verify()
            upload.seek(0)
            img = Image.open(upload)
        except (UnidentifiedImageError, OSError):
            raise ValueError("That file is not an image BeSync can read: use PNG, JPEG, WebP or GIF.")
        if img.format not in ("PNG", "JPEG", "WEBP", "GIF"):
            raise ValueError("Use a PNG, JPEG, WebP or GIF image.")
        img = img.convert("RGBA")
        img.thumbnail(self.MAX_SIZE)
        out = io.BytesIO()
        img.save(out, "PNG", optimize=True)
        self.logo, self.logo_type = out.getvalue(), "image/png"

    DETAILS = ["name", "legal_name", "street", "postcode", "city", "country", "vat_number", "company_number",
               "email", "phone", "website", "iban"]

    def address_lines(self) -> list[str]:
        return [x for x in (self.legal_name or self.name, self.street,
                            " ".join(x for x in (self.postcode, self.city) if x), self.country) if x]

    def clear_logo(self) -> None:
        self.logo, self.logo_type = None, ""


class HealthPoll(models.Model):
    """BeSync's own health as an outside monitor (HetrixTools) saw it, read every 5 minutes. Kept a year."""

    at = models.DateTimeField(auto_now_add=True, db_index=True)
    source = models.CharField(max_length=20, default="hetrixtools")
    ok = models.BooleanField(null=True, help_text="Up according to the monitor; null = the monitor could not be read")
    status = models.CharField(max_length=40, blank=True, help_text="The monitor's own word, e.g. online / offline")
    uptime = models.FloatField(null=True, blank=True, help_text="Uptime % the monitor reports")
    ms = models.PositiveIntegerField(null=True, blank=True, help_text="Response time the monitor reports")
    error = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ["-at"]


class Incident(models.Model):
    """A note about BeSync itself that every shop sees on Status › BeSync and as a banner on the home page:
    an outage being worked on, or planned maintenance."""

    class Kind(models.TextChoices):
        INCIDENT = "incident", "Incident"
        MAINTENANCE = "maintenance", "Planned maintenance"

    class State(models.TextChoices):
        INVESTIGATING = "investigating", "Investigating"
        FIXING = "fixing", "Fix in progress"
        MONITORING = "monitoring", "Fixed, watching"
        RESOLVED = "resolved", "Resolved"
        PLANNED = "planned", "Planned"

    kind = models.CharField(max_length=12, choices=Kind.choices, default=Kind.INCIDENT)
    state = models.CharField(max_length=14, choices=State.choices, default=State.INVESTIGATING)
    title = models.CharField(max_length=200)
    text = models.TextField(blank=True)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField(null=True, blank=True, help_text="Resolved at, or end of the maintenance")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-starts_at"]

    def __str__(self):
        return self.title

    @property
    def is_open(self):
        return self.state != self.State.RESOLVED


class Deploy(models.Model):
    """Each new version of BeSync seen running (recorded when the code's commit changes)."""

    commit = models.CharField(max_length=40, unique=True)
    committed_at = models.DateTimeField(null=True, blank=True)
    subject = models.CharField(max_length=300, blank=True)
    seen_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-seen_at"]


class AiUsage(models.Model):
    """Every call BeSync makes to the Claude API (e.g. reading an invoice), with its tokens and cost, per shop, so the
    cost can later be charged on to the shop that used it. Kept with no end date (business history)."""

    at = models.DateTimeField(auto_now_add=True)
    shop = models.ForeignKey("core.ShopProfile", null=True, blank=True, on_delete=models.SET_NULL)
    user = models.ForeignKey("auth.User", null=True, blank=True, on_delete=models.SET_NULL)
    feature = models.CharField(max_length=30, help_text="e.g. invoice")
    model = models.CharField(max_length=60, help_text="The model that answered")
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    cache_read_tokens = models.PositiveIntegerField(default=0)
    cache_write_tokens = models.PositiveIntegerField(default=0)
    cost_usd = models.DecimalField(max_digits=12, decimal_places=6, default=0, help_text="Anthropic list price")
    cost_eur = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True,
                                   help_text="At the ECB rate of the day; empty when no rate was known")
    charge_eur = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True,
                                     help_text="What the shop pays, excl. VAT (AI prices); empty = not charged")
    ok = models.BooleanField(default=True)
    note = models.CharField(max_length=300, blank=True, help_text="File name, or why it failed")
    purchase = models.ForeignKey("purchasing.Purchase", null=True, blank=True, on_delete=models.SET_NULL)
    request_id = models.CharField(max_length=100, blank=True)

    class Meta:
        ordering = ["-at"]
        indexes = [models.Index(fields=["shop", "at"])]

    def __str__(self):
        return f"{self.at:%Y-%m-%d} {self.feature} {self.model} ${self.cost_usd}"


class AiPrice(models.Model):
    """What Anthropic charges per million tokens, per model. Edited in the admin when prices change; used to cost
    every AI read (AiUsage). A model name matches its row by prefix, e.g. claude-opus-5-5-20261101 -> claude-opus-5-5."""

    model = models.CharField(max_length=60, unique=True, help_text="Model id or its start, e.g. claude-opus-5-5")
    input_per_m = models.DecimalField("Input $ per million tokens", max_digits=10, decimal_places=4)
    output_per_m = models.DecimalField("Output $ per million tokens", max_digits=10, decimal_places=4)
    cache_read_per_m = models.DecimalField("Cache read $ per million tokens", max_digits=10, decimal_places=4, default=0)
    cache_write_per_m = models.DecimalField("Cache write $ per million tokens", max_digits=10, decimal_places=4,
                                            null=True, blank=True, help_text="Empty = 1.25 x input (5-minute cache)")
    sell_input_per_m = models.DecimalField("Shop pays € per million input tokens", max_digits=10, decimal_places=4,
                                           null=True, blank=True,
                                           help_text="What a shop pays, excl. VAT. Cache tokens count as input. "
                                                     "Empty = not charged")
    sell_output_per_m = models.DecimalField("Shop pays € per million output tokens", max_digits=10,
                                            decimal_places=4, null=True, blank=True)
    is_default = models.BooleanField(default=False, help_text="Used for a model that has no row here")
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["model"]
        verbose_name = "AI price"

    def __str__(self):
        return f"{self.model}: ${self.input_per_m} / ${self.output_per_m}"


class Progress(models.Model):
    """How far a long request has got (BrickLink calls for a part-out, prices...), for the "please wait" bar:
    the browser polls it while the request runs. Rows are small and short-lived; old ones are cleaned on start."""

    key = models.CharField(max_length=40, unique=True)
    done = models.PositiveIntegerField(default=0)
    total = models.PositiveIntegerField(default=0)
    text = models.CharField(max_length=200, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
