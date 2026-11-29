"""Show the shape of a channel's API answers, without any values.

Prints field names and value types only (no names, addresses, prices or ids), so the
output can be shared safely to check that the adapters read the right fields.
"""

from django.core.management.base import BaseCommand

from apps.channels.adapters import adapter_for
from apps.channels.models import Channel

from ._common import get_channel


def shape(value, depth=0):
    if depth > 4:
        return "..."
    if isinstance(value, dict):
        return {k: shape(v, depth + 1) for k, v in sorted(value.items())}
    if isinstance(value, list):
        return [shape(value[0], depth + 1), f"({len(value)} items)"] if value else []
    return type(value).__name__


class Command(BaseCommand):
    help = "Print the field names (never the values) of a channel's inventory and order answers."

    def add_arguments(self, parser):
        parser.add_argument("channel")

    def handle(self, *args, channel, **options):
        import json

        ch = get_channel(channel)
        a = adapter_for(ch)
        samples = {}
        if ch.kind == Channel.Kind.BRICKLINK:
            samples["inventories"] = a._call("GET", "/inventories")
            orders = a._call("GET", "/orders", {"direction": "in"}) or []
            samples["orders"] = orders
            if orders:
                oid = orders[0]["order_id"]
                samples["order"] = a._call("GET", f"/orders/{oid}", label="/orders/{id}")
                samples["order_items"] = a._call("GET", f"/orders/{oid}/items", label="/orders/{id}/items")
        elif ch.kind == Channel.Kind.BRICKOWL:
            samples["inventory_list"] = a._get("/inventory/list")
            samples["color_list"] = a._get("/catalog/color_list")
            samples["id_lookup_part_3001"] = a._get("/catalog/id_lookup", id="3001", type="Part", id_type="bl_item_no")
            samples["id_lookup_set_75367-1"] = a._get("/catalog/id_lookup", id="75367-1", type="Set",
                                                      id_type="bl_item_no")
            orders = a._get("/order/list", list_type="store", limit=5) or []
            samples["order_list"] = orders
            if orders:
                oid = orders[0]["order_id"] if isinstance(orders, list) else None
                if oid:
                    samples["order_view"] = a._get("/order/view", order_id=oid)
                    samples["order_items"] = a._get("/order/items", order_id=oid)
        elif ch.kind == Channel.Kind.WOOCOMMERCE:
            r = a.transport.request("GET", a.api + "/products", params={"per_page": 1, "type": "variable"},
                                    auth=a.auth, endpoint_label="/products")
            products = r.json()
            samples["products"] = products
            if products:
                pid = products[0]["id"]
                samples["variations"] = a.transport.request(
                    "GET", f"{a.api}/products/{pid}/variations", params={"per_page": 1}, auth=a.auth,
                    endpoint_label="/products/{id}/variations").json()
            samples["orders"] = a.transport.request("GET", a.api + "/orders", params={"per_page": 1}, auth=a.auth,
                                                    endpoint_label="/orders").json()
        self.stdout.write(json.dumps({k: shape(v) for k, v in samples.items()}, indent=1))
