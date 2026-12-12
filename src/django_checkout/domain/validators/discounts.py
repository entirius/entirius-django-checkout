# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

from django.db.models import BooleanField, Exists, F, OuterRef, Q, Value
from django.forms.models import model_to_dict
from django.utils import timezone

from django_checkout.domain.dto.cart import CartData
from django_checkout.domain.dto.discount import ValidatedDiscountData
from django_checkout.domain.dto.discount_items import DiscountItems
from django_checkout.enums import ItemStatus
from django_checkout.models import DiscountCode, DiscountRuleCode, ModifiersForDiscountRule, Order
from django_checkout.models.discount_customer_mode_of_actions import DiscountModeOfActionType
from django_checkout.models.discount_rule_code import TargetForDiscountRule

if TYPE_CHECKING:
    from django_checkout.models.channel import Channel


def get_highest_quantity(cart_data: CartData | DiscountItems):
    if not cart_data.items:
        return 0

    all_quantity = [item.quantity for item in cart_data.get_valid_items() if item.quantity]
    if all_quantity:
        return max(all_quantity)
    else:
        return 0


def _customer_modes_of_action(discount_rule_query, customer) -> list:
    """Customer modes of action of every rule in the query, with the customer checks answered in one query.

    Replaces two queries per rule and up to four per mode of action. Rules are read as a subquery, so the
    caller's query (and its prefetch of every discount code) is not evaluated here.
    """
    from django_checkout.models import DiscountCustomerModeOfAction

    modes = DiscountCustomerModeOfAction.objects.filter(rule__in=discount_rule_query.values("pk")).annotate(
        has_customers=Exists(
            DiscountCustomerModeOfAction.customers.through.objects.filter(
                discountcustomermodeofaction_id=OuterRef("pk")
            )
        ),
        has_groups=Exists(
            DiscountCustomerModeOfAction.groups.through.objects.filter(discountcustomermodeofaction_id=OuterRef("pk"))
        ),
    )
    if customer is not None:
        group_pk = customer.group.pk if customer.group is not None else None
        modes = modes.annotate(
            customer_listed=Exists(
                DiscountCustomerModeOfAction.customers.through.objects.filter(
                    discountcustomermodeofaction_id=OuterRef("pk"), customer_id=customer.pk
                )
            ),
            group_listed=Exists(
                DiscountCustomerModeOfAction.groups.through.objects.filter(
                    discountcustomermodeofaction_id=OuterRef("pk"), group_id=group_pk
                )
            ),
        )
    return list(modes.order_by("rule_id", "is_inclusion_or_exclusion", "-id"))


def _mode_of_action_filters(mode, customer) -> list:
    """Filters one customer mode of action puts on its rule; None when the rule needs a customer and has none."""
    if (mode.has_groups or mode.has_customers) and not customer:
        return None
    negate_filter = mode.is_inclusion_or_exclusion == DiscountModeOfActionType.EXCLUSION
    filters = []
    # A listed customer (or the customer's group) keeps the rule, anyone else drops it; exclusion turns it around.
    if mode.has_customers:
        filters.append(
            Q(pk=mode.rule_id, _negated=negate_filter)
            if mode.customer_listed
            else ~Q(pk=mode.rule_id, _negated=negate_filter)
        )
    if mode.has_groups:
        listed = customer.group is not None and mode.group_listed
        filters.append(
            Q(pk=mode.rule_id, _negated=negate_filter) if listed else ~Q(pk=mode.rule_id, _negated=negate_filter)
        )
    return filters


def customer_modifier_filter(discount_rule_query, customer):
    """Narrows the rules to those the customer's modes of action allow.

    Modes of action with ``take_common_part`` are joined with AND, the others with OR, per rule; a rule
    without modes of action is not filtered.
    """
    discount_rule_query = discount_rule_query.distinct()
    modes_by_rule = {}
    for mode in _customer_modes_of_action(discount_rule_query, customer):
        modes_by_rule.setdefault(mode.rule_id, {True: [], False: []})[mode.take_common_part].append(mode)

    main_discount_rule_filters = []
    for rule_pk, modes in modes_by_rule.items():
        for take_common_part in [True, False]:
            filters_discount_rule = []
            for mode in modes[take_common_part]:
                filters = _mode_of_action_filters(mode, customer)
                if filters is None:
                    filters_discount_rule.append(~Q(pk=rule_pk))
                elif filters:
                    filters_discount_rule.append(Q(*filters, _connector=Q.AND))
            if filters_discount_rule:
                connector = Q.AND if take_common_part else Q.OR
                main_discount_rule_filters.append(Q(*filters_discount_rule, _connector=connector))
    main_discount_rule_filters = Q(*main_discount_rule_filters, _connector=Q.OR) if main_discount_rule_filters else Q()
    return discount_rule_query.filter(main_discount_rule_filters)


