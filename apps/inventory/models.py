"""Stock: lots, the purchase batches inside them, and an append-only ledger.

A lot is one sellable listing (item + colour + condition + completeness + price).
A lot holds one or more stock batches, each tied to the purchase line it came from and
carrying that line's unit cost. Sales consume batches oldest first (FIFO).

Every change in quantity is a StockMovement row. The ledger is never edited, so stock
on any past date can be rebuilt exactly.
"""

from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import Q, Sum

from apps.catalog.models import CatalogItem, Color
from apps.core.models import TimeStamped, money_field
from apps.purchasing.models import Completeness, Condition, PurchaseLine


class Location(models.Model):
    """A bin or shelf. sort_order drives the picking route."""

    code = models.CharField(max_length=40, unique=True)
    description = models.CharField(max_length=200, blank=True)
    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["sort_order", "code"]

    def __str__(self):
        return self.code


class Lot(TimeStamped):
    class Status(models.TextChoices):
        ACTIVE = "active"
        DRAFT = "draft"
        ARCHIVED = "archived"

    class ManagedBy(models.TextChoices):
        """Which system pushes this lot to the channels. Used during shadow mode and cut-over."""

        OWN = "own"
        BRICQER = "bricqer"

    item = models.ForeignKey(CatalogItem, on_delete=models.PROTECT, related_name="lots")
    color = models.ForeignKey(Color, on_delete=models.PROTECT)
    condition = models.CharField(max_length=1, choices=Condition.choices)
    completeness = models.CharField(max_length=1, choices=Completeness.choices, blank=True, default="")
    price = money_field(help_text="Base selling price in EUR incl. VAT; channel rules add their markup")
    price_locked = models.BooleanField(default=False, help_text="Repricing skips locked lots")
    min_price = money_field(null=True, blank=True, help_text="Repricing never goes below this (EUR incl. VAT)")
    sale_percent = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    bulk = models.PositiveIntegerField(default=1, help_text="BrickLink minimum buy quantity")
    reorder_point = models.PositiveIntegerField(null=True, blank=True)
    is_listed = models.BooleanField(default=True, help_text="False = stockroom, held back from every channel")
    for_part_out = models.BooleanField(default=False, help_text="Sets kept to be parted out: never for sale, a lot of "
                                                                "their own beside the set's sale lot")
    comments = models.CharField(max_length=500, blank=True, help_text="Public description shown to buyers")
    remarks = models.CharField(max_length=500, blank=True, help_text="Private note")
    image_override = models.URLField(blank=True)
    # Own pictures (LotPhoto): which marketplaces should get them. Ids of Channel rows; BrickLink and BrickOwl
    # take pictures by hand only (their APIs have no picture upload), photo_done = those already uploaded by hand.
    photo_channels = models.JSONField(default=list, blank=True)
    photo_done = models.JSONField(default=list, blank=True)
    # Empty = the catalogue picture stays the main one (Yves, 6 Dec); the shop picks one of its own to replace it.
    main_photo = models.ForeignKey("LotPhoto", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ACTIVE)
    managed_by = models.CharField(max_length=10, choices=ManagedBy.choices, default=ManagedBy.BRICQER)
    locations = models.ManyToManyField(Location, through="LotLocation", blank=True)
    bricqer_definition_no = models.PositiveIntegerField(null=True, blank=True, unique=True)
    # The price formula's last answer for this lot, kept so the Inventory list can filter and sort on it.
    smart_price = money_field(null=True, blank=True, help_text="Price formula suggestion (EUR incl. VAT)")
    smart_skipped = models.CharField(max_length=30, blank=True, help_text="Why there is no suggestion")
    guide_avg = money_field(null=True, blank=True, help_text="Price guide 6-month sold average used")
    guide_str = models.PositiveSmallIntegerField(null=True, blank=True, help_text="Price guide sell-through %")
    smart_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["item__item_type", "item__number", "color_id"]
        indexes = [models.Index(fields=["item", "color", "condition"])]

    def __str__(self):
        return f"{self.item} {self.color} {self.condition}"

    @property
    def quantity(self) -> int:
        return self.batches.aggregate(q=Sum("quantity_remaining"))["q"] or 0

    @property
    def variation_sku(self) -> str:
        """Variation SKU in BrickLink terms: product SKU + condition + BrickLink colour id (S75367-1N0).

        Existing behobby.com variations use the shop's own colour numbers instead (P2821N51 is
        Medium Nougat, BrickLink 150), so never match shop variations on this; use the colour name.
        """
        return f"{self.item.sku}{self.condition}{self.color_id}"


