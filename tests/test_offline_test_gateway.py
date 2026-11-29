# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The test gateway: an online gateway for every rule of the module that never calls outside.

Every provider of ``ONLINE_GATEWAY_PROVIDERS`` calls its payment provider when an order is placed, so the order e-mail
flows of an online payment (placed and unpaid, then confirmed, or canceled unpaid) could not run on a stack without
network. The test gateway leaves the payment pending; the admin confirm and cancel paths move the order on. It exists
only while ``CHECKOUT_TEST_GATEWAY`` is ``True`` and ``ENVIRONMENT`` is a test environment: otherwise not offered,
not accepted on a cart, not dispatched when an order is placed.

This file holds the gate; the three order e-mail flows are in ``test_offline_test_gateway_mail.py`` (extra
``email``). Both go over the HTTP API, as a BDD suite drives them, with every Python-level network connection refused.
"""

import socket

import pytest
from django.core.checks import Tags, run_checks
from rest_framework.test import APIClient

from django_checkout import settings as checkout_settings
from django_checkout.domain.payment_provider.test_gateway_payment_provider import (
    TEST_GATEWAY_ENVIRONMENTS,
)
from django_checkout.domain.payment_provider.test_gateway_payment_provider import (
    TestGatewayDisabled as GatewayDisabled,  # aliased: pytest would collect a name that starts with "Test"
)
from django_checkout.enums import ONLINE_GATEWAY_PROVIDERS, PaymentProvider
from django_checkout.models import Order, PaymentIntent, PaymentMethod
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


@pytest.fixture(autouse=True)
def v2_errors(settings):
    """The service's v2 handler formats the refusals, as in a deploy."""
    settings.REST_FRAMEWORK = {
        **settings.REST_FRAMEWORK,
        "EXCEPTION_HANDLER": "django_utils.api.v2_errors.v2_exception_handler",
    }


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


CLOSED = {
    "off by default": {},
    **{f"setting {value!r}": {"setting": value} for value in ("1", "true", 1)},
    **{
        f"environment {env!r}": {"setting": True, "environment": env}
        for env in ("production", "Production", "PRODUCTION", "prod", "production ", "live", "staging", None)
    },
    "no environment": {"setting": True, "environment": "missing"},
}


@pytest.fixture(params=list(CLOSED))
def closed(request, monkeypatch, settings):
    """Every way the gate stays shut: the setting off or not exactly True, or an environment outside the allowlist."""
    case = CLOSED[request.param]
    if "setting" in case:
        monkeypatch.setattr(checkout_settings, "CHECKOUT_TEST_GATEWAY", case["setting"])
    if case.get("environment") == "missing":
        del settings.ENVIRONMENT
    elif "environment" in case:
        settings.ENVIRONMENT = case["environment"]


@pytest.mark.usefixtures("shop")
class TestTheGate:
    """Off by default, on only in a test environment: it holds where methods are listed, accepted and dispatched."""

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

        placed = auth_api_client.post(_url(channel, "orders/"), {"cart_id": cart_id}, format="json")

        assert placed.status_code == 409, placed.content
        assert placed.json()["error"] == "PAYMENT_OPTION_NOT_SELECTED"
        assert not Order.objects.exists()

    @pytest.mark.usefixtures("closed")
    def test_never_dispatched(self, channel):
        with pytest.raises(GatewayDisabled):
            PaymentMethod.objects.get(channel=channel, code=CODE).get_provider()

    @pytest.mark.parametrize("environment", sorted(TEST_GATEWAY_ENVIRONMENTS))
    @pytest.mark.usefixtures("gateway_on")
    def test_on_in_every_test_environment(self, auth_api_client, channel, settings, environment):
        settings.ENVIRONMENT = environment
        cart_id, cart = _cart_paying_with(auth_api_client, channel)

        listed = auth_api_client.get(_url(channel, f"carts/{cart_id}/payment-methods/"))

        assert CODE in [method["code"] for method in listed.json()]
        assert cart["validation_status"] == "valid"


@pytest.mark.usefixtures("shop")
class TestACartStoredWhileTheGateWasOn:
    """The gate shut between the payment step and the order: refused as a cart that cannot be ordered, nothing made."""

    @pytest.fixture
    def stored_cart(self, auth_api_client, channel, monkeypatch) -> str:
        monkeypatch.setattr(checkout_settings, "CHECKOUT_TEST_GATEWAY", True)
        cart_id, cart = _cart_paying_with(auth_api_client, channel)
        assert cart["validation_status"] == "valid"
        monkeypatch.setattr(checkout_settings, "CHECKOUT_TEST_GATEWAY", False)
        return cart_id

    def test_v2_answers_409(self, auth_api_client, channel, stored_cart):
        placed = auth_api_client.post(_url(channel, "orders/"), {"cart_id": stored_cart}, format="json")

        assert placed.status_code == 409, placed.content
        assert placed.json()["error"] == "PAYMENT_OPTION_NOT_SELECTED"
        assert not Order.objects.exists() and not PaymentIntent.objects.exists()

    def test_v1_answers_403(self, auth_api_client, channel, stored_cart):
        placed = auth_api_client.post(
            f"/api/checkout/v1/{channel.idx}/orders/", {"cart_id": stored_cart}, format="json"
        )

        assert placed.status_code == 403, placed.content
        assert placed.json()["meta"]["status"] == "PAYMENT_OPTION_NOT_SELECTED"
        assert not Order.objects.exists() and not PaymentIntent.objects.exists()


class TestTheSystemCheck:
    """``django_checkout.W003``: the setting on where the environment keeps the gateway off. Reads no database."""

    def _warnings(self) -> list:
        return [m for m in run_checks(tags=[Tags.security]) if m.id == "django_checkout.W003"]

    @pytest.mark.parametrize("environment", ["production", "prod", "staging", None])
    def test_warns_outside_the_test_environments(self, monkeypatch, settings, environment):
        monkeypatch.setattr(checkout_settings, "CHECKOUT_TEST_GATEWAY", True)
        settings.ENVIRONMENT = environment

        assert len(self._warnings()) == 1

    @pytest.mark.parametrize(("setting", "environment"), [(True, "test"), (False, "production"), (False, None)])
    def test_silent_otherwise(self, monkeypatch, settings, setting, environment):
        monkeypatch.setattr(checkout_settings, "CHECKOUT_TEST_GATEWAY", setting)
        settings.ENVIRONMENT = environment

        assert self._warnings() == []


@pytest.mark.usefixtures("shop")
def test_an_unknown_payment_code_is_refused_the_same_way(auth_api_client, channel):
    """The same refusal covers a code no method of the channel has: it answered the v2 500 before."""
    cart_id, _ = _cart_paying_with(auth_api_client, channel, code="none")

    placed = auth_api_client.post(_url(channel, "orders/"), {"cart_id": cart_id}, format="json")

    assert placed.status_code == 409, placed.content
    assert placed.json()["error"] == "PAYMENT_OPTION_NOT_SELECTED"
    assert not Order.objects.exists()
