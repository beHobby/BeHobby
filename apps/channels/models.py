"""Sales channels (BrickLink, BrickOwl, WooCommerce...) and push-only sync.

Each lot has one Listing per channel that remembers what was last pushed. A change is
queued in SyncOutbox only when quantity or price differs from that memory. Pushes always
send absolute values, never +/- changes, so a late or repeated push cannot drift.
"""

from django.conf import settings
from django.db import models

from apps.core.models import TimeStamped, money_field
from apps.inventory.models import Lot


class Channel(TimeStamped):
    class Kind(models.TextChoices):
        BRICKLINK = "bricklink"
        BRICKOWL = "brickowl"
        WOOCOMMERCE = "woocommerce"
        EBAY = "ebay"
        BOLCOM = "bolcom"
        BRICKSCOUT = "brickscout"
        SHOPIFY = "shopify"
        MANUAL = "manual"  # counter / phone sales
        STOREFRONT = "storefront"

    class Mode(models.TextChoices):
        SHADOW = "shadow"  # compute and log, push nothing
        LIVE = "live"
        PAUSED = "paused"

    class Status(models.TextChoices):
        OK = "ok"
        DEGRADED = "degraded"
        DOWN = "down"

    kind = models.CharField(max_length=20, choices=Kind.choices)
    name = models.CharField(max_length=100, unique=True)
    base_url = models.URLField(blank=True)
    currency = models.CharField(max_length=3, default="EUR")
    credentials_ref = models.CharField(
        max_length=100, blank=True, help_text="Name of the secret in the server's secret store, never the secret"
    )
    mode = models.CharField(max_length=10, choices=Mode.choices, default=Mode.SHADOW)
    daily_call_budget = models.PositiveIntegerField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OK)
    last_ok_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    order_cursor = models.CharField(max_length=100, blank=True, help_text="Where the order import stopped")
    safety_stock = models.PositiveIntegerField(default=0)
    site_url = models.URLField(blank=True, help_text="Public home page checked every 5 minutes on the Status page; "
                                                     "empty = the marketplace's usual home page")

    def __str__(self):
        return self.name

    def shown_quantity(self, qty: int) -> int:
        """What this marketplace may show of `qty` pieces: minus the channel's safety stock, and minus the shop's
        safety % (Settings › Inventory) for lots of at least the set size."""
        settings = getattr(self, "_inventory_settings", None)
        if settings is None:
            from apps.inventory.models import InventorySettings

            settings = self._inventory_settings = InventorySettings.current()
        held = self.safety_stock
        if settings.safety_pct and qty >= settings.safety_min_qty:
            held += int(qty * settings.safety_pct / 100)
        return max(qty - held, 0)


class PricingRule(TimeStamped):
    """Ordered pricing rules per channel. The first rule whose filters match sets the price."""

    class Basis(models.TextChoices):
        LOT_PRICE = "lot_price"
        COST_MARGIN = "cost_margin"  # BeHobby plugin formula
        SOLD_AVG_6M = "sold_avg_6m"
        SOLD_QTY_AVG_6M = "sold_qty_avg_6m"
        SOLD_MEDIAN_6M = "sold_median_6m"
        LISTINGS_AVG = "listings_avg"
        LISTINGS_MEDIAN = "listings_median"
        CHEAPEST_REGION = "cheapest_region"

    channel = models.ForeignKey(Channel, null=True, blank=True, on_delete=models.CASCADE, related_name="pricing_rules")
    position = models.PositiveIntegerField(default=0)
    name = models.CharField(max_length=100)
    is_active = models.BooleanField(default=True)
    filters = models.JSONField(default=list, blank=True, help_text="[{field, op, value, region}]")
    basis = models.CharField(max_length=20, choices=Basis.choices, default=Basis.LOT_PRICE)
    region = models.CharField(max_length=5, default="EU")
    params = models.JSONField(default=dict, blank=True, help_text="margin, vat, fee, tiers...")
    adjustment_pct = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    adjustment_abs = money_field(default=0)
    rounding = models.CharField(max_length=20, default="cent", help_text="cent, x.x9, .99")
    fallback_basis = models.CharField(max_length=20, choices=Basis.choices, blank=True)
    floor = models.CharField(max_length=20, default="none", help_text="none, cost, cost_pct")
    floor_pct = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    min_price = money_field(null=True, blank=True)
    max_price = money_field(null=True, blank=True)

    class Meta:
        ordering = ["channel_id", "position"]


class Listing(TimeStamped):
    lot = models.ForeignKey(Lot, on_delete=models.CASCADE, related_name="listings")
    channel = models.ForeignKey(Channel, on_delete=models.CASCADE, related_name="listings")
    external_id = models.CharField(max_length=60, blank=True, help_text="Inventory id / variation id on the channel")
    pushed_quantity = models.IntegerField(null=True, blank=True)
    pushed_price = money_field(null=True, blank=True)
    pushed_at = models.DateTimeField(null=True, blank=True)
    sale_pct = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    photo_sent = models.CharField(max_length=40, blank=True, help_text="Token of the own picture last sent")
    photo_error = models.CharField(max_length=300, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["lot", "channel"], name="listing_unique_lot_channel")]


class SyncOutbox(models.Model):
    """One pending row per listing; newer changes overwrite older ones before sending."""

    class Status(models.TextChoices):
        PENDING = "pending"
        SENT = "sent"
        FAILED = "failed"
        SKIPPED_SHADOW = "skipped_shadow"

    listing = models.ForeignKey(Listing, on_delete=models.CASCADE, related_name="outbox")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    action = models.CharField(max_length=10, default="upsert", help_text="upsert or delete")
    quantity = models.IntegerField()
    price = money_field()
    priority = models.SmallIntegerField(default=0, help_text="Higher first; stock-to-zero gets top priority")
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.PENDING)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["listing"], condition=models.Q(status="pending"), name="sync_outbox_one_pending_per_listing"
            )
        ]
        indexes = [models.Index(fields=["status", "priority", "created_at"])]


