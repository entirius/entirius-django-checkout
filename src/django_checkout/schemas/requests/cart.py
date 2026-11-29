# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from pydantic import BaseModel, Field, ValidationInfo, field_validator
from pydantic_core import PydanticCustomError

from django_checkout import settings as checkout_settings
from django_checkout.domain.payment_redirect_target import is_allowed_continue_url

# Opaque to checkout, but persisted verbatim into cart_body/order_body and echoed on
# every GET — bound it so an anonymous caller can't write an unbounded blob.
_VOUCHER_GIFT_MAX_KEYS = 12
_VOUCHER_GIFT_MAX_VALUE_LEN = 512
_VOUCHER_GIFT_MAX_TOTAL_LEN = 2048


class ItemInput(BaseModel):
    sku: str = Field(description="Product SKU", examples=["ENT-S004"])
    quantity: int = Field(ge=0, description="Quantity", examples=[2])
    offer_price: float | None = Field(None, description="Per-item price override (optional)")
    extra: dict | None = Field(None, description="Custom product options (optional)")
    voucher_gift: dict | None = Field(
        None, description="Gift-card personalization + design choice (opaque here; the voucher module validates it)"
    )

    @field_validator("voucher_gift")
    @classmethod
    def _bound_voucher_gift(cls, value: dict | None) -> dict | None:
        """Reject oversized / nested / key-flooded gift blobs (opaque but bounded)."""
        if value is None:
            return None
        if len(value) > _VOUCHER_GIFT_MAX_KEYS:
            raise ValueError(f"voucher_gift accepts at most {_VOUCHER_GIFT_MAX_KEYS} keys")
        total = 0
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("voucher_gift keys must be strings")
            if item is None:
                continue
            if isinstance(item, (dict, list)):
                raise ValueError("voucher_gift values must be scalars (no nesting)")
            text = str(item)
            if len(text) > _VOUCHER_GIFT_MAX_VALUE_LEN:
                raise ValueError(f"voucher_gift['{key}'] exceeds {_VOUCHER_GIFT_MAX_VALUE_LEN} chars")
            total += len(key) + len(text)
        if total > _VOUCHER_GIFT_MAX_TOTAL_LEN:
            raise ValueError(f"voucher_gift exceeds {_VOUCHER_GIFT_MAX_TOTAL_LEN} chars total")
        return value


class AddressInput(BaseModel):
    firstname: str = Field(description="First name", examples=["Jan"])
    lastname: str = Field(description="Last name", examples=["Kowalski"])
    street: str = Field(description="Street address", examples=["Marszalkowska 89"])
    city: str = Field(description="City", examples=["Warszawa"])
    postcode: str = Field(description="Postal code", examples=["00-001"])
    country_code: str = Field(min_length=2, max_length=2, description="ISO 2-letter country code", examples=["PL"])
    telephone: str = Field(description="Phone number", examples=["500500500"])
    dialling_code: str = Field(description="International dialling code", examples=["+48"])
    company: str | None = Field(None, description="Company name")
    is_company: bool = Field(False, description="Company address flag")
    tax_id: str | None = Field(None, description="Tax ID")
    address_id: int | None = Field(None, description="Accounts address PK (passthrough)")
    external_id: str | None = Field(None, description="External system ID")
    source: str | None = Field(None, description="'address_book' or 'manual'")


class BillingAddressInput(AddressInput):
    email: str = Field(description="Billing email", examples=["jan@example.com"])
    requested_invoice: bool = Field(False, description="Request invoice")
    vat_validation_status: bool | None = Field(None, description="VAT validation result")


class DiscountInput(BaseModel):
    code: str = Field(description="Discount code", examples=["SUMMER20"])
    sku: str | None = Field(None, description="Gratis product SKU (gratis modifiers only)")
    quantity: int | None = Field(None, description="Gratis quantity (gratis modifiers only)")


class DeliveryPointInput(BaseModel):
    code: str = Field(description="Delivery point code", examples=["WAW123"])
    name: str | None = Field(None, description="Point name")
    address: str | None = Field(None, description="Point address")
    city: str | None = Field(None, description="Point city")
    postcode: str | None = Field(None, description="Point postal code")


# --- Endpoint-specific request bodies ---


class CartCreateRequest(BaseModel):
    """POST carts/ — create a new cart."""

    items: list[ItemInput] = Field(description="Initial cart items")
    currency_code: str = Field(min_length=3, max_length=3, description="Currency ISO code", examples=["EUR"])
    language_code: str | None = Field(
        None,
        min_length=2,
        max_length=2,
        description="Language ISO2, any case; a language the channel lacks, or none, is the channel default",
        examples=["en"],
    )
    country_code: str | None = Field(None, min_length=2, max_length=2, description="Country ISO2", examples=["PL"])


