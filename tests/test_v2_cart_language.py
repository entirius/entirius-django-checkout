# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A v2 cart follows the visitor's language.

A cart stores a language at creation. The method lists ignored the ``?language=`` the storefront sends and always
answered in the stored one, ``PATCH items`` could not change it, and the cart did not say which language it had: a
visitor who switched language kept the method names, the order and its e-mails of the first one. A language the
channel does not have was stored as sent and named nothing.

Now: a language is one of the channel's (any case) or it is not used: creation falls back to the channel default, a
``PATCH items`` keeps the stored one, a list or a cart read shows the stored one. Every cart response states the
stored ``language_code``; ``PATCH items`` with ``language_code`` changes it and nothing else; ``?language=`` on the
lists and the cart reads changes only what is shown.

The channel here: default English, Polish as well; German exists in the system but not on the channel.
"""

import pytest
from django.core.cache import cache
from rest_framework.test import APIClient

from django_checkout.enums import OrderMailKind, OrderMailStatus
from django_checkout.models import Cart, Order, OrderMail, PaymentMethod, ShippingMethod
from django_checkout.worker.order_mail_tasks import send_order_mail
from tests.order_mail_support import email_channel, enqueued, on_commit
from tests.test_cart_fee_settling_method import BUYER
from tests.test_gratis_stock import (  # noqa: F401 - fixtures
    TRIGGER_SKU,
    catalog,
    coffee_in_stock,
    pim_channel,
    priced_catalog,
    supplier,
)
from tests.test_v2_order_code_usage import CODE, code_rule, methods

__all__ = ["email_channel", "enqueued", "methods", "on_commit"]  # fixtures

pytestmark = [pytest.mark.django_db, pytest.mark.urls("django_checkout.urls")]

UNSUPPORTED = ["de", "xx", "__"]  # German exists but is not the channel's; the others are no language at all
DELIVERY_POINT = {"code": "WAW123", "name": "Locker", "address": "Main 1", "city": "Warsaw", "postcode": "00-001"}
NAMES = {
    "en": {"courier": "Courier", "transfer": "Bank transfer"},
    "pl": {"courier": "Kurier", "transfer": "Przelew"},
}


@pytest.fixture(autouse=True)
def _clear_throttle_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def v2_errors(settings):
    """The service's v2 handler formats the refusals, as in a deploy."""
    settings.REST_FRAMEWORK = {
        **settings.REST_FRAMEWORK,
        "EXCEPTION_HANDLER": "django_utils.api.v2_errors.v2_exception_handler",
    }


@pytest.fixture
def shop(channel, priced_catalog, coffee_in_stock, methods):  # noqa: F811
    """A kilo of coffee, a courier and a bank transfer named in English and Polish, a 10 % code."""
    from django_regional.models import Language

    polish, _ = Language.objects.get_or_create(iso2="pl", defaults={"iso3": "pol", "name_en": "Polish"})
    Language.objects.get_or_create(iso2="de", defaults={"iso3": "deu", "name_en": "German"})
    channel.languages.add(polish)
    for code in ("courier", "transfer"):
        model = ShippingMethod if code == "courier" else PaymentMethod
        model.objects.filter(channel=channel, code=code).update(
            name_t9n={language: names[code] for language, names in NAMES.items()}
        )
    code_rule(channel)
    return channel


@pytest.fixture
def customer_client(api_key, customer):
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=api_key.key)
    client.force_authenticate(user=customer.user)
    return client


@pytest.fixture(params=["guest", "customer"])
def client(request, auth_api_client):
    """The storefront as a guest (channel key) and as a signed-in customer (key and JWT)."""
    return auth_api_client if request.param == "guest" else request.getfixturevalue("customer_client")


def _url(channel, tail: str) -> str:
    return f"/api/checkout/v2/{channel.idx}/{tail}"


def _create(client, channel, **language) -> dict:
    created = client.post(
        _url(channel, "carts/"),
        {"items": [{"sku": TRIGGER_SKU, "quantity": 1}], "currency_code": "EUR", **language},
        format="json",
    )
    assert created.status_code == 201, created.content
    return created.json()


