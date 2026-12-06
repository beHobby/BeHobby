"""Customers, orders and what each sold unit cost.

Amounts on orders are stored in the order's own currency, plus fx_rate to EUR taken on
the day the order was paid. Costs, margins and statistics are always EUR.
"""
from decimal import Decimal

from django.db import models

from apps.channels.models import Channel
from apps.core.models import TimeStamped, money_field
from apps.inventory.models import Lot, StockBatch


class Customer(TimeStamped):
    email = models.EmailField(blank=True, db_index=True)
    name = models.CharField(max_length=200)
    company_name = models.CharField(max_length=200, blank=True)
    vat_number = models.CharField(max_length=30, blank=True)
    is_business = models.BooleanField(default=False)
    language = models.CharField(max_length=5, blank=True)
    channel_usernames = models.JSONField(default=dict, blank=True, help_text="{channel kind: username}")
    feedback = models.JSONField(default=dict, blank=True,
                                help_text="{channel kind: {praise, neutral, complaint, checked}}: the buyer's "
                                          "feedback on that marketplace")

    def __str__(self):
        return self.company_name or self.name


PICKUP_WORDS = ("pick-up", "pickup", "pick up", "relay", "relais", "point", "parcel shop", "parcelshop",
                "locker", "servicepunt", "afhaalpunt")


class Address(models.Model):
    """A snapshot address. Orders keep their own copies so later edits never change history."""

    name = models.CharField(max_length=200)
    company = models.CharField(max_length=200, blank=True)
    line1 = models.CharField(max_length=200)
    line2 = models.CharField(max_length=200, blank=True)
    postal_code = models.CharField(max_length=20)
    city = models.CharField(max_length=100)
    region = models.CharField(max_length=100, blank=True)
    country = models.ForeignKey("core.Country", on_delete=models.PROTECT)
    phone = models.CharField(max_length=40, blank=True)
    validated_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.name}, {self.postal_code} {self.city} {self.country_id}"


