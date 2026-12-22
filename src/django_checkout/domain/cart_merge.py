# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from collections.abc import Iterable

from django_utils.api.exceptions import APIException

from django_checkout.domain.dto.item import ItemData, SkuQuantityData, ValidatedItemData
from django_checkout.domain.quantities import _fetch_bundle_limits


class BundleLinesConflict(APIException):
    """The merged cart would need two lines of one bundle SKU. 409, nothing is merged."""

    status = "BUNDLE_LINES_CONFLICT"
    message = "The carts hold the same bundle with different contents or options."
    status_code = 409


def merge_cart_lines(customer_items: Iterable, guest_items: Iterable, operation: str = "add") -> list[ItemData]:
    """Request lines for a guest cart merged into a customer cart.

    Equal lines (SKU, `extra`, bundle picks) add up their quantity; the guest's `voucher_gift` wins.
    Gift lines stay out: a gift is not bought, it comes back from its code when the merged cart is processed.

    The cart resolves bundle contents per SKU, so it cannot hold two lines of one bundle: the last line's
    contents would replace the other's. Such a merge is refused with `BundleLinesConflict`.
    """
    ordered = list(guest_items) if operation == "override" else [*customer_items, *guest_items]
    bought = [item for item in ordered if not getattr(item, "is_gratis", False)]
    bundle_skus = {item.sku for item in bought if item.sub_items}
    # Without limits the contents come from the bundle definition, there is nothing picked to keep.
    pick_skus = _fetch_bundle_limits(list(bundle_skus)) if bundle_skus else {}

    lines: dict[tuple, ItemData] = {}
    for item in bought:
        picks = _unit_picks(item) if item.sku in pick_skus else {}
        key = (item.sku_identifier, frozenset(picks.items()))
        if key not in lines:
            lines[key] = _request_line(item, picks)
            continue
        line = lines[key]
        line.quantity += item.quantity
        line.voucher_gift = item.voucher_gift if item.voucher_gift is not None else line.voucher_gift

    _refuse_repeated_bundles([line.sku for line in lines.values() if line.sku in bundle_skus])
    return list(lines.values())


def _unit_picks(item: ItemData) -> dict:
    """Sub-item quantities of one bundle: a validated line stores them for the whole line."""
    units = item.quantity if isinstance(item, ValidatedItemData) and item.quantity else 1
    return {sub.sku: sub.quantity / units for sub in item.sub_items or [] if sub.quantity}


def _request_line(item: ItemData, picks: dict) -> ItemData:
    return ItemData(
        sku=item.sku,
        quantity=item.quantity,
        offer_price=None,
        extra=item.extra,
        sub_items=[SkuQuantityData(sku=sku, quantity=quantity) for sku, quantity in picks.items()] or None,
        voucher_gift=item.voucher_gift,
    )


def _refuse_repeated_bundles(skus: list[str]) -> None:
    repeated = sorted({sku for sku in skus if skus.count(sku) > 1})
    if repeated:
        raise BundleLinesConflict(data={"skus": repeated})