def _patch(client, channel, cart_id: str, tail: str, body: dict) -> dict:
    answer = client.patch(_url(channel, f"carts/{cart_id}/{tail}"), body, format="json")
    assert answer.status_code == 200, answer.content
    return answer.json()


def _full_cart(client, channel, **language) -> str:
    """A cart with everything a language change must keep: addresses, a code, shipping with a point, payment."""
    cart_id = _create(client, channel, **language)["cart_id"]
    _patch(client, channel, cart_id, "addresses/", {"billing_address": BUYER, "shipping_address": BUYER})
    _patch(client, channel, cart_id, "discounts/", {"codes": [{"code": CODE}]})
    _patch(client, channel, cart_id, "shipping/", {"code": "courier", "delivery_point": DELIVERY_POINT})
    _patch(client, channel, cart_id, "payment/", {"code": "transfer"})
    return cart_id


def _change_language(client, channel, cart_id: str, **language) -> dict:
    return _patch(client, channel, cart_id, "items/", {"items": [{"sku": TRIGGER_SKU, "quantity": 1}], **language})


def _list(client, channel, cart_id: str, which: str, query: str = "") -> dict[str, str]:
    answer = client.get(_url(channel, f"carts/{cart_id}/{which}-methods/{query}"))
    assert answer.status_code == 200, answer.content
    return {method["code"]: method["name"] for method in answer.json()}


def _store(cart_id: str, **fields) -> None:
    """Write fields into the stored body, as an older release or another client left it."""
    record = Cart.objects.get(cart_id=cart_id)
    Cart.objects.filter(pk=record.pk).update(cart_body={**record.cart_body, **fields})


def _stored_language(cart_id: str) -> str:
    return Cart.objects.get(cart_id=cart_id).cart_body["language_code"]


@pytest.mark.usefixtures("shop")
class TestCreation:
    @pytest.mark.parametrize("sent", ["pl", "PL"])
    def test_a_language_of_the_channel_is_stored(self, client, channel, sent):
        cart = _create(client, channel, language_code=sent)

        assert cart["language_code"] == "pl"
        assert _stored_language(cart["cart_id"]) == "pl"

    def test_no_language_is_the_channel_default(self, client, channel):
        cart = _create(client, channel)

        assert cart["language_code"] == "en"
        assert _stored_language(cart["cart_id"]) == "en"

    @pytest.mark.parametrize("sent", UNSUPPORTED)
    def test_a_language_the_channel_lacks_falls_back_to_the_default(self, client, channel, sent):
        cart = _create(client, channel, language_code=sent)

        assert cart["language_code"] == "en"
        assert _stored_language(cart["cart_id"]) == "en"

    def test_a_code_that_is_no_iso2_is_refused_as_before(self, client, channel):
        answer = client.post(
            _url(channel, "carts/"), {"items": [], "currency_code": "EUR", "language_code": "pol"}, format="json"
        )

        assert answer.status_code == 400, answer.content


@pytest.mark.usefixtures("shop")
class TestTheResponseStatesTheLanguage:
    def test_every_cart_write_and_read_answers_with_the_stored_language(self, client, channel):
        cart_id = _create(client, channel, language_code="pl")["cart_id"]
        writes = [
            ("items/", {"items": [{"sku": TRIGGER_SKU, "quantity": 2}]}),
            ("addresses/", {"billing_address": BUYER, "shipping_address": BUYER}),
            ("discounts/", {"codes": [{"code": CODE}]}),
            ("shipping/", {"code": "courier"}),
            ("payment/", {"code": "transfer"}),
        ]

        for tail, body in writes:
            assert _patch(client, channel, cart_id, tail, body)["language_code"] == "pl", tail
        read = client.get(_url(channel, f"carts/{cart_id}/"))
        assert read.status_code == 200 and read.json()["language_code"] == "pl"

    def test_the_latest_cart_of_a_customer_states_it(self, customer_client, channel):
        _create(customer_client, channel, language_code="pl")

        latest = customer_client.get(_url(channel, "carts/latest/"))

        assert latest.status_code == 200 and latest.json()["language_code"] == "pl"


