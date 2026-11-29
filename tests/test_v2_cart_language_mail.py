# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The order e-mail of a v2 cart whose language changed goes out in the new language.

Apart from ``test_v2_cart_language.py``: ``order_mail_support`` skips the module where the extra ``email`` lacks the
order e-mails, and the cart language tests must run there too.
"""

import pytest

from django_checkout.enums import OrderMailKind, OrderMailStatus
from django_checkout.models import Order, OrderMail
from django_checkout.worker.order_mail_tasks import send_order_mail
from tests.order_mail_support import email_channel, enqueued, on_commit
from tests.test_v2_cart_language import (  # noqa: F401 - fixtures
    _change_language,
    _clear_throttle_cache,
    _full_cart,
    _url,
    catalog,
    client,
    coffee_in_stock,
    customer_client,
    methods,
    pim_channel,
    priced_catalog,
    shop,
    supplier,
    v2_errors,
)

__all__ = ["client", "email_channel", "enqueued", "on_commit"]  # fixtures

pytestmark = [pytest.mark.django_db, pytest.mark.urls("django_checkout.urls")]


@pytest.mark.usefixtures("shop", "email_channel")
def test_the_confirmation_of_an_order_placed_after_a_change_is_in_the_new_language(
    client,
    channel,
    enqueued,
    on_commit,
    settings,
):
    settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
    cart_id = _full_cart(client, channel, language_code="en")
    _change_language(client, channel, cart_id, language_code="pl")

    with on_commit():
        placed = client.post(_url(channel, "orders/"), {"cart_id": cart_id}, format="json")

    assert placed.status_code == 201, placed.content
    order = Order.objects.get(order_id=placed.json()["order_id"])
    row = OrderMail.objects.get(order=order, kind=OrderMailKind.CONFIRMATION)
    send_order_mail.push_request(retries=0)
    try:
        send_order_mail.run(row.pk, None)
    finally:
        send_order_mail.pop_request()
    row.refresh_from_db()
    assert (row.status, row.language) == (OrderMailStatus.SENT, "pl")
