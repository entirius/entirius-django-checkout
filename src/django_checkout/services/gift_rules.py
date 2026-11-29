# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A gift rule is offered only through its codes and never applies automatically.

The cart offers a gift rule (``gratis_stepped``, ``gratis_by_sku_in_cart``) by looping over its codes
(``get_all_available_gratis_rules``), and the automatic path leaves gift rules out (``validate_discounts``). So an
automatic gift rule never reaches a cart, with or without a code: every write path refuses it
(``refuse_automatic_gift``). A gift rule without a code cannot be refused when it is created, since codes are added
after the rule; ``not_offerable_reason`` names that state, the admin API returns it with the rule, and the
``django_checkout.W004`` check lists the active rules stored that way.
"""

from typing import get_args

from django.db.models import Count, Q, QuerySet

from django_checkout.models import DiscountRuleCode, ModifiersForDiscountRule
from django_checkout.schemas.responses.discount import NotOfferableReason
from django_checkout.services.exceptions import ClientError

GIFT_MODIFIERS = frozenset({ModifiersForDiscountRule.GRATIS_STEPPED, ModifiersForDiscountRule.GRATIS_BY_SKU_IN_CART})
AUTOMATIC_GIFT, GIFT_WITHOUT_CODE = get_args(NotOfferableReason)  # the response schema declares the values
_REFUSAL = (
    "A gift rule ({modifier}) is offered to shoppers only through its codes and never applies automatically; "
    "set automatic_applications to false and give the rule a code."
)


class AutomaticGiftRule(ClientError, ValueError):
    """A write would store a gift rule with ``automatic_applications``; ``field`` is the request field to name."""

    def __init__(self, field: str, modifier: str):
        super().__init__(_REFUSAL.format(modifier=modifier))
        self.field = field


def refuse_automatic_gift(modifier: str, automatic: bool, *, field: str = "automatic_applications") -> None:
    """Raise ``AutomaticGiftRule`` for a gift modifier together with ``automatic_applications``."""
    if automatic and modifier in GIFT_MODIFIERS:
        raise AutomaticGiftRule(field, modifier)


def not_offerable_reason(rule: DiscountRuleCode, code_count: int) -> NotOfferableReason | None:
    """Why the cart never offers this rule: ``automatic_gift``, ``gift_without_code``, or None."""
    if rule.modifier not in GIFT_MODIFIERS:
        return None
    if rule.automatic_applications:
        return AUTOMATIC_GIFT
    return None if code_count else GIFT_WITHOUT_CODE


def stored_unofferable_gifts() -> QuerySet:
    """Active gift rules the cart never offers: automatic, or without a code."""
    return (
        DiscountRuleCode.objects.filter(modifier__in=GIFT_MODIFIERS, is_active=True)
        .annotate(code_total=Count("codes"))
        .filter(Q(automatic_applications=True) | Q(code_total=0))
        .prefetch_related("channels")
        .order_by("pk")
    )
