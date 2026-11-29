# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""An automatic gift rule never applies, so it takes no part in the priority arbitration of automatic rules.

The automatic leg of ``validate_discounts`` leaves gift rules (``gratis_stepped``, ``gratis_by_sku_in_cart``) out, but
arbitration still counted an automatic one, and a gift rule matches every product of the channel: a stored automatic
gift rule with the lowest priority, not combinable, kept every other discount out of the cart. Coded gift rules
arbitrate as before.
"""

from decimal import Decimal

import pytest
from django_pim.models import Product

from django_checkout.models import (
    DiscountCode,
    DiscountModeOfAction,
    DiscountRuleCode,
    ModifiersForDiscountRule,
)
from django_checkout.models.discount_mode_of_actions import DiscountModeOfActionType
from django_checkout.services import cart_service
from tests.test_gratis_stock import (  # noqa: F401 - fixtures
    GIFT_SKU,
    TRIGGER_SKU,
    _stock,
    catalog,
    coffee_in_stock,
    pim_channel,
    priced_catalog,
    supplier,
)

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("priced_catalog", "coffee_in_stock", "mug_in_stock")]


@pytest.fixture
def mug_in_stock(channel, request):
    """Five mugs with the supplier of ``test_gratis_stock``, so a claimed gift is granted."""
    _stock(channel, request.getfixturevalue("supplier"), GIFT_SKU, quantity=5)


def _percent(channel, name, *, priority, combinable, automatic=False, code=None):
    rule = DiscountRuleCode.objects.create(
        name=name,
        modifier=ModifiersForDiscountRule.PERCENT_DISCOUNT,
        extra_value=5,
        automatic_applications=automatic,
        combine_with_other_rules=combinable,
        priority=priority,
    )
    rule.channels.add(channel)
    if code:
        DiscountCode.objects.create(rule=rule, code=code, max_used=100)
    return rule


def _gift(channel, *, priority, automatic=False, code=None):
    """Buy the coffee, pick the mug for free; not combinable."""
    rule = DiscountRuleCode.objects.create(
        name="Mug with coffee",
        modifier=ModifiersForDiscountRule.GRATIS_BY_SKU_IN_CART,
        extra_value={"sku": [TRIGGER_SKU], "quantity": 1},
        automatic_applications=automatic,
        priority=priority,
    )
    rule.channels.add(channel)
    mode = DiscountModeOfAction.objects.create(rule=rule, is_inclusion_or_exclusion=DiscountModeOfActionType.INCLUSION)
    mode.products.add(Product.objects.get(real_product__sku=GIFT_SKU))
    if code:
        DiscountCode.objects.create(rule=rule, code=code, max_used=100)
    return rule


def _cart(channel, *codes):
    """The cart after the write, and the codes it refused with their reason (they stay out of the cart body)."""
    record, messages = cart_service.create_cart(
        channel=channel, items=[{"sku": TRIGGER_SKU, "quantity": 1}], currency_code="EUR", country_code="PL"
    )
    if codes:
        record, messages = cart_service.patch_discounts(channel=channel, cart_id=str(record.cart_id), codes=list(codes))
    refused = {d.code: d.rejection_reason for m in messages for d in getattr(m, "rejected", [])}
    return record, refused


def _applied(record) -> list[str]:
    return sorted(d["code"] for d in record.cart_body["cart"]["discounts"] if d["status"] == "valid")


def _gifts_in(record) -> list[str]:
    return [item.sku for item in record.as_data.cart.items if item.is_gratis]


def test_an_automatic_rule_that_is_no_gift_is_applied(channel):
    _percent(channel, "AUTO_5", priority=5, combinable=True, automatic=True)

    record, refused = _cart(channel)

    assert _applied(record) == ["AUTO_5"]
    assert refused == {}
    assert Decimal(record.cart_body["cart"]["discount_amount"]) > 0


def test_an_automatic_gift_rule_blocks_no_other_discount(channel):
    """Before: the gift rule won the arbitration, AUTO_5 was gone and COMB10 came back blocked_by_exclusive_rule."""
    _gift(channel, priority=0, automatic=True, code="AUTO-MUG")
    _percent(channel, "AUTO_5", priority=5, combinable=True, automatic=True)
    _percent(channel, "COMB_10", priority=10, combinable=True, code="COMB10")

    record, refused = _cart(channel, {"code": "COMB10"})

    assert _applied(record) == ["AUTO_5", "COMB10"]
    assert refused == {}
    assert _gifts_in(record) == []
    assert not record.as_data.cart.available_gratis_rules


def test_a_coded_gift_rule_still_wins_the_arbitration(channel):
    _gift(channel, priority=0, code="MUG")
    _percent(channel, "COMB_10", priority=10, combinable=True, code="COMB10")

    record, refused = _cart(channel, {"code": "MUG", "sku": GIFT_SKU, "quantity": 1}, {"code": "COMB10"})

    assert _applied(record) == ["MUG"]
    assert refused == {"COMB10": "blocked_by_exclusive_rule"}
    assert _gifts_in(record) == [GIFT_SKU]


def test_a_coded_gift_rule_still_loses_the_arbitration(channel):
    _gift(channel, priority=10, code="MUG")
    _percent(channel, "AUTO_0", priority=0, combinable=False, automatic=True)

    record, refused = _cart(channel, {"code": "MUG", "sku": GIFT_SKU, "quantity": 1})

    assert _applied(record) == ["AUTO_0"]
    assert refused == {"MUG": "blocked_by_exclusive_rule"}
    assert _gifts_in(record) == []