class LotLocation(models.Model):
    lot = models.ForeignKey(Lot, on_delete=models.CASCADE)
    location = models.ForeignKey(Location, on_delete=models.PROTECT)
    is_primary = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["lot", "location"], name="lot_location_unique")]


class StockBatch(TimeStamped):
    """Units of one lot that came from one purchase line, with their unit cost."""

    lot = models.ForeignKey(Lot, on_delete=models.PROTECT, related_name="batches")
    purchase_line = models.OneToOneField(
        PurchaseLine, null=True, blank=True, on_delete=models.PROTECT, related_name="stock_batch"
    )
    received_at = models.DateTimeField(help_text="FIFO order: oldest received is sold first")
    quantity_received = models.PositiveIntegerField()
    quantity_remaining = models.PositiveIntegerField()
    unit_cost = money_field(null=True, blank=True, help_text="EUR excl. VAT; null = cost unknown")
    moved_from = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
                                   help_text="Units moved from another lot (e.g. sets put aside to part out)")

    class Meta:
        ordering = ["received_at", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(quantity_remaining__lte=models.F("quantity_received")),
                name="stock_batch_remaining_lte_received",
            )
        ]

    def __str__(self):
        return f"{self.lot} batch {self.pk}: {self.quantity_remaining}/{self.quantity_received}"


class StockMovement(models.Model):
    """Append-only ledger of every stock change."""

    class Kind(models.TextChoices):
        RECEIPT = "receipt"  # purchase posted
        IMPORT = "import"  # opening stock from Bricqer
        SALE = "sale"
        CANCEL = "cancel"  # sale reversed
        MOVE = "move"  # location change, quantity unchanged
        STOCKTAKE = "stocktake"
        CORRECTION = "correction"
        SHORT_PICK = "short_pick"
        PART_OUT = "part_out"  # a set taken apart: it leaves stock, its parts come in through a part-out purchase

    at = models.DateTimeField(auto_now_add=True)
    lot = models.ForeignKey(Lot, on_delete=models.PROTECT, related_name="movements")
    batch = models.ForeignKey(StockBatch, null=True, blank=True, on_delete=models.PROTECT, related_name="movements")
    kind = models.CharField(max_length=12, choices=Kind.choices)
    quantity = models.IntegerField(help_text="Signed change; 0 for moves")
    from_location = models.ForeignKey(
        Location, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    to_location = models.ForeignKey(
        Location, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    unit_cost = money_field(null=True, blank=True)
    reference = models.CharField(max_length=100, blank=True, help_text="e.g. order:123, purchase:45")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    reason = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ["at", "id"]
        indexes = [models.Index(fields=["lot", "at"])]


class CostAdjustment(models.Model):
    """Changes a batch's unit cost after posting (re-allocation, invoice correction), with a reason."""

    at = models.DateTimeField(auto_now_add=True)
    batch = models.ForeignKey(StockBatch, on_delete=models.PROTECT, related_name="cost_adjustments")
    old_unit_cost = money_field(null=True, blank=True)
    new_unit_cost = money_field()
    reason = models.CharField(max_length=300)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)


class LotPriceHistory(models.Model):
    at = models.DateTimeField(auto_now_add=True)
    lot = models.ForeignKey(Lot, on_delete=models.CASCADE, related_name="price_history")
    old_price = money_field(null=True, blank=True)
    new_price = money_field()
    source = models.CharField(max_length=50, help_text="manual, repricing:<job id>, import")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)

    class Meta:
        ordering = ["-at"]


class LotChange(models.Model):
    """Who changed which detail of a lot by hand (comment, min price, sale %, listed...), for the History tab.
    Quantities, costs and prices have their own logs (StockMovement, CostAdjustment, LotPriceHistory)."""

    at = models.DateTimeField(auto_now_add=True)
    lot = models.ForeignKey(Lot, on_delete=models.CASCADE, related_name="changes")
    field = models.CharField(max_length=40)
    old = models.CharField(max_length=500, blank=True)
    new = models.CharField(max_length=500, blank=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)

    class Meta:
        ordering = ["-at", "-id"]


def default_parts_points():
    return [[6, 15], [12, 10], [24, 0], [48, -15], [120, -30]]


def default_figs_sets_points():
    return [[3, 20], [6, 10], [12, 0], [48, -5], [120, -10]]