def get_highest_priority_rule_for_cart(rules_query, cart_data: CartData | DiscountItems, channel: "Channel"):
    """First rule in priority order that actually discounts something in this cart.

    Rule-level filters (min_order_amount, active dates, target) say nothing about whether a
    rule's mode_of_action matches any cart item. A rule that matches nothing discounts nothing,
    so it must not win priority arbitration and push other rules out of the result below.

    Matching a rule against the cart is expensive, so it is only done when the winner can
    actually change the outcome. Both callers below narrow subsets of `rules_query`, so when
    every rule shares one `combine_with_other_rules` value the filters they apply are no-ops
    and any winner gives the same result.
    """
    # imported here: discount_worker imports validate_discounts from this module
    from django_checkout.worker.discount_worker import filter_by_inclusion_and_exclusion

    if not cart_data.items:
        return rules_query.first()

    rules = list(rules_query)
    if len(rules) < 2 or all(rule.combine_with_other_rules for rule in rules):
        return rules[0] if rules else None

    for rule in rules:
        if filter_by_inclusion_and_exclusion(rule, cart_data, channel=channel).exists():
            return rule
    return None


def rule_label(rule: DiscountRuleCode, cart_codes: list[str]) -> str:
    """The code a rule goes by in the cart: the code the customer entered, else its first code, else its name.

    An automatic rule is stored in the cart under its first code, or under its name when it has none.
    """
    codes = [dc.code for dc in rule.codes.all()]
    entered = next((code for code in codes if code in cart_codes), None)
    return entered or (codes[0] if codes else rule.name)


@dataclass(frozen=True)
class CodeEligibility:
    """What a rejected code is checked against to name why it was rejected."""

    channel: "Channel | None"
    total_price: Decimal
    today: date
    is_logged: bool
    has_previous_order: bool
    uses_by_code: dict[str, int]
    currency: str | None = None


def rules_in_currency(currency: str | None) -> Q:
    """Rules a cart in ``currency`` may use: those limited to it and those with no currencies (every currency)."""
    if not currency:
        return Q()
    return Q(currencies__isnull=True) | Q(currencies__iso3=currency.upper())


def diagnose_rejected_code(code: str, eligibility: CodeEligibility) -> tuple[str, dict]:
    """Why a code the customer entered applies to nothing: ``(rejection_reason, rejection_meta)``.

    Only for codes that exist in this channel on an active, non-automatic rule; anything else (unknown, inactive,
    another channel's code) stays ``code_not_found``, so the reason never tells a shop about other shops' codes.
    A code whose rules all leave out the cart currency is ``currency_not_supported``; otherwise the checks run on the
    first code in the cart currency, in a fixed order, and the first that fails names the reason; customer filters
    and the ``max_products_qty`` threshold are not told apart and stay ``code_not_found``.
    """
    codes = DiscountCode.objects.select_related("rule").filter(
        code=code, rule__is_active=True, rule__automatic_applications=False
    )
    if eligibility.channel is not None:
        codes = codes.filter(rule__channels=eligibility.channel)
    reason, meta = _diagnose(codes, eligibility)
    return reason, {"code": code, **meta}


def _diagnose(codes, eligibility: CodeEligibility) -> tuple[str, dict]:
    in_currency = DiscountRuleCode.objects.filter(rules_in_currency(eligibility.currency))
    discount_code = codes.filter(rule__in=in_currency).order_by("pk").first()
    if discount_code:
        return _first_failed_check(discount_code, eligibility)
    if codes.exists():
        return "currency_not_supported", {"currency": eligibility.currency}
    return "code_not_found", {}


def _first_failed_check(discount_code: DiscountCode, eligibility: CodeEligibility) -> tuple[str, dict]:
    return (
        _code_check(discount_code, eligibility)
        or _rule_check(discount_code.rule, eligibility)
        or ("code_not_found", {})
    )


