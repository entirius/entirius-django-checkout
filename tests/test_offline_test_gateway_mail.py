# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The order e-mail flows of an online payment, offline, with the test gateway (``test_offline_test_gateway.py``).

Placed: unpaid, pending payment, no e-mail. Confirmed by staff: one confirmation, the payment still pending (the
gateway marks nothing paid). Canceled unpaid: no e-mail.
"""

import pytest

from django_checkout.enums import OrderMailKind, OrderStatus, PaymentIntentStatus
from django_checkout.models import OrderMail, PaymentIntent
from tests.order_mail_support import enqueued, on_commit
from tests.test_gratis_stock import catalog, coffee_in_stock, pim_channel, priced_catalog, supplier
from tests.test_offline_test_gateway import (
    CODE,
    _admin_url,
    _cart_paying_with,
    _url,
    gateway_on,
    no_network,
    shop,
    staff,
)

__all__ = [  # fixtures
    "catalog",
    "coffee_in_stock",
    "enqueued",
    "gateway_on",
    "no_network",
    "on_commit",
    "pim_channel",
    "priced_catalog",
    "shop",
    "staff",
    "supplier",
]

pytestmark = [pytest.mark.django_db, pytest.mark.urls("django_checkout.urls")]


def _place(client, channel, on_commit) -> dict:
    cart_id, _ = _cart_paying_with(client, channel)
    with on_commit():
        placed = client.post(_url(channel, "orders/"), {"cart_id": cart_id}, format="json")
    assert placed.status_code == 201, placed.content
    return placed.json()


def _mail_kinds(placed: dict) -> list[str]:
    return sorted(OrderMail.objects.filter(order__order_id=placed["order_id"]).values_list("kind", flat=True))


@pytest.mark.usefixtures("gateway_on", "shop")
class TestTheThreeOnlinePaymentFlows:
    def test_placed_the_order_awaits_payment_and_gets_no_mail(self, auth_api_client, channel, enqueued, on_commit):
        placed = _place(auth_api_client, channel, on_commit)

        assert placed["order_status"] == OrderStatus.UNPAID
        assert not placed["redirect_url"] and "payment_error" not in placed
        intent = PaymentIntent.objects.get(order__order_id=placed["order_id"])
        assert (intent.code, intent.payment_status) == (CODE, PaymentIntentStatus.PENDING)
        assert _mail_kinds(placed) == [] and enqueued == []

    def test_confirmed_by_the_admin_the_order_gets_its_confirmation(
        self, auth_api_client, staff, channel, enqueued, on_commit
    ):
        placed = _place(auth_api_client, channel, on_commit)
        pretty_id = placed["order_pretty_id"]

        with on_commit():
            answer = staff.patch(
                _admin_url(channel, f"orders/{pretty_id}/status/"), {"status": "confirmed"}, format="json"
            )

        assert answer.status_code == 200, answer.content
        assert answer.json()["status"] == OrderStatus.CONFIRMED
        assert _mail_kinds(placed) == [OrderMailKind.CONFIRMATION] and len(enqueued) == 1
        # The gateway marks nothing paid: the payment stays as the placement left it.
        assert (
            PaymentIntent.objects.get(order__order_id=placed["order_id"]).payment_status == PaymentIntentStatus.PENDING
        )

    def test_canceled_unpaid_the_order_gets_no_mail(self, auth_api_client, staff, channel, enqueued, on_commit):
        placed = _place(auth_api_client, channel, on_commit)

        with on_commit():
            answer = staff.post(_admin_url(channel, f"orders/{placed['order_pretty_id']}/cancel/"), format="json")

        assert answer.status_code == 200, answer.content
        assert answer.json()["status"] == OrderStatus.CANCELED
        assert _mail_kinds(placed) == [] and enqueued == []
