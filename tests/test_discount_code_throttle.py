# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Discount codes are rate limited like pay codes, and the list one request may carry is bounded.

A request carrying discount codes counts in a bucket per client and cart and in one per client across carts (pay
codes got the second bucket too), so a fresh cart opens no fresh allowance. Only codes the cart does not hold count:
a storefront sends the cart's applied codes back with every edit, and requests without codes are not counted.
Over a limit: v1 answers its 429 ``TOO_MANY_REQUESTS``, v2 DRF's 429. More codes than
``MAX_DISCOUNT_CODES_PER_REQUEST`` in one request: the validation error of each API.

Views are called directly (the module has no ROOT_URLCONF).
"""

import json

import pytest
from django.core.cache import cache
from rest_framework.test import APIRequestFactory

from django_checkout import settings as checkout_settings
from django_checkout.api.v2.throttling import (
    CartDiscountAddressThrottle,
    CartDiscountThrottle,
    CartPaymentAddressThrottle,
)
from django_checkout.api.v2.views.cart_views import CartDiscountsView, CartPaymentView
from django_checkout.services import cart_service
from django_checkout.utils.api.throttling import TooManyRequests
from django_checkout.views.cart import _throttle_pay_code, get_or_put_cart, post_cart
from tests.test_discount_rejection_reasons_v2 import coffee_cart, make_rule  # noqa: F401 - fixtures
from tests.test_gratis_stock import (  # noqa: F401 - fixtures
    TRIGGER_SKU,
    catalog,
    coffee_in_stock,
    pim_channel,
    priced_catalog,
    supplier,
)

factory = APIRequestFactory()
CODES = [{"code": "SYNTHETIC-NOPE"}]
CART_A = "0b5f0f0e-3c1a-4d2b-9a7e-5c1d2e3f4a5b"
CART_B = "7d9c2a1b-8e4f-4c3d-b2a1-6f5e4d3c2b1a"
CART_C = "3e2d1c0b-4a5f-4e6d-8c7b-9a0f1e2d3c4b"


@pytest.fixture(autouse=True)
def _clear_throttle_cache():
    cache.clear()
    yield
    cache.clear()


def _cart(channel):
    record, _ = cart_service.create_cart(
        channel=channel, items=[], currency_code="EUR", language_code="en", country_code="PL"
    )
    return record


# --- v1 ---------------------------------------------------------------------------------


def _v1_patch(api_key, cart, discounts: list[dict]):
    body = json.dumps({"cart": {"discounts": discounts}})
    request = factory.patch("/", data=body, content_type="application/json", HTTP_X_API_KEY=api_key.key)
    return get_or_put_cart(request, channel_idx=cart.channel.idx, cart_id=str(cart.cart_id), version="1")


def _v1_post(api_key, channel, discounts: list[dict]):
    body = json.dumps({"cart": {"items": [], "discounts": discounts}, "currency_code": "EUR"})
    request = factory.post("/", data=body, content_type="application/json", HTTP_X_API_KEY=api_key.key)
    return post_cart(request, channel_idx=channel.idx, version="1")


@pytest.mark.django_db
class TestV1:
    def test_the_limit_is_hit_for_discount_codes(self, monkeypatch, api_key, channel):
        monkeypatch.setattr(checkout_settings, "DISCOUNT_CODE_RATE_LIMIT", 2)
        cart = _cart(channel)

        assert [_v1_patch(api_key, cart, CODES).status_code for _ in range(3)] == [200, 200, 429]

    def test_the_limit_is_hit_on_cart_creation(self, monkeypatch, api_key, channel):
        monkeypatch.setattr(checkout_settings, "DISCOUNT_CODE_RATE_LIMIT", 1)

        assert [_v1_post(api_key, channel, CODES).status_code for _ in range(2)] == [201, 429]

    def test_requests_without_codes_are_not_counted(self, monkeypatch, api_key, channel):
        monkeypatch.setattr(checkout_settings, "DISCOUNT_CODE_RATE_LIMIT", 1)
        cart = _cart(channel)
        clear_only = [{"code": "", "clear_discounts": True}]

        assert {_v1_patch(api_key, cart, discounts).status_code for discounts in ([], clear_only, [], clear_only)} == {
            200
        }

    def test_the_address_bucket_counts_across_carts(self, monkeypatch, api_key, channel):
        monkeypatch.setattr(checkout_settings, "DISCOUNT_CODE_ADDRESS_RATE_LIMIT", 2)
        first, second = _cart(channel), _cart(channel)

        statuses = [_v1_patch(api_key, cart, CODES).status_code for cart in (first, second, first)]

        assert statuses == [200, 200, 429]

    def test_an_over_long_code_list_is_refused(self, api_key, channel):
        cart = _cart(channel)
        codes = [{"code": f"SYNTHETIC-{n}"} for n in range(checkout_settings.MAX_DISCOUNT_CODES_PER_REQUEST + 1)]

        assert _v1_patch(api_key, cart, codes).status_code == 400
        assert _v1_patch(api_key, cart, codes[:-1]).status_code == 200

    def test_the_pay_code_address_bucket_counts_across_carts(self, monkeypatch):
        monkeypatch.setattr(checkout_settings, "PAY_CODE_ADDRESS_RATE_LIMIT", 2)
        request, voucher = factory.get("/", REMOTE_ADDR="10.0.0.1"), [{"code": "voucher", "pay_code": "26WT1234"}]

        _throttle_pay_code(request, voucher, CART_A)
        _throttle_pay_code(request, voucher, CART_B)

        with pytest.raises(TooManyRequests):
            _throttle_pay_code(request, voucher, CART_C)


def _v1_put(api_key, cart, code: str):
    body = {"cart": {"items": [{"sku": TRIGGER_SKU, "quantity": 1}], "discounts": [{"code": code}]}}
    request = factory.put("/", data=json.dumps(body), content_type="application/json", HTTP_X_API_KEY=api_key.key)
    return get_or_put_cart(request, channel_idx=cart.channel.idx, cart_id=str(cart.cart_id), version="1")


def _stored_codes(cart) -> list[str]:
    cart.refresh_from_db()
    return [entry["code"] for entry in cart.cart_body["cart"]["discounts"]]


@pytest.mark.django_db
class TestOnlyNewCodesCount:
    LIMIT = 5

    def test_v1_put_resending_the_applied_code_is_never_limited(self, monkeypatch, api_key, channel, coffee_cart):  # noqa: F811
        monkeypatch.setattr(checkout_settings, "DISCOUNT_CODE_RATE_LIMIT", self.LIMIT)
        make_rule(channel, "Summer", "SUMMER5")

        assert {_v1_put(api_key, coffee_cart, "SUMMER5").status_code for _ in range(40)} == {200}
        assert _stored_codes(coffee_cart) == ["SUMMER5"]

    def test_v1_put_changing_the_code_is_limited(self, monkeypatch, api_key, channel, coffee_cart):  # noqa: F811
        monkeypatch.setattr(checkout_settings, "DISCOUNT_CODE_RATE_LIMIT", self.LIMIT)

        statuses = [_v1_put(api_key, coffee_cart, f"GUESS-{n}").status_code for n in range(self.LIMIT + 1)]

        assert statuses == [200] * self.LIMIT + [429]

    def test_v2_resending_the_applied_code_is_never_limited(self, rates, api_key, channel, coffee_cart):  # noqa: F811
        rates(checkout_cart_discount=f"{self.LIMIT}/minute")
        make_rule(channel, "Summer", "SUMMER5")
        body = {"codes": [{"code": "SUMMER5"}]}

        assert {_v2_discounts(api_key, coffee_cart, body).status_code for _ in range(40)} == {200}
        assert _stored_codes(coffee_cart) == ["SUMMER5"]

    def test_v2_changing_the_code_is_limited(self, rates, api_key, coffee_cart):  # noqa: F811
        rates(checkout_cart_discount=f"{self.LIMIT}/minute")

        statuses = [
            _v2_discounts(api_key, coffee_cart, {"codes": [{"code": f"GUESS-{n}"}]}).status_code
            for n in range(self.LIMIT + 1)
        ]

        assert statuses == [200] * self.LIMIT + [429]

    def test_a_rejected_code_sent_again_counts_again(self, rates, api_key, coffee_cart):  # noqa: F811
        """The cart keeps only the codes that applied: a rejected one is new on every request."""
        rates(checkout_cart_discount="2/minute")
        body = {"codes": [{"code": "GUESS-1"}]}

        assert [_v2_discounts(api_key, coffee_cart, body).status_code for _ in range(3)] == [200, 200, 429]


# --- v2 ---------------------------------------------------------------------------------


def _v2_discounts(api_key, cart, body: dict):
    request = factory.patch("/discounts/", body, format="json", HTTP_X_API_KEY=api_key.key)
    return CartDiscountsView.as_view()(request, channel_idx=cart.channel.idx, cart_id=str(cart.cart_id))


def _v2_payment(api_key, cart, body: dict):
    request = factory.patch("/payment/", body, format="json", HTTP_X_API_KEY=api_key.key)
    return CartPaymentView.as_view()(request, channel_idx=cart.channel.idx, cart_id=str(cart.cart_id))


@pytest.fixture
def rates(monkeypatch):
    """Set DEFAULT_THROTTLE_RATES as DRF's throttles read them (bound to the class at import)."""

    def configure(**scopes: str) -> None:
        for throttle in (CartDiscountThrottle, CartDiscountAddressThrottle, CartPaymentAddressThrottle):
            monkeypatch.setattr(throttle, "THROTTLE_RATES", scopes)

    return configure