class PricingFormula(TimeStamped):
    """The shop's price formula (one row). Price = BrickLink 6-month sold average (quantity-weighted)
    x a percentage that follows the months of stock on the market (stock quantity / quantity sold per month):
    little stock -> above the market, overstock -> below it. Between two points the percentage follows a
    smooth line, so a small market change never makes the price jump. Floors: lot min price, cost + minimum
    markup (VAT added), and a minimum per piece. Locked lots are skipped.
    """

    market = models.CharField(max_length=10, default="eu", blank=True,
                              help_text="BrickLink price guide market: empty = worldwide, a region or a country")
    parts_points = models.JSONField(default=default_parts_points,
                                    help_text="[[months of stock, % vs market], ...] for parts, gear, books, instructions, boxes")
    figs_sets_points = models.JSONField(default=default_figs_sets_points,
                                        help_text="[[months of stock, % vs market], ...] for minifigs and sets")
    min_sales = models.PositiveIntegerField(default=5, help_text="Fewer sales in the market: use worldwide figures")
    min_markup_pct = models.DecimalField(max_digits=6, decimal_places=2, default=0,
                                         help_text="Never below cost + this % (VAT added on top)")
    min_piece_price = money_field(default=Decimal("0.02"), help_text="Never below this per piece (EUR incl. VAT)")
    daily_refresh_calls = models.PositiveIntegerField(default=1500,
                                                      help_text="BrickLink calls the nightly price guide refresh may use")
    max_age_days = models.PositiveIntegerField(default=14, help_text="Refresh price guide data older than this")

    @classmethod
    def current(cls) -> "PricingFormula":
        return cls.objects.order_by("pk").first() or cls.objects.create()


class StockSnapshot(models.Model):
    """What was in stock at the end of a day and what was sold that day, for the trends and later Insight
    (Yves 3 Dec: kept with no end date). The night run (04:30) writes the day before; the Trends page writes
    today so far, and the next night overwrites it with the full day."""

    day = models.DateField(unique=True)
    taken_at = models.DateTimeField(auto_now=True)
    lots = models.PositiveIntegerField()
    items = models.PositiveIntegerField(help_text="Different catalogue items")
    units = models.PositiveIntegerField()
    sell_value = models.DecimalField(max_digits=14, decimal_places=2, help_text="EUR incl. VAT at lot prices")
    cost_value = models.DecimalField(max_digits=14, decimal_places=2, help_text="EUR excl. VAT, known costs only")
    by_type = models.JSONField(default=dict, blank=True, help_text="{item type: {lots, units, sell}}")
    # Sales of that day, frozen as they were that night (orders can still be cancelled or changed later)
    orders = models.PositiveIntegerField(default=0, help_text="Orders placed that day, cancelled left out")
    units_sold = models.PositiveIntegerField(default=0)
    revenue = models.DecimalField(max_digits=14, decimal_places=2, default=0, help_text="EUR incl. VAT, items")
    month_orders = models.PositiveIntegerField(default=0, help_text="Month to date, this day included")
    month_revenue = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    revenue_per_day = models.DecimalField(max_digits=14, decimal_places=2, default=0, help_text="Month to date / days")
    sales_by_channel = models.JSONField(default=dict, blank=True, help_text="{marketplace: {orders, units, revenue}}")

    class Meta:
        ordering = ["day"]

    def __str__(self):
        return f"Stock {self.day}: {self.units} units in {self.lots} lots"


class LotPhoto(models.Model):
    """A picture the shop took of this lot itself (never one copied from another platform). Kept in the database
    as JPEG, like the shop logo, so backups hold them. Extra pictures: the catalogue picture stays the main one unless
    the shop picks one of these as main (Lot.main_photo)."""

    lot = models.ForeignKey(Lot, on_delete=models.CASCADE, related_name="photos")
    position = models.PositiveSmallIntegerField(default=0)
    image = models.BinaryField(editable=False, help_text="JPEG, longest side at most 1600 px")
    thumb = models.BinaryField(editable=False, help_text="JPEG, longest side at most 400 px")
    width = models.PositiveIntegerField(default=0)
    height = models.PositiveIntegerField(default=0)
    token = models.CharField(max_length=40, unique=True, help_text="Key of the public link marketplaces fetch it from")
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["position", "id"]

    def __str__(self):
        return f"Picture {self.pk} of lot {self.lot_id}"


