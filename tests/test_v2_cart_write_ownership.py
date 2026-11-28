# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""v2 cart changes follow the ownership rule of cart reads (``cart_service.find_cart`` / ``get_cart``).

A cart that belongs to a customer is available only to that authenticated customer; a guest cart to whoever holds
its id. The write routes loaded the cart by channel and id alone. A caller the rule refuses gets the 404 the read
gives, and the cart is left as it was.

Views are called directly (the module has no ROOT_URLCONF).
"""

import pytest
from django.core.cache import cache
from rest_framework.test import APIRequestFactory, force_authenticate

from django_checkout.api.v2.views.cart_views import (
    CartAddressesView,
    CartDetailView,
    CartDiscountsView,
    CartItemsView,
    CartPaymentView,
    CartShippingView,
)
from django_checkout.enums import CartStatus
from django_checkout.services import cart_service

factory = APIRequestFactory()

# (view, method, body, success status): every v2 route that changes a cart by its id.
WRITES = {
    "items": (CartItemsView, "patch", {"items": []}, 200),
    "addresses": (CartAddressesView, "patch", {}, 200),
    "discounts": (CartDiscountsView, "patch", {"clear": True}, 200),
    "shipping": (CartShippingView, "patch", {"code": "synthetic-shipping"}, 200),
    "payment": (CartPaymentView, "patch", {"code": "synthetic-payment"}, 200),
    "close": (CartDetailView, "delete", None, 204),
}


@pytest.fixture(autouse=True)
def _clear_throttle_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def other_customer(db):
    from django.contrib.auth import get_user_model
    from django_accounts.models import Customer

    user = get_user_model().objects.create_user(
        username="other",
        password="other123",  # noqa: S106 — synthetic test account
        email="other@example.com",
    )
    return Customer.objects.create(user=user)


def _cart(channel, customer=None):
    record, _ = cart_service.create_cart(
        channel=channel, items=[], currency_code="EUR", language_code="en", country_code="PL", customer=customer
    )
    return record


def _call(name: str, api_key, cart, customer=None):
    view, method, body, _ = WRITES[name]
    request = getattr(factory, method)("/", body, format="json", HTTP_X_API_KEY=api_key.key)
    if customer is not None:
        force_authenticate(request, user=customer.user)
    return view.as_view()(request, channel_idx=cart.channel.idx, cart_id=str(cart.cart_id))


def _read(api_key, cart, customer=None):
    request = factory.get("/", HTTP_X_API_KEY=api_key.key)
    if customer is not None:
        force_authenticate(request, user=customer.user)
    return CartDetailView.as_view()(request, channel_idx=cart.channel.idx, cart_id=str(cart.cart_id))


def _snapshot(cart) -> tuple:
    cart.refresh_from_db()
    return cart.cart_status, cart.cart_body


def _assert_refused_like_the_read(name: str, api_key, cart, caller=None) -> None:
    before = _snapshot(cart)

    response = _call(name, api_key, cart, customer=caller)

    assert response.status_code == _read(api_key, cart, customer=caller).status_code == 404
    assert _snapshot(cart) == before


@pytest.mark.django_db
@pytest.mark.parametrize("name", WRITES)
class TestCartWritesFollowTheOwnerRule:
    def test_another_customers_cart_is_refused(self, name, api_key, channel, customer, other_customer):
        _assert_refused_like_the_read(name, api_key, _cart(channel, customer), caller=other_customer)

    def test_an_anonymous_caller_on_a_customers_cart_is_refused(self, name, api_key, channel, customer):
        _assert_refused_like_the_read(name, api_key, _cart(channel, customer))

    def test_the_owner_changes_the_cart(self, name, api_key, channel, customer):
        cart = _cart(channel, customer)

        assert _call(name, api_key, cart, customer=customer).status_code == WRITES[name][3]

    def test_a_guest_cart_stays_writable_by_its_holder(self, name, api_key, channel):
        cart = _cart(channel)

        assert _call(name, api_key, cart).status_code == WRITES[name][3]


@pytest.mark.django_db
def test_closing_a_customers_cart_closes_only_the_owners(api_key, channel, customer, other_customer):
    cart = _cart(channel, customer)

    _call("close", api_key, cart, customer=other_customer)
    assert _snapshot(cart)[0] == CartStatus.NEW

    _call("close", api_key, cart, customer=customer)
    assert _snapshot(cart)[0] == CartStatus.CLOSED
