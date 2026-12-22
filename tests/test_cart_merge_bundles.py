# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Bundle contents and options across a guest cart merge, v1 and v2.

The merge summed the lines by SKU and dropped `sub_items`, so a "pick N" bundle came back with its default contents,
or out of stock when it has none. The cart resolves contents per SKU, so two different fillings of one bundle do not
fit in it: that merge is refused.
"""

from decimal import Decimal

import pytest
from django_pim.models import BundleLink, Product, ProductBundle, RealProduct
from django_pim.models.product_bundle.bundle_link import BundleSection
from django_pricemanager.models import Price
from django_pricemanager.models import ProductRepresentation as PricedProduct

from django_checkout.domain.cart import process_cart
from django_checkout.domain.dto.cart import CartRequest
from django_checkout.domain.dto.item import ItemData, SkuQuantityData
from django_checkout.models import Cart, Stock
from django_checkout.services import cart_service
from tests.test_cart_merge import _cart, _merge_v1, _merge_v2, shop  # noqa: F401 - fixture
from tests.test_gratis_stock import GIFT_SKU as MUG
from tests.test_gratis_stock import TRIGGER_SKU as COFFEE
from tests.test_gratis_stock import (  # noqa: F401 - fixtures
    catalog,
    coffee_in_stock,
    pim_channel,
    priced_catalog,
    supplier,
)

BUNDLE = "ENT-PICK-12"

pytestmark = pytest.mark.django_db


@pytest.fixture(params=["v2", "v1"])
def merge(request, api_key, channel, customer):
    """Merge through each API version."""

    def merge_v2(target, guest, operation="add"):
        return _merge_v2(api_key, channel, customer.user, target, guest, operation)

    def merge_v1(target, guest, operation="add"):
        return _merge_v1(api_key, channel, customer.user, guest, operation)

    return merge_v2 if request.param == "v2" else merge_v1


@pytest.fixture
def bundle(shop, monkeypatch):  # noqa: F811
    """A "pick 12" bundle of coffee (the default) and mugs; its contents are the shopper's choice."""
    coffee, mug = (Product.objects.get(real_product__sku=sku) for sku in (COFFEE, MUG))
    record = ProductBundle.objects.create(
        real_product=RealProduct.objects.create(sku=BUNDLE), shop=coffee.shop, feature_set=coffee.feature_set
    )
    section = BundleSection.objects.create(idx="contents")
    for product, is_default in ((coffee, True), (mug, False)):
        BundleLink.objects.create(
            product_bundle=record,
            subproduct=product,
            section=section,
            quantity=12,
            is_required=False,
            is_default=is_default,
            can_change_quantity=True,
        )
    Stock.objects.update(quantity=1000)
    price = Price.objects.get(product__sku=COFFEE)
    price.pk = None
    price.product = PricedProduct.objects.create(tax_class=price.product.tax_class, sku=BUNDLE)
    price.save()
    _limit_bundles(monkeypatch, 12)
    return record


def _limit_bundles(monkeypatch, limit):
    monkeypatch.setattr(ProductBundle, "get_min_limit_bundle", lambda self: limit)
    monkeypatch.setattr(ProductBundle, "get_max_limit_bundle", lambda self: limit)


def _bundle_cart(channel, picks, quantity=1, customer=None, extra=None):
    """A cart with the bundle filled with `picks`, as the v1 cart body sends it."""
    body = CartRequest.factory()
    body.language_code, body.currency_code, body.country_code = "en", "EUR", "PL"
    sub_items = [SkuQuantityData(sku=sku, quantity=Decimal(count)) for sku, count in picks.items()]
    body.cart.items.append(
        ItemData(sku=BUNDLE, quantity=Decimal(quantity), offer_price=None, extra=extra, sub_items=sub_items)
    )
    data, _ = process_cart(channel, body, customer=customer)
    record = Cart.create(data, channel, customer=customer)
    record.save()
    return record


def _body(response) -> str:
    return str(getattr(response, "data", None) or response.content)


def _contents(record) -> list[tuple[str, int, str, dict[str, int]]]:
    record.refresh_from_db()
    return [
        (item.sku, int(item.quantity), item.status.value, {sub.sku: int(sub.quantity) for sub in item.sub_items or []})
        for item in record.as_data.cart.items
    ]