@pytest.mark.usefixtures("shop")
class TestMethodLists:
    @pytest.mark.parametrize("which", ["shipping", "payment"])
    @pytest.mark.parametrize("stored", ["en", "pl"])
    def test_without_a_query_they_answer_in_the_stored_language(self, client, channel, which, stored):
        cart_id = _full_cart(client, channel, language_code=stored)
        code = "courier" if which == "shipping" else "transfer"

        assert _list(client, channel, cart_id, which)[code] == NAMES[stored][code]

    @pytest.mark.parametrize("which", ["shipping", "payment"])
    @pytest.mark.parametrize(("stored", "shown"), [("en", "pl"), ("pl", "en"), ("en", "PL")])
    def test_a_language_of_the_channel_in_the_query_is_shown_and_not_stored(
        self, client, channel, which, stored, shown
    ):
        cart_id = _full_cart(client, channel, language_code=stored)
        code = "courier" if which == "shipping" else "transfer"

        listed = _list(client, channel, cart_id, which, f"?language={shown}")

        assert listed[code] == NAMES[shown.lower()][code]
        assert _stored_language(cart_id) == stored
        assert client.get(_url(channel, f"carts/{cart_id}/")).json()["language_code"] == stored

    @pytest.mark.parametrize("which", ["shipping", "payment"])
    @pytest.mark.parametrize("query", [*UNSUPPORTED, "pl__contains", "x" * 300, ""])
    def test_a_language_the_channel_lacks_answers_in_the_stored_one(self, client, channel, which, query):
        cart_id = _full_cart(client, channel, language_code="pl")
        code = "courier" if which == "shipping" else "transfer"

        assert _list(client, channel, cart_id, which, f"?language={query}")[code] == NAMES["pl"][code]

    @pytest.mark.parametrize("which", ["shipping", "payment"])
    def test_a_cart_stored_with_a_language_the_channel_lacks_answers_in_the_default(self, client, channel, which):
        """A cart stored before the check (any language went in) names its methods again."""
        cart_id = _full_cart(client, channel, language_code="en")
        _store(cart_id, language_code="de")
        code = "courier" if which == "shipping" else "transfer"

        assert _list(client, channel, cart_id, which)[code] == NAMES["en"][code]


@pytest.mark.usefixtures("shop")
class TestCartReads:
    def test_the_query_language_names_the_selected_methods_and_the_stored_one_stays(self, client, channel):
        cart_id = _full_cart(client, channel, language_code="en")

        read = client.get(_url(channel, f"carts/{cart_id}/?language=pl"))

        assert read.status_code == 200, read.content
        cart = read.json()
        assert (cart["shipping_method"]["name"], cart["payment_method"]["name"]) == ("Kurier", "Przelew")
        assert cart["language_code"] == "en"
        assert _stored_language(cart_id) == "en"

    @pytest.mark.parametrize("query", UNSUPPORTED)
    def test_a_language_the_channel_lacks_reads_in_the_stored_one(self, client, channel, query):
        cart_id = _full_cart(client, channel, language_code="pl")

        cart = client.get(_url(channel, f"carts/{cart_id}/?language={query}")).json()

        assert (cart["shipping_method"]["name"], cart["language_code"]) == ("Kurier", "pl")

    def test_the_latest_cart_takes_the_query_language(self, customer_client, channel):
        _full_cart(customer_client, channel, language_code="en")

        latest = customer_client.get(_url(channel, "carts/latest/?language=pl")).json()

        assert (latest["shipping_method"]["name"], latest["language_code"]) == ("Kurier", "en")


