# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The test gateway: an online gateway for every rule of the module that never calls outside.

Every provider of ``ONLINE_GATEWAY_PROVIDERS`` calls its payment provider when an order is placed, so the order e-mail
flows of an online payment (placed and unpaid, then confirmed, or canceled unpaid) could not run on a stack without
network. The test gateway leaves the payment pending; the admin confirm and cancel paths move the order on. It exists
only while ``CHECKOUT_TEST_GATEWAY`` is on, and never in production: not offered, not accepted on a cart, not
dispatched when an order is placed.

This file holds the gate; the three order e-mail flows are in ``test_offline_test_gateway_mail.py`` (extra
``email``). Both go over the HTTP API, as a BDD suite drives them, with every Python-level network connection refused.
"""

import socket

import pytest
from django.test import override_settings
from rest_framework.test import APIClient

from django_checkout import settings as checkout_settings
from django_checkout.domain.payment_provider.test_gateway_payment_provider import (
    TestGatewayDisabled as GatewayDisabled,  # aliased: pytest would collect a name that starts with "Test"
)
from django_checkout.enums import ONLINE_GATEWAY_PROVIDERS, PaymentProvider
from django_checkout.models import Order, PaymentMethod
from tests.test_cart_fee_settling_method import BUYER, _method, _shipping
from tests.test_gratis_stock import (  # noqa: F401 - fixtures
    TRIGGER_SKU,
    catalog,
    coffee_in_stock,
    pim_channel,
    priced_catalog,
    supplier,
)

CODE = "test_gateway"
pytestmark = [pytest.mark.django_db, pytest.mark.urls("django_checkout.urls")]


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Any outside call fails the test (the database speaks through libpq, not through Python sockets)."""

    def refuse(*args, **kwargs):
        raise AssertionError("the test gateway opened a network connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


@pytest.fixture
def gateway_on(monkeypatch):
    monkeypatch.setattr(checkout_settings, "CHECKOUT_TEST_GATEWAY", True)


@pytest.fixture
def staff(admin_user):
    """The CMS: a staff user's JWT, a client of its own next to the storefront's."""
    client = APIClient()
    client.force_authenticate(user=admin_user)
    return client


@pytest.fixture
def shop(channel, priced_catalog, coffee_in_stock):  # noqa: F811
    _shipping(channel, "courier", "10.00")
    _method(channel, CODE, PaymentProvider.TEST_GATEWAY)
    return channel


def _url(channel, tail: str) -> str:
    return f"/api/checkout/v2/{channel.idx}/{tail}"


def _admin_url(channel, tail: str) -> str:
    return f"/api/checkout/v2/admin/{channel.idx}/{tail}"


def _cart_paying_with(client, channel, code: str = CODE) -> tuple[str, dict]:
    """The storefront's steps: cart, addresses, shipping, payment. Returns the cart id and the payment answer."""
    created = client.post(
        _url(channel, "carts/"),
        {"items": [{"sku": TRIGGER_SKU, "quantity": 1}], "currency_code": "EUR", "language_code": "en"},
        format="json",
    )
    assert created.status_code == 201, created.content
    cart_id = created.json()["cart_id"]
    for tail, body in (
        ("addresses/", {"billing_address": BUYER, "shipping_address": BUYER}),
        ("shipping/", {"code": "courier"}),
    ):
        answer = client.patch(_url(channel, f"carts/{cart_id}/{tail}"), body, format="json")
        assert answer.status_code == 200, answer.content
    paid = client.patch(_url(channel, f"carts/{cart_id}/payment/"), {"code": code}, format="json")
    assert paid.status_code == 200, paid.content
    return cart_id, paid.json()


def test_counts_as_an_online_gateway():
    assert PaymentProvider.TEST_GATEWAY in ONLINE_GATEWAY_PROVIDERS


@pytest.mark.usefixtures("shop")
class TestTheGate:
    """Off by default, and never in production: the gate holds where methods are listed and where they are used."""

    @pytest.fixture(params=["off by default", "on in production"])
    def closed(self, request, monkeypatch):
        if request.param == "on in production":
            monkeypatch.setattr(checkout_settings, "CHECKOUT_TEST_GATEWAY", True)
            with override_settings(ENVIRONMENT="production"):
                yield
        else:
            yield

    def test_it_is_off_by_default(self):
        assert checkout_settings.CHECKOUT_TEST_GATEWAY is False

    @pytest.mark.usefixtures("closed")
    def test_not_offered(self, auth_api_client, channel):
        cart_id, _ = _cart_paying_with(auth_api_client, channel, code="none")

        listed = auth_api_client.get(_url(channel, f"carts/{cart_id}/payment-methods/"))

        assert listed.status_code == 200, listed.content
        assert CODE not in [method["code"] for method in listed.json()]

    @pytest.mark.usefixtures("closed")
    def test_not_accepted_on_a_cart_and_no_order_is_placed(self, auth_api_client, channel):
        cart_id, cart = _cart_paying_with(auth_api_client, channel)
        assert cart["validation_status"] == "invalid"
        auth_api_client.raise_request_exception = False  # an invalid cart is refused with the v2 500

        placed = auth_api_client.post(_url(channel, "orders/"), {"cart_id": cart_id}, format="json")

        assert placed.status_code != 201
        assert not Order.objects.exists()

    @pytest.mark.usefixtures("closed")
    def test_never_dispatched_when_an_order_is_placed(self, channel):
        """The last line, for a cart stored while the gateway was on: placing the order resolves the provider."""
        with pytest.raises(GatewayDisabled):
            PaymentMethod.objects.get(channel=channel, code=CODE).get_provider()

    @pytest.mark.usefixtures("gateway_on")
    def test_offered_while_on(self, auth_api_client, channel):
        cart_id, cart = _cart_paying_with(auth_api_client, channel)

        listed = auth_api_client.get(_url(channel, f"carts/{cart_id}/payment-methods/"))

        assert CODE in [method["code"] for method in listed.json()]
        assert cart["validation_status"] == "valid"

    @pytest.mark.parametrize("value", ["1", "true", 1])
    def test_only_true_turns_it_on(self, monkeypatch, channel, value):
        monkeypatch.setattr(checkout_settings, "CHECKOUT_TEST_GATEWAY", value)

        with pytest.raises(GatewayDisabled):
            PaymentMethod.objects.get(channel=channel, code=CODE).get_provider()
