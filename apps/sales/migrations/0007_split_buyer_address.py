"""BrickLink / BrickOwl orders: their one address becomes the billing address; for a pick-up point the
shipping address is emptied until the point is known (same rule as the importer)."""
from django.db import migrations

PICKUP_WORDS = ("pick-up", "pickup", "pick up", "relay", "relais", "point", "parcel shop", "parcelshop",
                "locker", "servicepunt", "afhaalpunt")


def forward(apps, schema_editor):
    SalesOrder = apps.get_model("sales", "SalesOrder")
    qs = SalesOrder.objects.filter(channel__kind__in=["bricklink", "brickowl"], billing_address__isnull=True,
                                   shipping_address__isnull=False)
    for order in qs:
        order.billing_address_id = order.shipping_address_id
        if any(w in order.shipping_method.lower() for w in PICKUP_WORDS) and not order.pickup_point_id:
            order.shipping_address_id = None
        order.save(update_fields=["billing_address", "shipping_address"])


class Migration(migrations.Migration):
    dependencies = [("sales", "0006_payment_batch"), ("sales_channels", "0001_initial")]
    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