def _code_check(discount_code: DiscountCode, eligibility: CodeEligibility) -> tuple[str, dict] | None:
    if discount_code.active_to and discount_code.active_to < eligibility.today:
        return "expired", {"expired_at": discount_code.active_to.isoformat()}
    if discount_code.active_from and discount_code.active_from > eligibility.today:
        return "not_yet_active", {"active_from": discount_code.active_from.isoformat()}
    if discount_code.current_used >= discount_code.max_used:
        return "usage_limit_reached", {}
    per_user = discount_code.max_uses_per_user
    if per_user is not None and eligibility.uses_by_code.get(discount_code.code, 0) >= per_user:
        return "per_user_limit_reached", {}
    return None


def _rule_check(rule: DiscountRuleCode, eligibility: CodeEligibility) -> tuple[str, dict] | None:
    if rule.min_order_amount > eligibility.total_price:
        return "min_order_not_met", {"min_order_amount": str(rule.min_order_amount)}
    if rule.target == TargetForDiscountRule.FIRST_ORDER_LOGGED and not eligibility.is_logged:
        return "login_required", {}
    if rule.target != TargetForDiscountRule.ALL and eligibility.has_previous_order:
        return "first_order_only", {}
    return None


def is_currency_supported_by_discount(extra_value, currency_code):
    """
    Sprawdza czy waluta jest obsługiwana przez regułę rabatową.
    Zwraca True jeśli:
    - extra_value jest prostą wartością (int/float) - obsługuje wszystkie waluty
    - extra_value jest dict ale nie ma kluczy walutowych - obsługuje wszystkie waluty
    - extra_value jest dict z kluczami walutowymi i zawiera currency_code
    Zwraca False jeśli:
    - extra_value jest dict z kluczami walutowymi ale nie zawiera currency_code
    """
    if not currency_code:
        return True

    if isinstance(extra_value, (int, float)):
        return True

    if isinstance(extra_value, list):
        return True

    if isinstance(extra_value, dict):
        if not extra_value:
            return True

        first_key = next(iter(extra_value.keys()))
        first_value = extra_value[first_key]

        is_currency_format = (
            isinstance(first_key, str) and len(first_key) == 3 and first_key.isupper() and first_key.isalpha()
        ) or isinstance(first_value, dict)

        if is_currency_format:
            return currency_code in extra_value
        else:
            return True

    return True


