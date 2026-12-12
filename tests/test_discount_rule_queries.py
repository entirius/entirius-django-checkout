# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Discount validation reads a rule's modes of action with a fixed number of queries.

Every cart write validates the discounts, and every gift rule and automatic rule goes through the product filter:
customer modes of action were read with two queries per rule (up to four per mode), and the product filter ran an
exists() per group and per filter dimension. Both now answer the same rules and products with a few queries.
"""

from decimal import Decimal

import pytest
from django.db import connection
from django.db.models import Q
from django.test.utils import CaptureQueriesContext

from django_checkout.domain.dto.cart import CartData
from django_checkout.domain.dto.item import ValidatedItemData
from django_checkout.domain.validators.discounts import customer_modifier_filter, validate_discounts
from django_checkout.enums import ItemStatus
from django_checkout.models import (
    DiscountCode,
    DiscountCustomerModeOfAction,
    DiscountModeOfAction,
    DiscountRuleCode,
    ProductRepresentation,
)
from django_checkout.models.discount_customer_mode_of_actions import DiscountModeOfActionType
from django_checkout.worker import discount_worker

pytestmark = pytest.mark.django_db


def _rule(channel, name, **fields):
    rule = DiscountRuleCode.objects.create(name=name, modifier="percent_discount", extra_value=10, **fields)
    rule.channels.add(channel)
    return rule


def _legacy_customer_modifier_filter(discount_rule_query, customer):
    """The filter as it was before 8.8.6 (two queries per rule): the reference the new one must match."""
    main_discount_rule_filters = []
    discount_rule_query = discount_rule_query.distinct()
    for discount_rule in discount_rule_query:
        for take_common_part in [True, False]:
            filters_discount_rule = []
            modes = discount_rule.discount_customer_mode_of_actions_rule.filter(
                take_common_part=take_common_part
            ).order_by("is_inclusion_or_exclusion")
            for mode in modes:
                filters_mode = []
                group_exists = mode.groups.exists()
                customer_exists = mode.customers.exists()
                if (group_exists or customer_exists) and not customer:
                    filters_discount_rule.append(~Q(pk=discount_rule.pk))
                    continue
                negate = mode.is_inclusion_or_exclusion == DiscountModeOfActionType.EXCLUSION
                if customer_exists:
                    listed = mode.customers.filter(pk=customer.pk).exists()
                    filters_mode.append(
                        Q(pk=discount_rule.pk, _negated=negate) if listed else ~Q(pk=discount_rule.pk, _negated=negate)
                    )
                if group_exists:
                    listed = customer.group is not None and mode.groups.filter(pk=customer.group.pk).exists()
                    filters_mode.append(
                        Q(pk=discount_rule.pk, _negated=negate) if listed else ~Q(pk=discount_rule.pk, _negated=negate)
                    )
                if filters_mode:
                    filters_discount_rule.append(Q(*filters_mode, _connector=Q.AND))
            if filters_discount_rule:
                connector = Q.AND if take_common_part else Q.OR
                main_discount_rule_filters.append(Q(*filters_discount_rule, _connector=connector))
    main_discount_rule_filters = Q(*main_discount_rule_filters, _connector=Q.OR) if main_discount_rule_filters else Q()
    return discount_rule_query.filter(main_discount_rule_filters)


def _allowed(rules, customer, filter_rules=customer_modifier_filter):
    query = DiscountRuleCode.objects.filter(pk__in=[rule.pk for rule in rules]).order_by("priority")
    return set(filter_rules(query, customer).values_list("name", flat=True))


@pytest.fixture
def group(db):
    from django_accounts.models import Group

    return Group.objects.create(code="vip", name="VIP")


@pytest.fixture
def rules(channel, customer, group):
    """One rule per kind of customer mode of action."""
    open_rule = _rule(channel, "open")
    listed = _rule(channel, "listed customer")
    DiscountCustomerModeOfAction.objects.create(rule=listed).customers.add(customer)
    excluded = _rule(channel, "excluded customer")
    DiscountCustomerModeOfAction.objects.create(
        rule=excluded, is_inclusion_or_exclusion=DiscountModeOfActionType.EXCLUSION
    ).customers.add(customer)
    for_group = _rule(channel, "group")
    DiscountCustomerModeOfAction.objects.create(rule=for_group).groups.add(group)
    both = _rule(channel, "customer and group")
    for groups, customers in (([group], []), ([], [customer])):
        mode = DiscountCustomerModeOfAction.objects.create(rule=both, take_common_part=True)
        mode.groups.set(groups)
        mode.customers.set(customers)
    return [open_rule, listed, excluded, for_group, both]


class TestCustomerModesOfAction:
    """Same rules allowed as before for a guest, a listed customer (in and out of the group) and anyone else."""

    def _assert_same(self, rules, customer):
        assert _allowed(rules, customer) == _allowed(rules, customer, _legacy_customer_modifier_filter)

    def test_a_guest(self, rules):
        self._assert_same(rules, None)

    def test_a_listed_customer_outside_the_group(self, rules, customer):
        self._assert_same(rules, customer)

    def test_a_listed_customer_in_the_group(self, rules, customer, group):
        customer.group = group
        customer.save()

        self._assert_same(rules, customer)

    def test_another_customer(self, rules, group):
        from django.contrib.auth import get_user_model
        from django_accounts.models import Customer

        user = get_user_model().objects.create_user(
            username="other",
            password="x",  # noqa: S106 - test user
            email="other@test.com",
        )
        other = Customer.objects.create(user=user, group=group)

        self._assert_same(rules, other)

    def test_reads_every_mode_of_action_in_one_query(self, channel, customer):
        many = []
        for i in range(10):
            rule = _rule(channel, f"rule {i}")
            DiscountCustomerModeOfAction.objects.create(rule=rule).customers.add(customer)
            many.append(rule)

        with CaptureQueriesContext(connection) as queries:
            _allowed(many, customer)

        assert len(queries) == 2  # the modes of action, then the filtered rules


class TestValidationReadsCodesOfAutomaticRulesOnly:
    def test_the_code_pool_of_a_code_rule_is_not_loaded(self, channel):
        pool = _rule(channel, "code pool")
        DiscountCode.objects.bulk_create(DiscountCode(rule=pool, code=f"POOL{i}") for i in range(50))
        automatic = _rule(channel, "cascade", automatic_applications=True)
        DiscountCode.objects.create(rule=automatic, code="CASCADE")
        cart = CartData.factory()

        with CaptureQueriesContext(connection) as queries:
            validated = validate_discounts(cart_data=cart, total_price=Decimal("100"), channel=channel)

        assert [data.code for data, _ in validated] == ["CASCADE"]
        code_reads = [q["sql"] for q in queries if 'FROM "django_checkout_discountcode"' in q["sql"]]
        assert len(code_reads) == 1
        assert str(automatic.pk) in code_reads[0] and str(pool.pk) not in code_reads[0].split("IN (")[-1]


@pytest.fixture
def catalog(channel, default_language, default_currency):
    """Three products of the checkout channel; the first two in one category."""
    from django_pim.models import Channel as PimChannel
    from django_pim.models import FeatureSet, Product, ProductCategory, ProductInCategory, RealProduct

    shop = PimChannel.objects.create(
        idx=channel.idx, name="Shop", default_language=default_language, default_currency=default_currency
    )
    feature_set = FeatureSet.objects.create(idx="default", name="Default")
    category = ProductCategory.objects.create(idx="soothers", shop=shop)
    products = {}
    for sku in ("A", "B", "C"):
        products[sku] = Product.objects.create(
            real_product=RealProduct.objects.create(sku=sku), shop=shop, feature_set=feature_set
        )
        ProductRepresentation.objects.create(sku=sku, channel=channel)
    for sku in ("A", "B"):
        ProductInCategory.objects.create(product=products[sku], category=category)
    return products, category


def _cart_of(*skus):
    cart = CartData.factory()
    cart.items = [
        ValidatedItemData.invalid_factory(sku=sku, status=ItemStatus.VALID, is_gratis=False, quantity=1) for sku in skus
    ]
    return cart


def _eligible(rule, cart, channel):
    products = discount_worker.filter_by_inclusion_and_exclusion(rule, cart, channel=channel)
    return set(products.values_list("real_product__sku", flat=True))


class TestRuleProductFilter:
    """Which cart products a rule's modes of action select, read with two queries per group of modes."""

    def test_category_inclusion_with_product_exclusion(self, catalog, channel):
        products, category = catalog
        rule = _rule(channel, "soothers but B")
        DiscountModeOfAction.objects.create(rule=rule).categories.add(category)
        DiscountModeOfAction.objects.create(
            rule=rule, is_inclusion_or_exclusion=DiscountModeOfActionType.EXCLUSION
        ).products.add(products["B"])

        assert _eligible(rule, _cart_of("A", "B", "C"), channel) == {"A"}

    def test_a_rule_without_modes_of_action_takes_the_whole_cart(self, catalog, channel):
        rule = _rule(channel, "everything")

        assert _eligible(rule, _cart_of("A", "C"), channel) == {"A", "C"}

    def test_queries_do_not_grow_with_the_filters_a_mode_sets(self, catalog, channel):
        products, category = catalog
        rule = _rule(channel, "soothers")
        mode = DiscountModeOfAction.objects.create(rule=rule)
        mode.categories.add(category)
        mode.products.add(products["C"])

        with CaptureQueriesContext(connection) as queries:
            eligible = _eligible(rule, _cart_of("A", "B", "C"), channel)

        assert eligible == {"A", "B", "C"}
        assert len(queries) <= 5  # 18 before: an exists() per group and per filter