class ApiCall(models.Model):
    """Every outgoing API call, to stay inside daily budgets (BrickLink: 5,000)."""

    channel = models.ForeignKey(Channel, null=True, blank=True, on_delete=models.SET_NULL)
    service = models.CharField(max_length=30)
    at = models.DateTimeField(auto_now_add=True)
    method = models.CharField(max_length=10)
    endpoint = models.CharField(max_length=300)
    status_code = models.PositiveSmallIntegerField(null=True, blank=True)
    duration_ms = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["service", "at"])]


class WebhookEvent(models.Model):
    """Incoming notifications; the unique key makes processing idempotent."""

    channel = models.ForeignKey(Channel, on_delete=models.CASCADE)
    event_key = models.CharField(max_length=200)
    received_at = models.DateTimeField(auto_now_add=True)
    payload = models.JSONField()
    processed_at = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["channel", "event_key"], name="webhook_event_unique")]


class MarketInfo(TimeStamped):
    """BrickLink catalogue data fetched on demand for the lot page, cached so a page view costs no API calls.

    kind: "sold" (6-month sales price guide), "stock" (current-for-sale price guide),
    "supersets" (the sets and minifigs it appears in), "subsets" (what a set or minifig contains).
    """

    item = models.ForeignKey("catalog.CatalogItem", on_delete=models.CASCADE, related_name="market_info")
    color_id = models.PositiveIntegerField(default=0)
    condition = models.CharField(max_length=1, blank=True, help_text="N/U for price guides, empty otherwise")
    kind = models.CharField(max_length=10)
    market = models.CharField(max_length=10, blank=True, default="", help_text="Empty = worldwide, else region or country")
    data = models.JSONField(default=dict)
    fetched_at = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["item", "color_id", "condition", "kind", "market"],
                                               name="market_info_unique")]


class MarketSale(models.Model):
    """One BrickLink sale from the "last 6 months sold" price guide, kept for good.

    BrickLink only shows the last 6 months, so every fetch is merged in here: the sales in the period the fetch
    covers are replaced by what it returned, older ones stay. Fetching an item at least every 6 months therefore
    builds a complete sales history per day, without fetching every day.
    """

    item = models.ForeignKey("catalog.CatalogItem", on_delete=models.CASCADE, related_name="market_sales")
    color_id = models.PositiveIntegerField(default=0)
    condition = models.CharField(max_length=1)
    market = models.CharField(max_length=10, blank=True, default="", help_text="Market of the fetch ('' = worldwide)")
    ordered_at = models.DateTimeField()
    quantity = models.PositiveIntegerField()
    unit_price = money_field(help_text="EUR, as BrickLink converted it")
    seller_country = models.CharField(max_length=2, blank=True)
    buyer_country = models.CharField(max_length=2, blank=True)

    class Meta:
        indexes = [models.Index(fields=["item", "color_id", "condition", "market", "ordered_at"])]


class MarketSnapshot(models.Model):
    """The price guide figures as fetched on one day (sold or for sale), so trends can be shown later.

    "For sale now" has no history at BrickLink at all: these snapshots are the only way to see it change."""

    item = models.ForeignKey("catalog.CatalogItem", on_delete=models.CASCADE, related_name="market_snapshots")
    color_id = models.PositiveIntegerField(default=0)
    condition = models.CharField(max_length=1)
    kind = models.CharField(max_length=10, help_text="sold or stock")
    market = models.CharField(max_length=10, blank=True, default="")
    day = models.DateField()
    lots = models.PositiveIntegerField(default=0)
    quantity = models.PositiveIntegerField(default=0)
    min_price = money_field(null=True, blank=True)
    avg_price = money_field(null=True, blank=True)
    qty_avg_price = money_field(null=True, blank=True)
    max_price = money_field(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["item", "color_id", "condition", "kind", "market", "day"],
                                               name="market_snapshot_one_per_day")]


class IgnoredAlert(models.Model):
    """A Status page problem someone chose to ignore. Kept as an archive; the ignore ends ("cleared")
    when the problem goes away or changes, so it alerts again."""

    key = models.CharField(max_length=200, help_text="Which problem: kind and subject")
    change = models.CharField(max_length=200, blank=True,
                              help_text="The problem as it was when ignored (count, error, outage start); "
                                        "a difference ends the ignore")
    level = models.CharField(max_length=10, blank=True)
    title = models.CharField(max_length=300)
    detail = models.TextField(blank=True)
    ignored_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    ignored_at = models.DateTimeField(auto_now_add=True)
    note = models.CharField(max_length=300, blank=True)
    cleared_at = models.DateTimeField(null=True, blank=True, help_text="Set when the problem was gone, or restored")
    cleared_reason = models.CharField(max_length=20, blank=True, help_text="solved, changed or restored")

    class Meta:
        ordering = ["-ignored_at"]
        indexes = [models.Index(fields=["key", "cleared_at"])]

    def __str__(self):
        return self.title


class SiteCheck(models.Model):
    """One look at a marketplace's public home page (every 5 minutes, kept a year)."""

    channel = models.ForeignKey(Channel, on_delete=models.CASCADE, related_name="site_checks")
    at = models.DateTimeField(auto_now_add=True)
    url = models.URLField()
    ok = models.BooleanField()
    status_code = models.PositiveSmallIntegerField(null=True, blank=True)
    ms = models.PositiveIntegerField(null=True, blank=True)
    error = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ["-at"]
        indexes = [models.Index(fields=["channel", "at"])]