def validate_discounts(
    cart_data: CartData | DiscountItems,
    total_price,
    channel: "Channel" = None,
    customer=None,
    email=None,
    allow_for_discount_codes=True,
    currency=None,
) -> tuple[list[ValidatedDiscountData], DiscountRuleCode | None]:
    # I cant change list of codes to str code (because it won't work for the previous version of checkout), so I just take first one

    discounts = cart_data.discounts if hasattr(cart_data, "discounts") else []
    if not allow_for_discount_codes:
        return [
            ValidatedDiscountData(
                code=discount.code,
                item_code=None,
                free_shipping=False,
                free_shippping_methods=[],
                price_discount=0,
                percent_discount=0,
                status=ItemStatus.INVALID,
                free_order=False,
                min_order_amount=0,
                extra_value=0,
                target=None,
                modifier=None,
                sku=None,
                quantity=0,
                clear_discounts=discount.clear_discounts,
                rejection_reason="blocked_by_price_rules",
                rejection_meta={"reason": "price_tuner"},
            )
            for discount in discounts
        ], None

    current_date = timezone.now().date()
    is_active_from = Q(codes__active_from__lte=current_date) | Q(codes__active_from__isnull=True)
    is_active_to = Q(codes__active_to__gte=current_date) | Q(codes__active_to__isnull=True)
    is_turn_on = Q(is_active=True)
    is_active = is_active_from & is_active_to & is_turn_on
    code_is_active_from = Q(active_from__lte=current_date) | Q(active_from__isnull=True)
    code_is_active_to = Q(active_to__gte=current_date) | Q(active_to__isnull=True)
    highest_quantity = get_highest_quantity(cart_data)
    highest_quantity_filter = Q(codes__max_products_qty__isnull=True) | Q(codes__max_products_qty__gt=highest_quantity)
    discount_validated = []
    is_logged = False
    if customer:
        email = customer.user.email
        is_logged = True

    have_previous_order_by_email = Order.objects.have_previous_order_by_email(channel, email)

    base_query = DiscountRuleCode.objects.select_related().filter(min_order_amount__lte=total_price)

    if channel:
        base_query = base_query.filter(channels=channel)
    base_query = base_query.filter(rules_in_currency(currency))

    if discounts:
        discount_codes = [discount.code for discount in discounts]
        # Automatic rules stay in: a write stores the applied automatic discount in the cart (a rule
        # without codes under its name) and the next write must not drop the rule for matching no code.
        base_query = base_query.filter(
            (Q(codes__code__in=discount_codes) & is_active_from & is_active_to) | Q(automatic_applications=True)
        )

    base_query = (
        base_query.annotate(
            have_previous_order_by_email=Value(have_previous_order_by_email, output_field=BooleanField()),
            is_logged=Value(is_logged, output_field=BooleanField()),
        )
        .filter(
            Q(target=TargetForDiscountRule.ALL)
            | Q(Q(target=TargetForDiscountRule.FIRST_ORDER_ALL) & Q(have_previous_order_by_email=False))
            | Q(
                Q(target=TargetForDiscountRule.FIRST_ORDER_LOGGED)
                & Q(have_previous_order_by_email=False)
                & Q(is_logged=True)
            )
        )
        .filter(is_active, highest_quantity_filter)
        .distinct()
        .order_by("priority", "automatic_applications", "created_at")
    )  # jeśli prioryty nie jest ustawione decyduje data dotania reguły

    base_query = customer_modifier_filter(base_query, customer)

    if discounts:
        query = base_query  # Already filtered for discount_codes in base_query above
    else:
        query = base_query.none()

    # Query dla reguł automatycznych (NIE filtrowany po kodach użytkownika)
    # Dzięki temu automatyczne reguły jak Kaskada będą zawsze uwzględniane
    # Codes are read only for the automatic rules (the first one names the discount): prefetching them on
    # base_query loaded every code of every rule (tens of thousands of rows) on each validation.
    query_automatic = (
        base_query.filter(automatic_applications=True)
        .exclude(modifier__in=[ModifiersForDiscountRule.GRATIS_BY_SKU_IN_CART, ModifiersForDiscountRule.GRATIS_STEPPED])
        .prefetch_related("codes")
    )
    # A gift rule is offered only through its codes: an automatic one never applies, so it does not arbitrate
    # either (it matches every product of the channel and would keep the other rules out).
    automatic_arbiters = Q(automatic_applications=True) & ~Q(
        modifier__in=[ModifiersForDiscountRule.GRATIS_BY_SKU_IN_CART, ModifiersForDiscountRule.GRATIS_STEPPED]
    )

    if discounts:
        combined_query = base_query.filter(Q(codes__code__in=discount_codes) | automatic_arbiters)
    else:
        combined_query = base_query.filter(automatic_arbiters)

    highest_priority_discount_rule = get_highest_priority_rule_for_cart(combined_query, cart_data, channel)

    if discounts:
        valid_used_codes = DiscountCode.objects.filter(
            rule=OuterRef("pk"),
            code__in=discount_codes,
            current_used__lt=F("max_used"),
        )
        query = query.filter(
            Exists(valid_used_codes),
            automatic_applications=False,
        )

    def factor_invalid_discount(rejection_reason=None, rejection_meta=None):
        return (
            ValidatedDiscountData(
                code=discount.code,
                item_code=None,
                free_shipping=False,
                free_shipping_methods=[],
                price_discount=0,
                percent_discount=0,
                status=ItemStatus.INVALID,
                free_order=False,
                min_order_amount=0,
                extra_value=0,
                target=None,
                modifier=None,
                sku=None,
                quantity=0,
                is_automatic=False,
                clear_discounts=discount.clear_discounts,
                rejection_reason=rejection_reason,
                rejection_meta=rejection_meta,
            ),
            None,
        )

    query_before_arbitration = query
    if highest_priority_discount_rule:
        if not highest_priority_discount_rule.combine_with_other_rules:
            query = query.filter(pk=highest_priority_discount_rule.pk)
            query_automatic = query_automatic.filter(pk=highest_priority_discount_rule.pk)
        else:
            query = query.filter(combine_with_other_rules=True)
            query_automatic = query_automatic.filter(combine_with_other_rules=True)

    how_many_orders_user_with_discount_code_exists = Order.objects.have_previous_order_with_discount_code(
        channel, email
    )
    code_filters = []
    for code, count in how_many_orders_user_with_discount_code_exists.items():
        code_filters.append(~Q(Q(code=code) & Q(max_uses_per_user__lte=count) & Q(max_uses_per_user__isnull=False)))

    rules_calc_pk = []

    if discounts:
        eligibility = CodeEligibility(
            channel=channel,
            total_price=total_price,
            today=current_date,
            is_logged=is_logged,
            has_previous_order=have_previous_order_by_email,
            uses_by_code=how_many_orders_user_with_discount_code_exists,
            currency=currency,
        )
        all_discount_codes = list(
            DiscountCode.objects.select_related("rule")
            .filter(rule__in=query, *code_filters)
            .filter(code_is_active_from & code_is_active_to)
        )

        valid_codes = set(dc.code for dc in all_discount_codes)

        rules_by_code = {dc.code: dc.rule for dc in all_discount_codes if dc.code in valid_codes}

        # Codes that are valid but lost priority arbitration: reported as blocked, not as unknown.
        blocked_codes = (
            set(
                DiscountCode.objects.filter(rule__in=query_before_arbitration, *code_filters)
                .filter(code_is_active_from & code_is_active_to)
                .values_list("code", flat=True)
            )
            - valid_codes
        )

        for discount in discounts:
            if getattr(discount, "is_automatic", False):
                continue
            if discount.code in valid_codes and not getattr(discount, "is_automatic", False):
                dc = rules_by_code.get(discount.code)

                if dc.pk in rules_calc_pk:
                    discount_validated.append(
                        factor_invalid_discount(
                            rejection_reason="duplicate_rule",
                            rejection_meta={"code": discount.code},
                        )
                    )
                    continue

                rules_calc_pk.append(dc.pk)

                if not is_currency_supported_by_discount(dc.extra_value, currency):
                    discount_validated.append(
                        factor_invalid_discount(
                            rejection_reason="currency_not_supported",
                            rejection_meta={"code": discount.code, "currency": currency},
                        )
                    )
                    continue

                rule_dict = model_to_dict(
                    dc, fields=["free_order", "extra_value", "min_order_amount", "target", "modifier"]
                )
                rule_dict["code"] = discount.code
                rule_dict["min_order_amount"] = float(rule_dict["min_order_amount"])
                # will be filled while calculating discount
                rule_dict["free_shipping"] = dc.free_shipping
                rule_dict["free_shipping_methods"] = []
                rule_dict["price_discount"] = 0
                rule_dict["percent_discount"] = 0
                rule_dict["item_code"] = None
                rule_dict["sku"] = getattr(discount, "sku", None)
                rule_dict["quantity"] = getattr(discount, "quantity", None)
                rule_dict["is_automatic"] = False
                rule_dict["clear_discounts"] = getattr(discount, "clear_discounts", False)
                discount_validated.append((ValidatedDiscountData(**rule_dict, status=ItemStatus.VALID), dc))
            elif discount.code in blocked_codes:
                discount_validated.append(
                    factor_invalid_discount(
                        rejection_reason="blocked_by_exclusive_rule",
                        rejection_meta={
                            "code": discount.code,
                            "blocking_code": rule_label(highest_priority_discount_rule, discount_codes),
                            "blocking_priority": highest_priority_discount_rule.priority,
                        },
                    )
                )
            else:
                discount_validated.append(factor_invalid_discount(*diagnose_rejected_code(discount.code, eligibility)))

    for qa in query_automatic:
        if not is_currency_supported_by_discount(qa.extra_value, currency):
            continue

        rule_dict = model_to_dict(qa, fields=["free_order", "extra_value", "min_order_amount", "target", "modifier"])
        # Use prefetched codes to avoid N+1 query
        codes_list = list(qa.codes.all())
        rule_dict["code"] = codes_list[0].code if codes_list else qa.name

        # will be filled while calculating discount
        rule_dict["free_shipping"] = False
        rule_dict["free_shipping_methods"] = []
        rule_dict["price_discount"] = 0
        rule_dict["percent_discount"] = 0
        rule_dict["item_code"] = None
        rule_dict["sku"] = None
        rule_dict["quantity"] = None
        rule_dict["is_automatic"] = True
        rule_dict["clear_discounts"] = False
        discount_validated.append((ValidatedDiscountData(**rule_dict, status=ItemStatus.VALID), qa))

    return discount_validated
