# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""CHECKOUT_PUBLIC_V2_ENABLED switches the public v2 routes, never v1 or the v2 admin."""

import importlib

import pytest
from django.http import Http404
from django.urls import clear_url_caches, get_urlconf, resolve, set_urlconf

from django_checkout import settings as checkout_settings
from django_checkout import urls

PUBLIC_V2 = ["carts/", "carts/latest/", "orders/", "orders/list/", "countries/", "customer/cart/", "notify/payu/"]


@pytest.fixture
def load_urls(monkeypatch):
    before = get_urlconf()

    def _load(**flags):
        for name, value in flags.items():
            monkeypatch.setattr(checkout_settings, name, value)
        importlib.reload(urls)
        clear_url_caches()
        set_urlconf(urls)

    yield _load
    monkeypatch.undo()
    importlib.reload(urls)
    clear_url_caches()
    set_urlconf(before)


def test_public_v2_is_on_by_default(load_urls):
    load_urls()

    assert checkout_settings.CHECKOUT_PUBLIC_V2_ENABLED is True
    assert resolve("/api/checkout/v2/shop/orders/").url_name == "checkout-v2-orders-create"


@pytest.mark.parametrize("route", PUBLIC_V2)
def test_switched_off_public_v2_is_404_and_does_not_fall_through_to_v1(load_urls, route):
    load_urls(CHECKOUT_PUBLIC_V2_ENABLED=False)

    match = resolve(f"/api/checkout/v2/shop/{route}")
    with pytest.raises(Http404):
        match.func(None, *match.args, **match.kwargs)


def test_switched_off_public_v2_leaves_v1_and_the_admin(load_urls):
    load_urls(CHECKOUT_PUBLIC_V2_ENABLED=False)

    assert resolve("/api/checkout/v1/shop/orders/").url_name == "orders"
    assert "admin" in resolve("/api/checkout/v2/admin/shop/orders/").func.__module__
