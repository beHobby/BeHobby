"""Local copy of the LEGO catalogue.

BrickLink ids are the master. Other marketplaces' ids (BrickOwl, Rebrickable) hang off
CatalogExternalId / ColorExternalId. The whole catalogue is mirrored and refreshed by
background jobs, so adding stock never waits for a marketplace.
"""

from django.db import models

from apps.core.models import TimeStamped


class ItemType(models.TextChoices):
    """BrickLink item types, with the one-letter codes used in WooCommerce SKUs."""

    SET = "S", "Set"
    PART = "P", "Part"
    MINIFIG = "M", "Minifig"
    INSTRUCTION = "I", "Instruction"
    GEAR = "G", "Gear"
    BOOK = "B", "Book"
    ORIGINAL_BOX = "O", "Original box"
    CATALOG = "C", "Catalog"

    @classmethod
    def from_label(cls, label: str) -> "ItemType":
        normalised = (label or "").strip().lower().replace("_", " ")
        for choice in cls:
            if choice.label.lower() == normalised:
                return choice
        aliases = {"instructions": cls.INSTRUCTION, "box": cls.ORIGINAL_BOX, "minifigure": cls.MINIFIG}
        if normalised in aliases:
            return aliases[normalised]
        raise ValueError(f"Unknown item type: {label!r}")


class Color(models.Model):
    """BrickLink colour. Id 0 means 'no colour' (sets, minifigs, instructions...)."""

    id = models.PositiveIntegerField(primary_key=True)  # BrickLink colour id
    name = models.CharField(max_length=100)
    rgb = models.CharField(max_length=6, blank=True)
    color_type = models.CharField(max_length=30, blank=True)  # Solid, Transparent, Pearl...

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return self.name


class Category(models.Model):
    id = models.PositiveIntegerField(primary_key=True)  # BrickLink category id
    name = models.CharField(max_length=200)
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL)

    class Meta:
        ordering = ["name"]
        verbose_name_plural = "categories"

    def __str__(self):
        return self.name

    def chain(self) -> list["Category"]:
        """This category and its parents, top first (Sets › Star Wars › Episode 4/5/6 shows as [Star Wars, ...])."""
        out, seen, cat = [], set(), self
        while cat is not None and cat.pk not in seen:
            out.insert(0, cat)
            seen.add(cat.pk)
            cat = cat.parent
        return out


class CatalogItem(TimeStamped):
    class Source(models.TextChoices):
        BRICKLINK = "bricklink"
        REBRICKABLE = "rebrickable"
        BRICKSET = "brickset"
        IMPORT = "import"  # seen first in an import, details still to be filled by the catalogue jobs
        PENDING = "pending"  # named by an order or scan, every source failed so far; retried automatically

    item_type = models.CharField(max_length=1, choices=ItemType.choices)
    number = models.CharField(max_length=60, help_text="BrickLink item number, e.g. 75367-1 or 3001")
    name = models.CharField(max_length=300, blank=True)
    category = models.ForeignKey(Category, null=True, blank=True, on_delete=models.SET_NULL)
    year_released = models.PositiveSmallIntegerField(null=True, blank=True)
    weight_g = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    dimensions = models.CharField(max_length=50, blank=True, help_text="BrickLink size in studs or cm, e.g. 2 x 4 x 1")
    ean = models.CharField(max_length=20, blank=True)
    # Brickset's theme for sets (Icons / Botanical Collection): BrickLink files a set under one
    # category only, so the theme a shop shows comes from Brickset.
    theme = models.CharField(max_length=100, blank=True)
    subtheme = models.CharField(max_length=100, blank=True)
    theme_group = models.CharField(max_length=100, blank=True)
    theme_checked_at = models.DateTimeField(null=True, blank=True, help_text="Last Brickset lookup, found or not")
    is_obsolete = models.BooleanField(default=False)
    renamed_to = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="renamed_from",
        help_text="Set when BrickLink renumbers an item; lots are re-linked to the new item.",
    )
    source = models.CharField(max_length=20, choices=Source.choices, default=Source.BRICKLINK)
    last_seen_at = models.JSONField(default=dict, blank=True, help_text="{source: iso timestamp}")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["item_type", "number"], name="catalog_item_unique_type_number")
        ]
        ordering = ["item_type", "number"]

    def __str__(self):
        return f"{self.get_item_type_display()} {self.number}"

    @property
    def label(self) -> str:
        """How shop owners know the item, like Bricqer: 'Part 3001', 'Minifig sw0001a', 'Set 10365-1' (Yves 6 Dec)."""
        return f"{self.get_item_type_display()} {self.number}"

    @property
    def sku(self) -> str:
        """WooCommerce product SKU: type letter + BrickLink number (S75367-1, P3001)."""
        return f"{self.item_type}{self.number}"


class CatalogExternalId(models.Model):
    class Marketplace(models.TextChoices):
        BRICKOWL = "brickowl"
        REBRICKABLE = "rebrickable"
        BRICKSET = "brickset"
        LEGO = "lego"  # LEGO element / design id

    item = models.ForeignKey(CatalogItem, on_delete=models.CASCADE, related_name="external_ids")
    color = models.ForeignKey(Color, null=True, blank=True, on_delete=models.CASCADE)
    marketplace = models.CharField(max_length=20, choices=Marketplace.choices)
    external_id = models.CharField(max_length=60)
    source = models.CharField(max_length=30, blank=True)  # rebrickable_dump, brickowl_lookup, manual
    verified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            # One item can have several ids on a marketplace (BrickOwl has more than one BOID for
            # some BrickLink numbers), but each id is stored once per item and colour.
            models.UniqueConstraint(
                fields=["item", "color", "marketplace", "external_id"],
                name="catalog_external_id_unique",
                nulls_distinct=False,
            )
        ]


class ColorExternalId(models.Model):
    color = models.ForeignKey(Color, on_delete=models.CASCADE, related_name="external_ids")
    marketplace = models.CharField(max_length=20, choices=CatalogExternalId.Marketplace.choices)
    external_id = models.CharField(max_length=30)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["color", "marketplace"], name="color_external_id_unique")
        ]


class CatalogInventory(models.Model):
    """What a set (or minifig) contains. Feeds part-outs and part-out value."""

    parent = models.ForeignKey(CatalogItem, on_delete=models.CASCADE, related_name="contents")
    child = models.ForeignKey(CatalogItem, on_delete=models.CASCADE, related_name="contained_in")
    color = models.ForeignKey(Color, on_delete=models.PROTECT)
    quantity = models.PositiveIntegerField()
    is_extra = models.BooleanField(default=False)
    is_counterpart = models.BooleanField(default=False)
    is_alternate = models.BooleanField(default=False)
    fetched_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["parent", "child", "color", "is_extra", "is_counterpart", "is_alternate"],
                name="catalog_inventory_unique",
            )
        ]

