# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""POST orders per logged-in customer: counted across addresses, carts and API versions; guests are not counted."""

import json
import uuid
from itertools import count

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import RequestFactory
from django_accounts.models import Customer
from rest_framework_simplejwt.tokens import AccessToken

from django_checkout import settings as checkout_settings
from django_checkout.api.v2.views.order_views import OrderCreateView
from django_checkout.utils.api import throttling
from django_checkout.views.order import order_view

V1, V2 = order_view, OrderCreateView.as_view()
LET_IN = {V1: 400, V2: 404}  # an attempt let in ends at "cart does not exist"


@pytest.fixture(autouse=True)
def _two_orders_per_customer(monkeypatch):
    monkeypatch.setattr(checkout_settings, "CHECKOUT_ORDER_CREATE_CUSTOMER_RATE_LIMIT", 2)
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def order(channel, api_key):
    """POST orders for an unknown cart, each from a fresh address."""
    numbers = count(1)

    def _order(view, customer=None) -> int:
        headers = {"HTTP_X_API_KEY": api_key.key, "REMOTE_ADDR": f"192.0.2.{next(numbers)}"}
        if customer:
            headers["HTTP_AUTHORIZATION"] = f"Bearer {AccessToken.for_user(customer.user)}"
        body = json.dumps({"cart_id": str(uuid.uuid4())})
        request = RequestFactory().post("/orders/", body, content_type="application/json", **headers)
        return view(request, channel_idx=channel.idx).status_code

    return _order


@pytest.mark.parametrize("views", [(V1, V1, V1), (V2, V2, V2), (V1, V2, V1), (V1, V2, V2)])
def test_one_customer_is_stopped_across_addresses_carts_and_versions(order, customer, views):
    first, second, third = views

    assert [order(view, customer) for view in views] == [LET_IN[first], LET_IN[second], 429]


def test_another_customer_has_its_own_count(order, customer):
    other = Customer.objects.create(user=get_user_model().objects.create_user("other", "other@example.com"))
    for _ in range(3):
        order(V1, customer)

    assert order(V1, other) == LET_IN[V1]


@pytest.mark.parametrize("view", [V1, V2])
def test_guests_are_not_counted(order, view):
    assert [order(view) for _ in range(4)] == [LET_IN[view]] * 4


def test_cache_outage_lets_the_order_through(order, customer, monkeypatch):
    def down(*args):
        raise ConnectionError

    monkeypatch.setattr(throttling, "_register_hit", down)

    assert [order(V1, customer) for _ in range(3)] == [LET_IN[V1]] * 3


@pytest.mark.parametrize("value", [0, -5, "many", None])
def test_a_value_that_is_no_positive_number_falls_back(settings, value):
    settings.CHECKOUT_ORDER_CREATE_CUSTOMER_RATE_LIMIT = value

    assert checkout_settings._positive_int_setting("CHECKOUT_ORDER_CREATE_CUSTOMER_RATE_LIMIT", 20) == 20
