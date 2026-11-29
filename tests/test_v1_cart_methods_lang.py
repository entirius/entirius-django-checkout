# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""v1 cart method lists: ``?lang=`` is checked for its shape only.

A ``?lang=`` that is no two-letter code went into a JSON key lookup as sent; now it counts as a missing one (the
cart's stored language, else the channel default). A two-letter language is used whether or not the channel lists
it: v1 shops run channels whose ``languages`` hold only the default while their storefronts ask for others, and
that keeps working. v2 applies the channel's languages (``test_v2_cart_language.py``); v1 does not.
"""

import pytest

from django_checkout.models import PaymentMethod, ShippingMethod
from tests.test_gratis_stock import (  # noqa: F401 - fixtures
    catalog,
    coffee_in_stock,
    pim_channel,
    priced_catalog,
    supplier,
)
from tests.test_v2_cart_language import _clear_throttle_cache, _full_cart, methods, shop  # noqa: F401 - fixtures

__all__ = ["shop"]  # fixtures

pytestmark = [pytest.mark.django_db, pytest.mark.urls("django_checkout.urls")]

GERMAN = {"courier": "Kurierdienst", "transfer": "Überweisung"}


@pytest.fixture
def german_names(shop):
    """German names on both methods; German is not one of the channel's languages."""
    for model, code in ((ShippingMethod, "courier"), (PaymentMethod, "transfer")):
        method = model.objects.get(channel=shop, code=code)
        method.name_t9n = {**method.name_t9n, "de": GERMAN[code]}
        method.save(update_fields=["name_t9n"])
    assert "de" not in {language.iso2 for language in shop.languages.all()}


def _v1_names(client, channel, cart_id: str, which: str, lang: str | None) -> dict[str, str]:
    query = "" if lang is None else f"?lang={lang}"
    answer = client.get(f"/api/checkout/1/{channel.idx}/carts/{cart_id}/{which}-methods/{query}")
    assert answer.status_code == 200, answer.content
    return {method["code"]: method["name"] for method in answer.json()["data"]}


@pytest.mark.usefixtures("german_names")
@pytest.mark.parametrize(("which", "code"), [("shipping", "courier"), ("payment", "transfer")])
class TestV1Lang:
    def test_a_language_outside_the_channels_list_still_names_the_methods(self, auth_api_client, channel, which, code):
        cart_id = _full_cart(auth_api_client, channel, language_code="pl")

        assert _v1_names(auth_api_client, channel, cart_id, which, "de")[code] == GERMAN[code]

    @pytest.mark.parametrize("lang", ["pl__contains", "pl__", "a__b", "x" * 300, "p", "p1", ""])
    def test_a_value_that_is_no_two_letter_code_is_a_missing_one(self, auth_api_client, channel, which, code, lang):
        cart_id = _full_cart(auth_api_client, channel, language_code="pl")

        assert _v1_names(auth_api_client, channel, cart_id, which, lang) == _v1_names(
            auth_api_client, channel, cart_id, which, None
        )
