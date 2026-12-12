# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The cart write path does each piece of work once and answers 404 for a cart id that names no cart.

Every cart write runs gift discovery: one full ``validate_discounts`` per code of every active gift rule, then the
prices of the rule's gift pool. A rule of another channel was validated too (and always refused), and a gift pool two
rules share was priced once per rule. A cart response read ``cart_body`` some fifteen times and parsed it each time.
A path segment that is no UUID ("null" from a storefront without a cart) failed the UUID lookup and answered 500.
"""

from decimal import Decimal
from unittest import mock

import pytest

from django_checkout.models import DiscountCode, DiscountModeOfAction, DiscountRuleCode
from django_checkout.models.discount_mode_of_actions import DiscountModeOfActionType
from django_checkout.worker import discount_worker
from tests.test_gratis_stock import (  # noqa: F401 - fixtures
    GIFT_SKU,
    TRIGGER_SKU,
    _offered_gratis,
    _stock,
    catalog,
    gratis_code,
    gratis_rule,
    pim_channel,
    priced_catalog,
    supplier,
)

__all__ = ["catalog", "gratis_code", "gratis_rule", "pim_channel", "priced_catalog", "supplier"]  # fixtures

pytestmark = pytest.mark.django_db


def _gift_rule_like(rule, channel, code):
    """A second gift rule with the same gift pool and its own code."""
    copy = DiscountRuleCode.objects.create(
        name=f"{rule.name} ({code})", modifier=rule.modifier, extra_value=rule.extra_value
    )
    copy.channels.add(channel)
    mode_of_action = DiscountModeOfAction.objects.create(
        rule=copy, is_inclusion_or_exclusion=DiscountModeOfActionType.INCLUSION
    )
    mode_of_action.products.set(rule.discount_mode_of_actions_rule.get().products.all())
    DiscountCode.objects.create(rule=copy, code=code, max_used=100)
    return copy


class TestGiftDiscoveryStaysInTheCartsChannel:
    def test_a_gift_rule_of_another_channel_is_not_validated(
        self, channel, other_channel, supplier, gratis_code, priced_catalog
    ):
        _stock(channel, supplier, GIFT_SKU, quantity=5)
        _gift_rule_like(gratis_code.rule, other_channel, "OTHER-MUG")

        with mock.patch.object(
            discount_worker, "validate_discounts", wraps=discount_worker.validate_discounts
        ) as validate:
            offered = _offered_gratis(channel)

        assert [rule["code"] for rule in offered] == ["ENT-MUG"]
        assert validate.call_count == 1


class TestEachGiftIsPricedOnce:
    def test_two_rules_with_one_gift_pool_price_it_once(self, channel, supplier, gratis_code, priced_catalog):
        _stock(channel, supplier, GIFT_SKU, quantity=5)
        _gift_rule_like(gratis_code.rule, channel, "SECOND-MUG")

        with mock.patch.object(
            discount_worker,
            "calc_base_unit_price_for_gratis",
            wraps=discount_worker.calc_base_unit_price_for_gratis,
        ) as price:
            offered = _offered_gratis(channel)

        assert sorted(rule["code"] for rule in offered) == ["ENT-MUG", "SECOND-MUG"]
        assert {rule["items"][0]["sku"] for rule in offered} == {GIFT_SKU}
        assert len({str(rule["items"][0]["price"]) for rule in offered}) == 1
        assert price.call_count == 1

    def test_priced_gifts_keeps_the_order_and_drops_unpriced_skus(self):
        known = {}
        calls = []

        def price(skus):
            calls.append(skus)
            return {sku: Decimal("1.00") for sku in skus if sku != "NO-PRICE"}

        assert list(discount_worker._priced_gifts(["B", "NO-PRICE", "A"], known, price)) == ["B", "A"]
        assert list(discount_worker._priced_gifts(["A", "C", "NO-PRICE"], known, price)) == ["A", "C"]
        assert calls == [["B", "NO-PRICE", "A"], ["C"]]


@pytest.mark.urls("django_checkout.urls")
class TestACartIdThatIsNoUuid:
    @pytest.mark.parametrize(
        "path",
        [
            "/api/checkout/1/{idx}/carts/null/",
            "/api/checkout/1/{idx}/carts/null/shipping-methods/",
            "/api/checkout/1/{idx}/carts/null/payment-methods/",
            "/api/checkout/1/{idx}/carts/null/gratis-rules/",
            "/api/checkout/v2/{idx}/carts/null/",
            "/api/checkout/v2/{idx}/carts/not-a-uuid/payment-methods/",
        ],
    )
    def test_answers_404(self, auth_api_client, channel, path):
        assert auth_api_client.get(path.format(idx=channel.idx)).status_code == 404


class TestTheCartParsesItsBodyOncePerState:
    def test_reads_share_one_parse_until_the_body_changes(self, cart):
        first = cart._read_data

        assert cart._read_data is first

        cart.cart_body["currency_code"] = "PLN"  # changed in place, as views/order.py does

        assert cart._read_data is not first
        assert cart._read_data.currency_code == "PLN"

    def test_as_data_still_hands_out_a_fresh_copy(self, cart):
        assert cart.as_data is not cart.as_data