class ItemsPatchRequest(BaseModel):
    """PATCH carts/{id}/items/ — update cart items, the cart's language, or both."""

    language_code: str | None = Field(
        None,
        min_length=2,
        max_length=2,
        description=(
            "Language ISO2, any case: a language of the channel becomes the cart's language in this write; "
            "a language the channel lacks, or none, keeps the stored one"
        ),
        examples=["pl"],
    )
    items: list[ItemInput] | None = Field(
        None,
        validate_default=True,
        description=(
            "Full item list (replaces existing). Required unless `language_code` is sent: without it the stored "
            "lines stay as they are"
        ),
    )

    @field_validator("items")
    @classmethod
    def _items_or_language(cls, items: list[ItemInput] | None, info: ValidationInfo) -> list[ItemInput] | None:
        # language_code is declared first, so it is validated (and in info.data) by now.
        if items is None and info.data.get("language_code") is None:
            raise PydanticCustomError("missing", "Field required")
        return items


class AddressesPatchRequest(BaseModel):
    """PATCH carts/{id}/addresses/ — set billing and/or shipping address."""

    billing_address: BillingAddressInput | None = None
    shipping_address: AddressInput | None = Field(None, description="Null = same as billing")


class DiscountsPatchRequest(BaseModel):
    """PATCH carts/{id}/discounts/ — apply or remove discount codes."""

    codes: list[DiscountInput] = Field(
        default_factory=list, description="Discount codes to apply (at most `MAX_DISCOUNT_CODES_PER_REQUEST`, 10)"
    )
    clear: bool = Field(False, description="Remove all manual codes (automatic rules stay)")

    @field_validator("codes")
    @classmethod
    def _bounded_codes(cls, value: list[DiscountInput]) -> list[DiscountInput]:
        limit = checkout_settings.MAX_DISCOUNT_CODES_PER_REQUEST
        if len(value) > limit:
            raise ValueError(f"At most {limit} discount codes per request.")
        return value


class ShippingPatchRequest(BaseModel):
    """PATCH carts/{id}/shipping/ — select shipping method."""

    code: str = Field(description="Shipping method code", examples=["std_delivery"])
    delivery_point: DeliveryPointInput | None = Field(None, description="Pickup point (for inpost/pickup_point)")


class PaymentPatchRequest(BaseModel):
    """PATCH carts/{id}/payment/ — select payment method."""

    code: str = Field(description="Payment method code", examples=["payu"])
    bank_id: int | None = Field(None, description="Bank ID (Przelewy24)")
    card: str | None = Field(None, description="Saved card token")
    save_card: bool = Field(False, description="Save card for future use")
    pay_code: str | None = Field(
        None,
        max_length=256,
        description="Voucher code(s) to apply via this payment method, format 'CODE:PIN,CODE2' (PIN optional per code).",
        examples=["26WT1234:1234"],
    )
    continue_url: str | None = Field(
        None,
        max_length=2048,
        description=(
            "Where the payment gateway sends the customer back after paying; `<order_id>` is replaced by the order "
            "number. A scheme in `PAYMENT_REDIRECT_DIRECT_SCHEMES` goes to the gateway as it is, any other target "
            "must pass the payment bridge (`PAYMENT_REDIRECT_BRIDGE_TARGET_SCHEMES`, `PAYMENT_REDIRECT_ALLOWED_HOSTS` "
            "for http/https). Stored with the payment method, never returned in a response."
        ),
        examples=["https://shop.example.org/checkout/success?ref=<order_id>"],
    )

    @field_validator("continue_url")
    @classmethod
    def _allowed_return_target(cls, value: str | None) -> str | None:
        """The gateway call refuses any other target; refusing it here tells the client before the order.

        Stored as checked: the gateway gets the URL as stored, and an empty one is no URL (as the gateway call reads it).
        """
        value = value.strip() if value else value
        if not value:
            return None
        if not is_allowed_continue_url(value):
            raise ValueError("continue_url target is not allowed")
        return value


class CartMergeRequest(BaseModel):
    """POST carts/{id}/merge/ — merge guest cart into customer cart."""

    guest_cart_id: str = Field(description="Guest cart UUID to merge from")
    operation: str = Field("add", description="'add' (sum qty) or 'override' (replace)")