@pytest.mark.django_db
class TestV2:
    def test_the_limit_is_hit_for_discount_codes(self, rates, api_key, channel):
        rates(checkout_cart_discount="2/minute")
        cart = _cart(channel)

        assert [_v2_discounts(api_key, cart, {"codes": CODES}).status_code for _ in range(3)] == [200, 200, 429]

    def test_requests_without_codes_are_not_counted(self, rates, api_key, channel):
        rates(checkout_cart_discount="1/minute", checkout_cart_discount_address="1/minute")
        cart = _cart(channel)

        statuses = {_v2_discounts(api_key, cart, body).status_code for body in ({"clear": True}, {"codes": []}) * 2}

        assert statuses == {200}

    def test_the_address_bucket_counts_across_carts(self, rates, api_key, channel):
        rates(checkout_cart_discount_address="2/minute")
        first, second = _cart(channel), _cart(channel)

        statuses = [_v2_discounts(api_key, cart, {"codes": CODES}).status_code for cart in (first, second, first)]

        assert statuses == [200, 200, 429]

    def test_the_pay_code_address_bucket_counts_across_carts(self, rates, api_key, channel):
        rates(checkout_cart_payment_address="2/minute")
        carts = [_cart(channel) for _ in range(3)]
        body = {"code": "synthetic-voucher", "pay_code": "26WT1234"}

        assert [_v2_payment(api_key, cart, body).status_code for cart in carts] == [200, 200, 429]

    def test_payment_requests_without_a_pay_code_skip_the_address_bucket(self, rates, api_key, channel):
        rates(checkout_cart_payment_address="1/minute")
        carts = [_cart(channel) for _ in range(3)]

        assert {_v2_payment(api_key, cart, {"code": "synthetic-payment"}).status_code for cart in carts} == {200}

    def test_an_over_long_code_list_is_refused(self, api_key, channel):
        cart = _cart(channel)
        codes = [{"code": f"SYNTHETIC-{n}"} for n in range(checkout_settings.MAX_DISCOUNT_CODES_PER_REQUEST + 1)]

        response = _v2_discounts(api_key, cart, {"codes": codes})

        assert response.status_code == 400
        assert response.data["details"][0]["field"] == "codes"
        assert _v2_discounts(api_key, cart, {"codes": codes[:-1]}).status_code == 200

    def test_the_cap_follows_the_setting(self, monkeypatch, api_key, channel):
        monkeypatch.setattr(checkout_settings, "MAX_DISCOUNT_CODES_PER_REQUEST", 1)
        cart = _cart(channel)

        assert _v2_discounts(api_key, cart, {"codes": CODES * 2}).status_code == 400
