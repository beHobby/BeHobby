"""Purchases: what was bought, from whom, and what each unit cost.

A purchase is posted only when its lines reconcile to the invoice total. Posting creates
one StockBatch per line, which FIFO then consumes when items sell.
"""

from django.db import models

from apps.catalog.models import CatalogItem, Color
from apps.core.models import TimeStamped, money_field


class Condition(models.TextChoices):
    NEW = "N", "New"
    USED = "U", "Used"


class Completeness(models.TextChoices):
    """BrickLink completeness for sets: complete, incomplete, sealed."""

    NONE = "", "-"
    COMPLETE = "C", "Complete"
    INCOMPLETE = "B", "Incomplete"
    SEALED = "S", "Sealed"


class Supplier(TimeStamped):
    name = models.CharField(max_length=200, unique=True)
    country = models.ForeignKey("core.Country", null=True, blank=True, on_delete=models.SET_NULL)
    vat_number = models.CharField(max_length=30, blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class SupplierAlias(models.Model):
    """Other spellings of a supplier name, so imports map onto one supplier."""

    supplier = models.ForeignKey(Supplier, on_delete=models.CASCADE, related_name="aliases")
    alias = models.CharField(max_length=200, unique=True)

    def __str__(self):
        return f"{self.alias} -> {self.supplier}"


class Purchase(TimeStamped):
    class Status(models.TextChoices):
        PLANNED = "planned"
        ORDERED = "ordered"
        DRAFT = "draft"  # received, being entered; nothing is pushed to channels
        PARTIAL = "partial", "Partly in stock"  # some receipts are in stock, others still being entered
        POSTED = "posted"  # every receipt in stock: costs only change through CostAdjustment
        VOID = "void"
        IMPORTED = "imported"  # came from Bricqer; costs as Bricqer had them

    class AllocationMethod(models.TextChoices):
        MANUAL = "manual"  # unit cost typed per line
        PRICE = "price"  # invoice spread in proportion to selling price
        WEIGHT = "weight"  # invoice spread in proportion to weight

    number = models.PositiveIntegerField(unique=True)
    description = models.CharField(max_length=300, blank=True)
    supplier = models.ForeignKey(Supplier, null=True, blank=True, on_delete=models.PROTECT)
    supplier_order_no = models.CharField(max_length=100, blank=True, help_text="The seller's order number")
    invoice_no = models.CharField(max_length=100, blank=True)
    notes = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    purchase_date = models.DateField(null=True, blank=True)
    currency = models.CharField(max_length=3, default="EUR")
    invoice_total = money_field(null=True, blank=True,
                                help_text="Goods on the invoice, excl. VAT and excl. the extra costs, in purchase currency")
    fx_rate = models.DecimalField(max_digits=18, decimal_places=8, null=True, blank=True,
                                  help_text="EUR for 1 unit of the purchase currency; empty: ECB rate of the purchase date")
    cost_spread = models.CharField(max_length=10, blank=True, default="",
                                   help_text="price / guide / equal / weight; empty: Settings › Inventory")
    allocation_method = models.CharField(
        max_length=10, choices=AllocationMethod.choices, default=AllocationMethod.MANUAL
    )
    posted_at = models.DateTimeField(null=True, blank=True)
    archived_at = models.DateTimeField(null=True, blank=True)
    new_lots_listed = models.BooleanField(null=True, blank=True,
                                          help_text="New lots on sale at once (True) or in the stockroom (False); "
                                                    "empty = the shop setting")
    price_source = models.CharField(max_length=10, blank=True, default="",
                                    help_text="Part-outs: where new parts get their selling price (part_out.PRICE_SOURCES)")
    price_fallback = models.CharField(max_length=10, blank=True, default="",
                                      help_text="Part-outs: the source tried when the first gives no price; empty = left to fill in")
    publish_channels = models.ManyToManyField("sales_channels.Channel", blank=True)
    bricqer_purchase_no = models.PositiveIntegerField(null=True, blank=True, unique=True)
    is_correction = models.BooleanField(
        default=False,
        help_text="Bricqer purchase used to put existing stock back (e.g. #204, #216); review at import.",
    )

    class Meta:
        ordering = ["-number"]

    def __str__(self):
        return f"Purchase #{self.number} {self.description}".strip()

    @property
    def is_open(self) -> bool:
        """Lines can still be added and put in stock."""
        return self.status in (self.Status.DRAFT, self.Status.PARTIAL)


class PurchaseLine(TimeStamped):
    purchase = models.ForeignKey(Purchase, on_delete=models.CASCADE, related_name="lines")
    receipt_no = models.PositiveIntegerField(default=1, help_text="Receipt (delivery) within a purchase; Bricqer calls it a batch")
    item = models.ForeignKey(CatalogItem, on_delete=models.PROTECT)
    color = models.ForeignKey(Color, on_delete=models.PROTECT)
    condition = models.CharField(max_length=1, choices=Condition.choices)
    completeness = models.CharField(max_length=1, choices=Completeness.choices, blank=True, default="")
    quantity = models.PositiveIntegerField(help_text="Units received")
    expected_quantity = models.PositiveIntegerField(null=True, blank=True, help_text="Part-outs: from the set inventory")
    unit_cost = money_field(null=True, blank=True,
                            help_text="Cost per piece in EUR excl. VAT, extra costs included (what FIFO uses)")
    price_paid = money_field(null=True, blank=True,
                             help_text="Paid per piece, purchase currency excl. VAT; empty: a share of the invoice")
    extra_cost = money_field(default=0, help_text="Share of the extra costs per piece, EUR excl. VAT")
    included = models.BooleanField(default=True)
    section = models.CharField(max_length=12, blank=True, default="",
                               help_text="Part-outs: counterpart / extra / alternate items, listed apart and not "
                                         "included until ticked")
    put_away_at = models.DateTimeField(null=True, blank=True, help_text="Ticked off while putting the pieces in "
                                       "their bin; stock only changes with Put receipt in stock")
    for_part_out = models.BooleanField(default=False, help_text="A set bought to part out: in stock it waits in a "
                                                                "part-out lot, never for sale")
    note = models.CharField(max_length=300, blank=True)
    sell_price = money_field(null=True, blank=True, help_text="Selling price for a new lot (EUR incl. VAT)")
    location_code = models.CharField(max_length=100, blank=True, help_text="Bin(s), e.g. A12 or A12, B3")
    comments = models.CharField(max_length=500, blank=True, help_text="Public description for a new lot")
    bricqer_batch_item_no = models.PositiveIntegerField(null=True, blank=True, unique=True)

    class Meta:
        ordering = ["purchase", "receipt_no", "id"]

    def __str__(self):
        return f"{self.purchase} - {self.quantity} x {self.item} {self.color}"


class PurchaseCost(TimeStamped):
    """A cost on top of the goods (shipping, payment fee, customs), spread over the whole purchase or one receipt."""

    class Kind(models.TextChoices):
        SHIPPING = "shipping", "Shipping"
        FEE = "fee", "Payment fee"
        CUSTOMS = "customs", "Customs / import VAT"
        TRAVEL = "travel", "Travel / pick-up"
        OTHER = "other", "Other"

    purchase = models.ForeignKey(Purchase, on_delete=models.CASCADE, related_name="extra_costs")
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.SHIPPING)
    description = models.CharField(max_length=200, blank=True)
    amount = money_field(help_text="Purchase currency, excl. VAT you can recover")
    receipt_no = models.PositiveIntegerField(null=True, blank=True, help_text="Empty: spread over the whole purchase")

    class Meta:
        ordering = ["purchase", "id"]

    def __str__(self):
        return f"{self.get_kind_display()} {self.amount} on {self.purchase}"


