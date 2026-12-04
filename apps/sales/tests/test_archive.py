import pytest
from django.urls import reverse
from django.utils import timezone

from apps.sales.models import Customer, SalesOrder


@pytest.fixture
def staff(client, django_user_model):
    client.force_login(django_user_model.objects.create_user("y", password="x", is_staff=True))
    return client


def test_archive_tabs_per_status(staff, bl_channel):
    S = SalesOrder.Status
    now = timezone.now()
    mk = lambda n, **kw: SalesOrder.objects.create(number=n, channel=bl_channel, channel_order_ref=str(9000 + n),
                                                   ordered_at=now, customer=Customer.objects.create(name=f"Buyer {n}"), **kw)
    mk(1, status=S.COMPLETED)
    mk(2, status=S.SHIPPED)
    mk(3, status=S.CANCELLED)
    mk(4, status=S.TO_PICK)  # still open: never in the archive
    mk(5, status=S.PURGED)
    page = staff.get(reverse("sales:archive")).content.decode()  # opens on Shipped
    assert "#9002" in page and "#9001" not in page and "Archived" not in page
    assert "#9001" in staff.get(reverse("sales:archive") + "?tab=completed").content.decode()
    assert "#9003" in staff.get(reverse("sales:archive") + "?tab=cancelled").content.decode()
    purged = staff.get(reverse("sales:archive") + "?tab=purged").content.decode()
    assert "#9005" in purged and "#9003" not in purged
    everything = staff.get(reverse("sales:archive") + "?tab=all&q=Buyer").content.decode()
    assert "#9001" in everything and "#9005" in everything and "#9004" not in everything
    assert "#9003" in staff.get(reverse("sales:archive") + "?tab=all&q=9003").content.decode()


def test_an_archived_order_can_come_back(staff, bl_channel):
    o = SalesOrder.objects.create(number=5, channel=bl_channel, channel_order_ref="5", ordered_at=timezone.now(),
                                  archived_at=timezone.now())
    staff.post(reverse("sales:order_action", args=[o.pk]), {"action": "unarchive"})
    o.refresh_from_db()
    assert o.archived_at is None
