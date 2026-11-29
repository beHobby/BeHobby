import base64
import hashlib
import hmac
from decimal import Decimal
from urllib.parse import quote

import pytest

from apps.channels.adapters.bricklink import BrickLinkAdapter, oauth_header
from apps.channels.http import BudgetExceeded, ChannelUnavailable
from apps.channels.models import ApiCall, Channel

from .fakes import FakeSession, timeout

CREDS = {"consumer_key": "ck", "consumer_secret": "cs", "token_value": "tv", "token_secret": "ts"}

INVENTORY = {"meta": {"code": 200}, "data": [
    {"inventory_id": 501, "item": {"no": "75367-1", "type": "SET"}, "color_id": 0, "quantity": 3,
     "new_or_used": "U", "completeness": "C", "unit_price": "499.9900"},
    {"inventory_id": 502, "item": {"no": "3001", "type": "PART"}, "color_id": 11, "quantity": 90,
     "new_or_used": "U", "completeness": "X", "unit_price": "0.0500"},
    {"inventory_id": 503, "item": {"no": "3003", "type": "PART"}, "color_id": 5, "quantity": 7,
     "new_or_used": "N", "unit_price": "0.1000"},
]}


def test_oauth_signature_follows_oauth_1a():
    header = oauth_header("GET", "https://api.bricklink.com/api/store/v1/orders", {"direction": "in"}, CREDS,
                          nonce="abc", timestamp="1700000000")
    params = ("direction=in&oauth_consumer_key=ck&oauth_nonce=abc&oauth_signature_method=HMAC-SHA1"
              "&oauth_timestamp=1700000000&oauth_token=tv&oauth_version=1.0")
    base = "GET&" + quote("https://api.bricklink.com/api/store/v1/orders", safe="") + "&" + quote(params, safe="")
    expected = base64.b64encode(hmac.new(b"cs&ts", base.encode(), hashlib.sha1).digest()).decode()
    assert f'oauth_signature="{quote(expected, safe="")}"' in header
    assert header.startswith("OAuth ")


def test_inventory_is_translated_to_our_terms(bl_channel):
    session = FakeSession().add("GET", r"/inventories$", INVENTORY)
    lots = BrickLinkAdapter(bl_channel, session=session).fetch_inventory()
    assert [(l.external_id, l.item_type, l.number, l.color_id, l.condition, l.completeness, l.quantity) for l in lots] == [
        ("501", "S", "75367-1", 0, "U", "C", 3),
        ("502", "P", "3001", 11, "U", "", 90),
        ("503", "P", "3003", 5, "N", "", 7),
    ]
    assert lots[0].price == Decimal("499.9900")
    assert session.calls[0]["headers"]["Authorization"].startswith("OAuth ")
    assert ApiCall.objects.filter(channel=bl_channel, service="bricklink").count() == 1


def test_push_sends_the_delta_to_reach_an_absolute_quantity(bl_channel, stock):
    session = (FakeSession()
               .add("GET", r"/inventories/502$", {"meta": {"code": 200}, "data": {"inventory_id": 502, "quantity": 90}})
               .add("PUT", r"/inventories/502$", {"meta": {"code": 200}, "data": {}}))
    BrickLinkAdapter(bl_channel, session=session).push(stock["part"], "502", 100, Decimal("0.05"))
    assert session.calls[-1]["json"] == {"unit_price": "0.0500", "quantity": "+10"}


def test_platform_down_marks_channel_and_raises(bl_channel):
    session = FakeSession().add("GET", r"/inventories$", raises=timeout())
    with pytest.raises(ChannelUnavailable):
        BrickLinkAdapter(bl_channel, session=session).fetch_inventory()
    bl_channel.refresh_from_db()
    assert bl_channel.status == Channel.Status.DOWN
    assert "timed out" in bl_channel.last_error


def test_server_error_counts_as_unavailable(bl_channel):
    session = FakeSession().add("GET", r"/inventories$", {"meta": {"code": 503}}, status=503)
    with pytest.raises(ChannelUnavailable):
        BrickLinkAdapter(bl_channel, session=session).fetch_inventory()


def test_daily_budget_stops_calls_before_they_are_made(bl_channel):
    bl_channel.daily_call_budget = 2
    bl_channel.save()
    session = FakeSession().add("GET", r"/inventories$", INVENTORY)
    adapter = BrickLinkAdapter(bl_channel, session=session)
    adapter.fetch_inventory()
    adapter.fetch_inventory()
    with pytest.raises(BudgetExceeded):
        adapter.fetch_inventory()
    assert len(session.calls) == 2
    bl_channel.refresh_from_db()
    assert bl_channel.status == Channel.Status.DEGRADED