class PhoneLink(models.Model):
    """A phone used as the camera of Photo search on a computer (like Bricqer's "Connect your phone camera").
    The computer shows a QR code / short code; the phone opens that page (no login: the token is the key),
    takes photos, and the computer shows the matches. Links expire after a few hours."""

    HOURS = 8
    MAX_PHOTOS = 500

    user = models.ForeignKey("auth.User", on_delete=models.CASCADE, related_name="phone_links")
    token = models.CharField(max_length=40, unique=True)
    code = models.CharField(max_length=8, unique=True, help_text="Short code to type on the phone")
    created_at = models.DateTimeField(auto_now_add=True)
    phone_seen_at = models.DateTimeField(null=True, blank=True)
    photos = models.PositiveIntegerField(default=0)
    results = models.JSONField(default=list, blank=True, help_text="The last few photo searches: [{seq, at, photo, answer}]")

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Phone link {self.code} ({self.user})"


class InventorySettings(TimeStamped):
    """Shop-wide inventory settings (Settings › Inventory, one row): how bins work and what new lots get."""

    class LocationStrategy(models.TextChoices):
        SEVERAL = "several", "Several bins per lot (unconsolidated)"
        ONE = "one", "One bin per lot (consolidated)"

    class NewLotPrice(models.TextChoices):
        FILE = "file", "The price in the file or purchase"
        FORMULA = "formula", "The price formula's price, when it has one"

    location_strategy = models.CharField(max_length=10, choices=LocationStrategy.choices,
                                         default=LocationStrategy.SEVERAL)
    uppercase_locations = models.BooleanField(default=True, help_text="a100 becomes A100")
    suggest_old_location = models.BooleanField(
        default=True, help_text="Stock coming back for a sold-out or archived lot goes to its last bin")
    lock_price_with_comment = models.BooleanField(
        default=False, help_text="A lot with a comment gets its price locked, so repricing leaves it alone")
    new_lots_listed = models.BooleanField(default=True, help_text="False: new lots start in the stockroom")
    new_lot_price = models.CharField(max_length=10, choices=NewLotPrice.choices, default=NewLotPrice.FILE)

    class CostSpread(models.TextChoices):
        PRICE = "price", "by selling price"
        GUIDE = "guide", "by market value"
        EQUAL = "equal", "equally per piece"
        WEIGHT = "weight", "by weight"

    cost_spread = models.CharField(max_length=10, choices=CostSpread.choices, default=CostSpread.PRICE,
                                   help_text="How a purchase total is spread over lines without a cost")
    # Maintenance
    safety_pct = models.DecimalField(max_digits=5, decimal_places=2, default=0,
                                     help_text="% of a lot held back from the marketplaces")
    safety_min_qty = models.PositiveIntegerField(default=50, help_text="Only for lots of at least this many pieces")
    auto_fix_sync = models.BooleanField(default=False, help_text="The nightly marketplace check puts differences right")
    low_stock_alerts = models.BooleanField(default=True, help_text="Status shows lots at or under their reorder point")
    low_stock_rules = models.JSONField(
        default=list, blank=True,
        help_text="[[sell-through % from, pieces for parts, pieces for minifigs and sets], ...]: the low-stock "
                  "quantity of lots without their own, by the market's sell-through rate (null = no alert)")
    archive_after_months = models.PositiveSmallIntegerField(
        default=0, help_text="Archive lots sold out for this many months (0 = never)")
    # Part-out defaults (Yves 5 Dec: chosen once here, not on every part-out)
    part_out_price_source = models.CharField(max_length=10, default="smart",
                                             help_text="Selling price of new parts (purchasing.part_out.PRICE_SOURCES)")
    part_out_price_fallback = models.CharField(max_length=10, blank=True, default="",
                                               help_text="Tried when the first gives no price; empty = left to fill in")
    part_out_decimals = models.PositiveSmallIntegerField(default=2, help_text="Round new part prices to 2 or 3 decimals")
    part_out_stockroom = models.BooleanField(default=True, help_text="New lots from a part-out start in the stockroom")
    part_out_counterparts = models.CharField(max_length=8, default="section",
                                             help_text="Counterpart items: skip / section (listed apart, not ticked)")
    part_out_alternates = models.CharField(max_length=8, default="section",
                                           help_text="Alternate items: skip / section (listed apart, not ticked)")
    part_out_extras = models.CharField(max_length=8, default="section",
                                       help_text="Extra pieces: skip / section (apart, not ticked) / merge (added to "
                                                 "the parts' quantities)")
    part_out_auto_prices = models.BooleanField(
        default=True, help_text="Fetch BrickLink prices for new parts of a part-out in the background (every 5 minutes)")

    @classmethod
    def current(cls) -> "InventorySettings":
        return cls.objects.order_by("pk").first() or cls.objects.create()

    def clean_code(self, code: str) -> str:
        code = (code or "").strip()
        return code.upper() if self.uppercase_locations else code