@pytest.mark.usefixtures("shop")
class TestLanguageChange:
    def test_patch_items_changes_the_language_and_keeps_everything_else(self, client, channel):
        cart_id = _full_cart(client, channel, language_code="en")
        _store(cart_id, comment="Ring twice")  # no v2 route sets a comment
        before = client.get(_url(channel, f"carts/{cart_id}/")).json()

        after = _change_language(client, channel, cart_id, language_code="pl")

        assert after["language_code"] == "pl" and _stored_language(cart_id) == "pl"
        assert after["shipping_method"]["name"] == "Kurier"
        assert after["payment_method"]["name"] == "Przelew"
        assert [d["code"] for d in after["discounts"]] == [CODE] == [d["code"] for d in before["discounts"]]
        assert after["total_discount_gross"] == before["total_discount_gross"]
        assert after["addresses"] == before["addresses"]
        assert after["shipping_method"]["code"] == "courier"
        assert after["shipping_method"]["delivery_point"] == before["shipping_method"]["delivery_point"]
        assert after["shipping_method"]["delivery_point"]["code"] == DELIVERY_POINT["code"]
        assert after["payment_method"]["code"] == "transfer"
        assert (after["total_gross"], after["validation_status"]) == (before["total_gross"], "valid")
        assert Cart.objects.get(cart_id=cart_id).cart_body["comment"] == "Ring twice"
        assert _list(client, channel, cart_id, "shipping")["courier"] == "Kurier"
        assert _list(client, channel, cart_id, "payment")["transfer"] == "Przelew"

    def test_without_a_language_nothing_changes(self, client, channel):
        cart_id = _full_cart(client, channel, language_code="pl")

        after = _change_language(client, channel, cart_id)

        assert (after["language_code"], after["shipping_method"]["name"]) == ("pl", "Kurier")

    @pytest.mark.parametrize("sent", UNSUPPORTED)
    def test_a_language_the_channel_lacks_keeps_the_stored_one(self, client, channel, sent):
        cart_id = _full_cart(client, channel, language_code="pl")

        after = _change_language(client, channel, cart_id, language_code=sent)

        assert (after["language_code"], after["shipping_method"]["name"]) == ("pl", "Kurier")

    def test_a_code_that_is_no_iso2_is_refused(self, client, channel):
        cart_id = _full_cart(client, channel, language_code="en")

        answer = client.patch(
            _url(channel, f"carts/{cart_id}/items/"),
            {"items": [{"sku": TRIGGER_SKU, "quantity": 1}], "language_code": "pol"},
            format="json",
        )

        assert answer.status_code == 400, answer.content
        assert _stored_language(cart_id) == "en"

    def test_nobody_else_changes_a_customers_cart_language(self, customer_client, auth_api_client, channel):
        cart_id = _full_cart(customer_client, channel, language_code="en")

        answer = auth_api_client.patch(
            _url(channel, f"carts/{cart_id}/items/"),
            {"items": [{"sku": TRIGGER_SKU, "quantity": 1}], "language_code": "pl"},
            format="json",
        )

        assert answer.status_code == 404
        assert _stored_language(cart_id) == "en"


@pytest.mark.usefixtures("shop", "email_channel")
class TestTheOrderFollows:
    def test_an_order_placed_after_a_change_carries_the_new_language_and_so_does_its_mail(
        self, client, channel, enqueued, on_commit, settings
    ):
        settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
        cart_id = _full_cart(client, channel, language_code="en")
        _change_language(client, channel, cart_id, language_code="pl")

        with on_commit():
            placed = client.post(_url(channel, "orders/"), {"cart_id": cart_id}, format="json")

        assert placed.status_code == 201, placed.content
        order = Order.objects.get(order_id=placed.json()["order_id"])
        assert order.order_body["language_code"] == "pl"
        row = OrderMail.objects.get(order=order, kind=OrderMailKind.CONFIRMATION)
        send_order_mail.push_request(retries=0)
        try:
            send_order_mail.run(row.pk, None)
        finally:
            send_order_mail.pop_request()
        row.refresh_from_db()
        assert (row.status, row.language) == (OrderMailStatus.SENT, "pl")