class ImportAlias(models.Model):
    """A fix made while importing a sheet, remembered for next time: "Lt Bluish Gray" means colour 86."""

    class Kind(models.TextChoices):
        COLOR = "color"
        ITEM = "item"

    kind = models.CharField(max_length=10, choices=Kind.choices)
    text = models.CharField(max_length=200, help_text="As written in the sheet, lower case")
    color = models.ForeignKey(Color, null=True, blank=True, on_delete=models.CASCADE)
    item = models.ForeignKey(CatalogItem, null=True, blank=True, on_delete=models.CASCADE)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["kind", "text"], name="import_alias_unique")]

    def __str__(self):
        return f"{self.text} -> {self.color or self.item}"


class PartOutSource(models.Model):
    """A set taken apart in a part-out. The part-out is a purchase of its own: its goods total is what these sets
    cost, spread over the parts. The sets left stock with a PART_OUT movement; deleting the part-out before any part
    is in stock puts them back."""

    purchase = models.ForeignKey(Purchase, on_delete=models.CASCADE, related_name="part_out_sources")
    batch = models.ForeignKey("inventory.StockBatch", on_delete=models.PROTECT, related_name="parted_out")
    quantity = models.PositiveIntegerField()
    unit_cost = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True,
                                    help_text="EUR excl. VAT per set, as the batch had it")

    def __str__(self):
        return f"{self.quantity} x {self.batch.lot.item} into purchase #{self.purchase.number}"