class SalesOrder(TimeStamped):
    class Status(models.TextChoices):
        AWAITING_PAYMENT = "awaiting_payment"
        TO_PICK = "to_pick"
        PACKED = "packed"
        SHIPPED = "shipped"
        COMPLETED = "completed"
        CANCELLED = "cancelled"
        PURGED = "purged"  # BrickLink: details removed from the platform after the sale (still a sale)

    class VatTreatment(models.TextChoices):
        STANDARD = "standard"  # Belgian VAT (also EU consumers while not OSS-registered)
        OSS_DESTINATION = "oss_destination"
        MARGIN_SCHEME = "margin_scheme"
        EU_REVERSE_CHARGE = "eu_reverse_charge"
        OUTSIDE_EU = "outside_eu"

    number = models.PositiveIntegerField(unique=True, help_text="Our running number, continues Bricqer's")
    channel = models.ForeignKey(Channel, on_delete=models.PROTECT, related_name="orders")
    channel_order_ref = models.CharField(max_length=60, blank=True)
    customer = models.ForeignKey(Customer, null=True, blank=True, on_delete=models.PROTECT, related_name="orders")
    ordered_at = models.DateTimeField()
    paid_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.AWAITING_PAYMENT)
    archived_at = models.DateTimeField(null=True, blank=True)
    hold_reason = models.CharField(max_length=200, blank=True,
                                   help_text="Set = on hold (e.g. pre-order waiting for stock): not pickable")
    hold_until = models.DateField(null=True, blank=True, help_text="Expected date, e.g. when the set comes in")

    shipping_address = models.ForeignKey(Address, null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    billing_address = models.ForeignKey(Address, null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    pickup_point_id = models.CharField(max_length=60, blank=True, help_text="e.g. Mondial Relay point")
    pickup_point_address = models.ForeignKey(
        Address, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    shipping_method = models.CharField(max_length=200, blank=True)
    payment_method = models.CharField(max_length=100, blank=True)
    pickup_code = models.CharField(max_length=12, blank=True)
    buyer_note = models.TextField(blank=True, help_text="What the buyer wrote with the order (from the platform)")
    seller_remarks = models.TextField(blank=True, help_text="Remarks on the platform (BrickLink remarks)")

    currency = models.CharField(max_length=3, default="EUR")
    fx_rate = models.DecimalField(max_digits=18, decimal_places=8, default=1, help_text="EUR per 1 unit")
    subtotal = money_field(default=0)
    shipping = money_field(default=0)
    insurance = money_field(default=0)
    surcharge = money_field(default=0)
    discount = money_field(default=0)
    vat_amount = money_field(default=0)
    grand_total = money_field(default=0)
    channel_fee = money_field(default=0)
    vat_treatment = models.CharField(max_length=20, choices=VatTreatment.choices, default=VatTreatment.STANDARD)
    risk_flags = models.JSONField(default=list, blank=True)
    bricqer_order_no = models.PositiveIntegerField(null=True, blank=True, unique=True)

    class Meta:
        ordering = ["-number"]
        constraints = [
            models.UniqueConstraint(
                fields=["channel", "channel_order_ref"],
                condition=~models.Q(channel_order_ref=""),
                name="sales_order_unique_channel_ref",
            )
        ]

    @property
    def ref(self) -> str:
        """The number buyers and the marketplace know: the platform's order number, else our own."""
        return self.channel_order_ref or str(self.number)

    @property
    def paid_on_platform(self) -> bool:
        """Paid according to the platform, but no payment recorded (e.g. imported before payments were kept)."""
        return bool(self.paid_at or self.status in (self.Status.TO_PICK, self.Status.PACKED, self.Status.SHIPPED,
                                                    self.Status.COMPLETED))

    @property
    def paid_amount(self):
        payments = list(self.payments.all())
        if not payments and self.paid_on_platform:
            return self.grand_total
        return sum((p.amount for p in payments), 0)

    def notes_for_picking(self) -> list[str]:
        """What the picker should see: our internal notes only."""
        return [m.body for m in self.messages.all() if m.kind == OrderMessage.Kind.INTERNAL]

    @property
    def has_batches(self) -> bool:
        """More than one batch (BrickLink "invoice" .1, .2…): some buyers want each batch packed apart."""
        return len({l.batch for l in self.lines.all()}) > 1

    @property
    def is_pickup(self) -> bool:
        """Sent to a pick-up point (Mondial Relay, parcel shop…). For now from the shipping method's name;
        later from the shipping options."""
        m = self.shipping_method.lower()
        return any(w in m for w in PICKUP_WORDS)

    @property
    def outstanding(self):
        return max(self.grand_total - self.paid_amount, 0)

    def batch_parts(self) -> list[dict]:
        """What each batch (BrickLink "invoice" .1, .2…) costs, what is paid on it and what is left.
        Order-level charges (shipping, fees, rounding) belong to batch 1. Payments recorded
        without a batch fill the batches in order."""
        lines = list(self.lines.all())
        numbers = sorted({l.batch for l in lines}) or [1]
        due = {n: sum((l.line_total for l in lines if l.batch == n), Decimal(0)) for n in numbers}
        due[numbers[0]] += self.grand_total - sum(due.values())
        paid = {n: Decimal(0) for n in numbers}
        payments = list(self.payments.all())
        loose = self.grand_total if not payments and self.paid_on_platform else Decimal(0)
        for p in payments:
            if p.batch in paid:
                paid[p.batch] += p.amount
            else:
                loose += p.amount
        parts = []
        for n in numbers:
            take = min(loose, max(due[n] - paid[n], Decimal(0)))
            loose -= take
            paid[n] += take
            parts.append({"n": n, "due": due[n], "paid": paid[n], "outstanding": max(due[n] - paid[n], Decimal(0))})
        return parts

    @property
    def unpaid_days(self) -> int:
        """Days since the order was placed (for the Unpaid badge colour)."""
        from django.utils import timezone

        return (timezone.now() - self.ordered_at).days if self.ordered_at else 0

    @property
    def unpaid_tone(self) -> str:
        """Unpaid badge: grey under 7 days, orange from 7 days, red from 14 days."""
        days = self.unpaid_days
        return "bad" if days >= 14 else "warn" if days >= 7 else "muted"

    @property
    def payment_state(self) -> str:
        """unpaid / partial / paid, from the payments recorded against the order total."""
        paid = self.paid_amount
        if paid <= 0:
            return "paid" if self.paid_on_platform else "unpaid"
        return "paid" if paid >= self.grand_total else "partial"

    @property
    def buyer_name(self):
        if self.customer_id and self.customer.name:
            return self.customer.name
        a = self.shipping_address or self.billing_address
        return a.name if a else ""

    @property
    def country_code(self) -> str:
        a = self.shipping_address or self.billing_address
        return a.country_id if a else ""

    @property
    def needs_pickup_point(self) -> bool:
        return self.is_pickup and not self.shipping_address_id

    def __str__(self):
        return f"#{self.number} {self.channel} {self.channel_order_ref}".strip()


class OrderLine(models.Model):
    order = models.ForeignKey(SalesOrder, on_delete=models.CASCADE, related_name="lines")
    lot = models.ForeignKey(Lot, null=True, blank=True, on_delete=models.PROTECT, related_name="order_lines")
    description = models.CharField(max_length=300, blank=True)
    quantity = models.PositiveIntegerField()
    unit_price = money_field(help_text="In order currency, incl. VAT as charged")
    vat_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    picked_quantity = models.PositiveIntegerField(default=0)
    short_picked = models.BooleanField(default=False, help_text="Fewer found than ordered at the last pick")
    batch = models.PositiveSmallIntegerField(default=1, help_text="Batch within the order (BrickLink, or items added later)")
    remote = models.JSONField(default=dict, blank=True,
                              help_text="The item as the platform sent it (lot id, type, number, colour, condition)")

    @property
    def remote_label(self) -> str:
        """e.g. 'P 3008 · colour 11 · N' for lines not linked to a lot."""
        r = self.remote or {}
        bits = [" ".join(filter(None, [r.get("item_type") or "", r.get("number") or r.get("sku") or ""]))]
        if r.get("color_id"):
            bits.append(f"colour {r['color_id']}")
        if r.get("condition"):
            bits.append(r["condition"])
        return " · ".join(b for b in bits if b)

    @property
    def to_pick(self) -> int:
        return max(self.quantity - self.picked_quantity, 0) if self.lot_id else 0

    @property
    def line_total(self):
        return self.unit_price * self.quantity


class PickerSettings(models.Model):
    """How one user likes the picker: order labels and how a row is confirmed."""

    class Labels(models.TextChoices):
        LETTERS = "letters", "Letters (A, B, C…)"
        NUMBERS = "numbers", "Numbers (1, 2, 3…)"

    class Confirm(models.TextChoices):
        ENTER = "enter", "Enter"
        TAB = "tab", "Tab"
        SPACE = "space", "Space"
        QUANTITY = "quantity", "Typing the quantity"

    user = models.OneToOneField("auth.User", on_delete=models.CASCADE, related_name="picker_settings")
    labels = models.CharField(max_length=10, choices=Labels.choices, default=Labels.LETTERS)
    confirm_with = models.CharField(max_length=10, choices=Confirm.choices, default=Confirm.ENTER)
    condition = models.CharField(max_length=1, blank=True, default="",
                                 help_text="Only pick lots in this condition (N or U); empty = all")
    bins = models.CharField(max_length=200, blank=True, default="",
                            help_text="Only pick from bins starting with these codes, comma separated (e.g. A, B)")
    reverse_route = models.BooleanField(default=False, help_text="Walk the bins from the last to the first")
    price_guide_market = models.CharField(max_length=10, blank=True, default="",
                                          help_text="BrickLink price guide market: empty = worldwide, a region or a country")
    inventory_columns = models.JSONField(default=list, blank=True,
                                         help_text="Inventory list columns to show, in order; empty = the default set")
    purchase_columns = models.JSONField(default=list, blank=True,
                                        help_text="Purchase line columns to show, in order; empty = the default set")

    def bin_prefixes(self) -> list[str]:
        return [p.strip().upper() for p in self.bins.split(",") if p.strip()]

    @property
    def filtered(self) -> bool:
        return bool(self.condition or self.bin_prefixes())

    def __str__(self):
        return f"Picker settings of {self.user}"


class PickSession(models.Model):
    """One walk through the shelves for one or more orders. Each order gets a letter (A, B, C...)."""

    user = models.ForeignKey("auth.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    orders = models.ManyToManyField(SalesOrder, related_name="pick_sessions")
    skipped_lots = models.JSONField(default=list, blank=True, help_text="Lots passed without picking everything")
    timings = models.JSONField(default=list, blank=True, help_text="Seconds spent per confirmed lot")
    last_step_at = models.DateTimeField(null=True, blank=True)
    paused_at = models.DateTimeField(null=True, blank=True, help_text="Left the pick screen: time away is not pick time")
    slots = models.JSONField(default=dict, blank=True,
                             help_text="order id -> place on the picking table (0 = A / 1), as chosen when selecting")

    def __str__(self):
        return f"Pick {self.pk} ({self.started_at:%d/%m %H:%M})"


class OrderLineCost(models.Model):
    """One row per stock batch an order line drew from (FIFO). Cancelling puts the same units back."""

    order_line = models.ForeignKey(OrderLine, on_delete=models.CASCADE, related_name="costs")
    batch = models.ForeignKey(StockBatch, on_delete=models.PROTECT, related_name="order_line_costs")
    quantity = models.PositiveIntegerField()
    unit_cost = money_field(null=True, blank=True)


class Payment(TimeStamped):
    order = models.ForeignKey(SalesOrder, on_delete=models.CASCADE, related_name="payments")
    provider = models.CharField(max_length=20, help_text="mollie, paypal, iban, bricklink, brickowl, stripe")
    method = models.CharField(max_length=30, blank=True)
    provider_ref = models.CharField(max_length=100, blank=True)
    currency = models.CharField(max_length=3, default="EUR")
    amount = money_field()
    fee = money_field(default=0)
    paid_at = models.DateTimeField()
    batch = models.PositiveSmallIntegerField(null=True, blank=True, help_text="Which batch this pays; empty = the order")


class OrderMessage(models.Model):
    """A message about an order: from the platform (buyer or us), or an internal note (shown while picking)."""

    class Kind(models.TextChoices):
        BUYER = "buyer", "From the buyer"
        SELLER = "seller", "From us"
        INTERNAL = "internal", "Internal note"
        FEEDBACK = "feedback", "Feedback"

    order = models.ForeignKey(SalesOrder, on_delete=models.CASCADE, related_name="messages")
    kind = models.CharField(max_length=10, choices=Kind.choices)
    author = models.CharField(max_length=100, blank=True)
    subject = models.CharField(max_length=300, blank=True)
    body = models.TextField()
    at = models.DateTimeField()
    user = models.ForeignKey("auth.User", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["at", "id"]

    def __str__(self):
        return f"{self.get_kind_display()} on #{self.order.number}"


class Shipment(TimeStamped):
    order = models.ForeignKey(SalesOrder, on_delete=models.CASCADE, related_name="shipments")
    carrier = models.CharField(max_length=50, blank=True)
    service = models.CharField(max_length=100, blank=True)
    tracking_number = models.CharField(max_length=100, blank=True)
    label_cost = money_field(null=True, blank=True)
    weight_g = models.PositiveIntegerField(null=True, blank=True)
    shipped_at = models.DateTimeField(null=True, blank=True)


class CounterBasket(TimeStamped):
    """Counter Desk (Yves 5 Dec: a till like Bricqer's Storefront): what one user is ringing up. The basket
    reserves nothing; stock is checked and taken only when the order is created."""

    user = models.OneToOneField("auth.User", on_delete=models.CASCADE, related_name="counter_basket")
    customer = models.ForeignKey(Customer, null=True, blank=True, on_delete=models.SET_NULL, related_name="+",
                                 help_text="Empty = walk-in customer")

    def __str__(self):
        return f"Counter basket of {self.user}"


class CounterLine(models.Model):
    basket = models.ForeignKey(CounterBasket, on_delete=models.CASCADE, related_name="lines")
    lot = models.ForeignKey(Lot, on_delete=models.CASCADE, related_name="+")
    quantity = models.PositiveIntegerField(default=1)
    unit_price = money_field(help_text="EUR incl. VAT, as the customer pays it")
    comment = models.CharField(max_length=200, blank=True, help_text="Note on the line, kept on the order line")
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["added_at", "id"]

    @property
    def line_total(self):
        return self.unit_price * self.quantity
