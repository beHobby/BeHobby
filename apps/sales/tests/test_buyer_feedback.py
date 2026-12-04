from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.channels.adapters.bricklink import BrickLinkAdapter
from apps.channels.tests.fakes import FakeSession
from apps.sales import feedback
from apps.sales.models import Customer, SalesOrder

RATINGS = {"meta": {"code": 200}, "data": {"user_name": "newbie", "rating": {"PRAISE": 2, "NEUTRAL": 0, "COMPLAINT": 1}}}


@pytest.fixture
def buyer(db, bl_channel):
    c = Customer.objects.create(name="Wim", channel_usernames={"bricklink": "newbie"})
    SalesOrder.objects.create(number=1, channel=bl_channel, channel_order_ref="1001", customer=c,
                              ordered_at=timezone.now() - timedelta(hours=3))
    return c


def test_feedback_is_fetched_once_a_week_and_flags_new_buyers(buyer, bl_channel):
    session = FakeSession().add("GET", r"/members/newbie/ratings$", RATINGS)
    adapter = BrickLinkAdapter(bl_channel, session=session)
    assert feedback.refresh_recent(bl_channel, adapter=adapter) == 1
    buyer.refresh_from_db()
    assert buyer.feedback["bricklink"]["praise"] == 2 and buyer.feedback["bricklink"]["complaint"] == 1
    assert feedback.refresh_recent(bl_channel, adapter=adapter) == 0  # checked this week: no second call
    assert len(session.calls) == 1
    s = feedback.summary(buyer, "bricklink")
    assert s["total"] == 3 and s["new"] and s["complaints"]


def test_order_page_shows_customer_since_and_feedback(buyer, bl_channel, client, django_user_model):
    buyer.feedback = {"bricklink": {"praise": 321, "neutral": 0, "complaint": 0, "checked": timezone.now().isoformat()}}
    buyer.save()
    client.force_login(django_user_model.objects.create_user("y", password="x", is_staff=True))
    order = SalesOrder.objects.get(customer=buyer)
    html = client.get(reverse("sales:order", args=[order.pk])).content.decode()
    assert "customer since" in html and ">321</b>" in html and "New buyer" not in html