def test_the_customers_bundle_keeps_its_picks(merge, shop, bundle, customer):  # noqa: F811
    """The guest cart holds another product; the customer's bundle came back with the default contents."""
    target = _bundle_cart(shop, {MUG: 12}, quantity=2, customer=customer)
    guest = _cart(shop, [(COFFEE, 1)])

    response = merge(target, guest)

    assert response.status_code == 200
    assert _contents(target) == [(BUNDLE, 2, "valid", {MUG: 24}), (COFFEE, 1, "valid", {})]


def test_equal_picks_add_up(merge, shop, bundle, customer):  # noqa: F811
    target = _bundle_cart(shop, {MUG: 8, COFFEE: 4}, quantity=2, customer=customer)
    guest = _bundle_cart(shop, {COFFEE: 4, MUG: 8})

    response = merge(target, guest)

    assert response.status_code == 200
    assert _contents(target) == [(BUNDLE, 3, "valid", {COFFEE: 12, MUG: 24})]


@pytest.mark.parametrize("guest_line", [{"picks": {MUG: 12}}, {"picks": {COFFEE: 12}, "extra": {"wrap": "red"}}])
def test_one_bundle_with_two_contents_is_a_409(merge, shop, bundle, customer, guest_line):  # noqa: F811
    """A cart resolves contents per SKU: of two lines of one bundle, one would get the other's contents."""
    target = _bundle_cart(shop, {COFFEE: 12}, customer=customer)
    guest = _bundle_cart(shop, **guest_line)

    response = merge(target, guest)

    assert response.status_code == 409
    assert "BUNDLE_LINES_CONFLICT" in _body(response)
    assert _contents(target) == [(BUNDLE, 1, "valid", {COFFEE: 12})]
    assert _contents(guest) == [(BUNDLE, 1, "valid", guest_line["picks"])]


def test_override_takes_the_guests_picks(merge, shop, bundle, customer):  # noqa: F811
    target = _bundle_cart(shop, {COFFEE: 12}, customer=customer)
    guest = _bundle_cart(shop, {MUG: 12})

    response = merge(target, guest, operation="override")

    assert response.status_code == 200
    assert _contents(target) == [(BUNDLE, 1, "valid", {MUG: 12})]


def test_a_fixed_bundle_follows_its_definition(merge, shop, bundle, customer, monkeypatch):  # noqa: F811
    """Without limits nothing is picked: a definition changed between the two carts is no conflict."""
    _limit_bundles(monkeypatch, None)
    target = _bundle_cart(shop, {}, customer=customer)
    BundleLink.objects.filter(subproduct__real_product__sku=MUG).update(quantity=6)
    guest = _bundle_cart(shop, {})

    response = merge(target, guest)

    assert response.status_code == 200
    assert _contents(target) == [(BUNDLE, 2, "valid", {COFFEE: 24, MUG: 12})]


def test_lines_with_different_extra_stay_apart(merge, shop, customer):  # noqa: F811
    """They were summed into one line with the guest's `extra`: the customer's engraving was gone."""
    target, guest = _cart(shop, [(COFFEE, 1)], customer), _cart(shop, [(COFFEE, 1)])
    for record, engraving in ((target, "A"), (guest, "B")):
        record.cart_body["cart"]["items"][0]["extra"] = {"engraving": engraving}
        record.save()

    response = merge(target, guest)

    assert response.status_code == 200
    target.refresh_from_db()
    assert [(item.extra, int(item.quantity)) for item in target.as_data.cart.items] == [
        ({"engraving": "A"}, 1),
        ({"engraving": "B"}, 1),
    ]


def test_a_cart_reloaded_from_its_raw_body_keeps_the_picks():
    """The loader falls back to the raw body when the stored cart no longer fits the schema."""
    raw = {"sku": BUNDLE, "quantity": "2", "sub_items": [{"sku": MUG, "quantity": "24"}]}

    (line,) = cart_service._build_items_from_list([raw])

    assert line.sub_items == [SkuQuantityData(sku=MUG, quantity=Decimal(12))]
