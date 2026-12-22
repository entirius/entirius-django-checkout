# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""v2 Cart API views — DRF APIViews with Pydantic request/response schemas.

Each view: parse Pydantic request -> call cart_service -> build_v2_cart_response -> return.
Every write operation returns full cart state (Decision #9).
"""

import logging

from django.core.exceptions import ImproperlyConfigured
from drf_spectacular.utils import OpenApiExample, OpenApiParameter, OpenApiResponse, extend_schema
from pydantic import ValidationError as PydanticValidationError
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.authentication import JWTAuthentication

from django_checkout.api.v2.exceptions import CartMergeConflict, pydantic_error_response
from django_checkout.api.v2.mixins import CheckoutChannelMixin
from django_checkout.api.v2.openapi import CART_LANGUAGE_PARAM, CART_PARAM, CHANNEL_PARAM
from django_checkout.api.v2.permissions import GUEST_PERMISSIONS, ChannelAPIKeyPermission
from django_checkout.api.v2.throttling import (
    CartDiscountAddressThrottle,
    CartDiscountThrottle,
    CartPaymentAddressThrottle,
)
from django_checkout.domain.cart_merge import BundleLinesConflict
from django_checkout.models import Cart
from django_checkout.schemas.requests.cart import (
    AddressesPatchRequest,
    CartCreateRequest,
    CartMergeRequest,
    DiscountsPatchRequest,
    ItemsPatchRequest,
    PaymentPatchRequest,
    ShippingPatchRequest,
)
from django_checkout.schemas.responses.cart import CartV2Response
from django_checkout.services import cart_service
from django_checkout.services.cart_response_builder import build_v2_cart_response, build_v2_cart_response_fresh
from django_checkout.utils.api.throttling import throttle_ident
from django_checkout.views.countries import _build_countries_response
from django_checkout.views.gratis import _build_gratis_response
from django_checkout.views.payment import _build_payment_methods_response
from django_checkout.views.shipping import _build_shipping_methods_response

logger = logging.getLogger("checkout.v2")


@extend_schema(parameters=[CHANNEL_PARAM])
class CartCreateView(CheckoutChannelMixin, APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = GUEST_PERMISSIONS

    @extend_schema(
        summary="Create cart",
        description="Create a new cart with initial items and currency.",
        tags=["Checkout Cart"],
        request=CartCreateRequest,
        responses={201: CartV2Response},
    )
    def post(self, request, **kwargs):
        try:
            body = CartCreateRequest(**request.data)
        except PydanticValidationError as exc:
            return pydantic_error_response(exc)

        channel = self.get_channel()
        customer = self.get_customer()
        geo_country = request.headers.get("X-Country", None)

        record, messages = cart_service.create_cart(
            channel=channel,
            items=[item.model_dump() for item in body.items],
            currency_code=body.currency_code,
            language_code=body.language_code,
            country_code=body.country_code,
            customer=customer,
            geo_country=geo_country,
        )
        return Response(build_v2_cart_response(record, messages), status=status.HTTP_201_CREATED)


@extend_schema(parameters=[CHANNEL_PARAM, CART_PARAM])
class CartDetailView(CheckoutChannelMixin, APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = GUEST_PERMISSIONS

    @extend_schema(
        summary="Retrieve cart",
        description="Get cart by UUID.",
        tags=["Checkout Cart"],
        parameters=[CART_LANGUAGE_PARAM],
        responses={200: CartV2Response},
    )
    def get(self, request, cart_id, **kwargs):
        record = self.get_cart_record(cart_id)
        return Response(build_v2_cart_response_fresh(record, request.query_params.get("language")))

    @extend_schema(
        summary="Close cart",
        description="Close (deactivate) cart.",
        tags=["Checkout Cart"],
        responses={204: None},
    )
    def delete(self, request, cart_id, **kwargs):
        channel = self.get_channel()
        try:
            cart_service.close_cart(channel, cart_id, self.get_customer())
        except Cart.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response(status=status.HTTP_204_NO_CONTENT)


@extend_schema(parameters=[CHANNEL_PARAM])
class CartLatestView(CheckoutChannelMixin, APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = [ChannelAPIKeyPermission, IsAuthenticated]

    @extend_schema(
        summary="Retrieve latest cart",
        description="Get the most recent active cart for authenticated customer.",
        tags=["Checkout Cart"],
        parameters=[CART_LANGUAGE_PARAM],
        responses={200: CartV2Response},
    )
    def get(self, request, **kwargs):
        channel = self.get_channel()
        customer = self.get_customer()
        record = cart_service.get_latest_cart(channel, customer)
        if record is None:
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response(build_v2_cart_response_fresh(record, request.query_params.get("language")))


@extend_schema(parameters=[CHANNEL_PARAM, CART_PARAM])
class CartItemsView(CheckoutChannelMixin, APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = GUEST_PERMISSIONS

    @extend_schema(
        summary="Update cart items",
        description=(
            "Replace cart items. Preserves addresses, shipping, payment, discounts. With `language_code` (a language "
            "of the channel) the cart takes that language in the same write: names, messages, later the order and its "
            "e-mails follow it. A body with `language_code` alone keeps the lines as they are; a body with neither "
            "`items` nor `language_code` is a 400."
        ),
        tags=["Checkout Cart"],
        request=ItemsPatchRequest,
        responses={200: CartV2Response},
    )
    def patch(self, request, cart_id, **kwargs):
        try:
            body = ItemsPatchRequest(**request.data)
        except PydanticValidationError as exc:
            return pydantic_error_response(exc)

        channel = self.get_channel()
        customer = self.get_customer()
        geo_country = request.headers.get("X-Country", None)

        try:
            record, messages = cart_service.patch_items(
                channel=channel,
                cart_id=cart_id,
                items=None if body.items is None else [item.model_dump() for item in body.items],
                customer=customer,
                geo_country=geo_country,
                language_code=body.language_code,
            )
        except Cart.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response(build_v2_cart_response(record, messages))


@extend_schema(parameters=[CHANNEL_PARAM, CART_PARAM])
class CartAddressesView(CheckoutChannelMixin, APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = GUEST_PERMISSIONS

    @extend_schema(
        summary="Set addresses",
        description="Set billing and/or shipping address. May reset shipping method if country changes.",
        tags=["Checkout Cart"],
        request=AddressesPatchRequest,
        responses={200: CartV2Response},
    )
    def patch(self, request, cart_id, **kwargs):
        try:
            body = AddressesPatchRequest(**request.data)
        except PydanticValidationError as exc:
            return pydantic_error_response(exc)

        channel = self.get_channel()
        customer = self.get_customer()
        geo_country = request.headers.get("X-Country", None)

        try:
            record, messages = cart_service.patch_addresses(
                channel=channel,
                cart_id=cart_id,
                billing=body.billing_address.model_dump() if body.billing_address else None,
                shipping=body.shipping_address.model_dump() if body.shipping_address else None,
                customer=customer,
                geo_country=geo_country,
            )
        except Cart.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response(build_v2_cart_response(record, messages))


@extend_schema(parameters=[CHANNEL_PARAM, CART_PARAM])
class CartDiscountsView(CheckoutChannelMixin, APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = GUEST_PERMISSIONS
    throttle_classes = [CartDiscountThrottle, CartDiscountAddressThrottle]

    @extend_schema(
        summary="Apply discount codes",
        description="Apply, replace, or clear discount codes. Automatic rules always re-discovered.",
        tags=["Checkout Cart"],
        request=DiscountsPatchRequest,
        responses={200: CartV2Response},
    )
    def patch(self, request, cart_id, **kwargs):
        try:
            body = DiscountsPatchRequest(**request.data)
        except PydanticValidationError as exc:
            return pydantic_error_response(exc)

        channel = self.get_channel()
        customer = self.get_customer()
        geo_country = request.headers.get("X-Country", None)

        try:
            record, messages = cart_service.patch_discounts(
                channel=channel,
                cart_id=cart_id,
                codes=[c.model_dump() for c in body.codes],
                clear=body.clear,
                customer=customer,
                geo_country=geo_country,
            )
        except Cart.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response(build_v2_cart_response(record, messages))


@extend_schema(parameters=[CHANNEL_PARAM, CART_PARAM])
class CartShippingMethodsView(CheckoutChannelMixin, APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = GUEST_PERMISSIONS

    @extend_schema(
        summary="List available shipping methods",
        description="Returns shipping methods available for cart (based on address country, items, weight).",
        tags=["Checkout Cart"],
        parameters=[CART_LANGUAGE_PARAM],
    )
    def get(self, request, cart_id, **kwargs):
        record = self.get_cart_record(cart_id)
        language = cart_service.display_language(record, request.query_params.get("language"))
        return Response(_build_shipping_methods_response(record, lang_override=language))


@extend_schema(parameters=[CHANNEL_PARAM, CART_PARAM])
class CartShippingView(CheckoutChannelMixin, APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = GUEST_PERMISSIONS

    @extend_schema(
        summary="Select shipping method",
        description="Select a shipping method for the cart. Optionally include delivery point.",
        tags=["Checkout Cart"],
        request=ShippingPatchRequest,
        responses={200: CartV2Response},
    )
    def patch(self, request, cart_id, **kwargs):
        try:
            body = ShippingPatchRequest(**request.data)
        except PydanticValidationError as exc:
            return pydantic_error_response(exc)

        channel = self.get_channel()
        customer = self.get_customer()
        geo_country = request.headers.get("X-Country", None)

        try:
            record, messages = cart_service.patch_shipping(
                channel=channel,
                cart_id=cart_id,
                code=body.code,
                delivery_point=body.delivery_point.model_dump() if body.delivery_point else None,
                customer=customer,
                geo_country=geo_country,
            )
        except Cart.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response(build_v2_cart_response(record, messages))


@extend_schema(parameters=[CHANNEL_PARAM, CART_PARAM])
class CartPaymentMethodsView(CheckoutChannelMixin, APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = GUEST_PERMISSIONS

    @extend_schema(
        summary="List available payment methods",
        description="Returns payment methods available for cart (based on address country, currency, products).",
        tags=["Checkout Cart"],
        parameters=[CART_LANGUAGE_PARAM],
    )
    def get(self, request, cart_id, **kwargs):
        record = self.get_cart_record(cart_id)
        language = cart_service.display_language(record, request.query_params.get("language"))
        return Response(_build_payment_methods_response(record, lang_override=language))


class _CartPaymentThrottle(SimpleRateThrottle):
    """Throttle the payment PATCH by client IP and cart (H6). This endpoint carries voucher
    ``pay_code`` (code + PIN) into the voucher anti-brute-force counter, so it needs a
    rate limit independent of the per-voucher lockout — and one that applies whether the
    request is anonymous (channel key only) or JWT-authenticated (AnonRateThrottle would
    skip authenticated callers). Override the rate via
    DEFAULT_THROTTLE_RATES['checkout_cart_payment']."""

    scope = "checkout_cart_payment"
    # No class-level `rate`: SimpleRateThrottle.__init__ only calls get_rate() when the
    # attribute is falsy, so setting it here would make the override below dead code and
    # hard-wire the limit. The fallback lives in _FALLBACK_RATE instead.
    _FALLBACK_RATE = "30/minute"

    def get_cache_key(self, request, view):  # noqa: ANN001, ANN201
        # Not self.get_ident() directly: with NUM_PROXIES unset (the default) DRF trusts the
        # raw, client-supplied X-Forwarded-For chain. throttle_ident() guards that case.
        ident = throttle_ident(request, view.kwargs.get("cart_id"))
        return self.cache_format % {"scope": self.scope, "ident": ident}

    def get_rate(self) -> str:
        """Never return None or a malformed rate — in DRF that means "no throttling"."""
        try:
            rate = super().get_rate()
        except ImproperlyConfigured:  # scope missing from DEFAULT_THROTTLE_RATES
            return self._FALLBACK_RATE
        return rate if rate and "/" in rate else self._FALLBACK_RATE


@extend_schema(parameters=[CHANNEL_PARAM, CART_PARAM])
class CartPaymentView(CheckoutChannelMixin, APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = GUEST_PERMISSIONS
    throttle_classes = [_CartPaymentThrottle, CartPaymentAddressThrottle]

    @extend_schema(
        summary="Select payment method",
        description=(
            "Select a payment method. Optionally include bank ID, card token and `continue_url`, where the gateway "
            "returns the customer after paying (PayU, PayU card and BLIK, Stripe hosted checkout); 400 for a target "
            "the payment step would refuse."
        ),
        tags=["Checkout Cart"],
        request=PaymentPatchRequest,
        responses={200: CartV2Response},
    )
    def patch(self, request, cart_id, **kwargs):
        try:
            body = PaymentPatchRequest(**request.data)
        except PydanticValidationError as exc:
            return pydantic_error_response(exc)

        channel = self.get_channel()
        customer = self.get_customer()
        geo_country = request.headers.get("X-Country", None)

        try:
            record, messages = cart_service.patch_payment(
                channel=channel,
                cart_id=cart_id,
                code=body.code,
                bank_id=body.bank_id,
                card=body.card,
                save_card=body.save_card,
                pay_code=body.pay_code,
                continue_url=body.continue_url,
                customer=customer,
                geo_country=geo_country,
            )
        except Cart.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        return Response(build_v2_cart_response(record, messages))


@extend_schema(parameters=[CHANNEL_PARAM, CART_PARAM])
class CartMergeView(CheckoutChannelMixin, APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = [ChannelAPIKeyPermission, IsAuthenticated]

    @extend_schema(
        summary="Merge guest cart",
        description="Merge a guest cart into authenticated customer's cart. Guest cart is deleted.",
        tags=["Checkout Cart"],
        request=CartMergeRequest,
        responses={
            200: CartV2Response,
            409: OpenApiResponse(
                description="`BUNDLE_LINES_CONFLICT`: both carts hold the same bundle with different contents or "
                "options. Nothing is merged and both carts stay as they are."
            ),
        },
    )
    def post(self, request, cart_id, **kwargs):
        try:
            body = CartMergeRequest(**request.data)
        except PydanticValidationError as exc:
            return pydantic_error_response(exc)

        channel = self.get_channel()
        customer = self.get_customer()
        geo_country = request.headers.get("X-Country", None)

        try:
            record, messages = cart_service.merge_carts(
                channel=channel,
                target_cart_id=cart_id,
                guest_cart_id=body.guest_cart_id,
                operation=body.operation,
                customer=customer,
                geo_country=geo_country,
            )
        except Cart.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        except BundleLinesConflict as exc:
            raise CartMergeConflict(f"{exc.message} SKU: {', '.join(exc.data['skus'])}.") from exc
        return Response(build_v2_cart_response(record, messages))


@extend_schema(parameters=[CHANNEL_PARAM, CART_PARAM])
class CartGratisView(CheckoutChannelMixin, APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = GUEST_PERMISSIONS

    @extend_schema(
        summary="List gratis rules",
        description="Returns available free product rules for the cart.",
        tags=["Checkout Cart"],
    )
    def get(self, request, cart_id, **kwargs):
        record = self.get_cart_record(cart_id)
        return Response(_build_gratis_response(record, customer=self.get_customer()))


@extend_schema(parameters=[CHANNEL_PARAM])
class CountriesView(CheckoutChannelMixin, APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = GUEST_PERMISSIONS

    @extend_schema(
        summary="List countries",
        description="Returns available countries for the channel.",
        tags=["Checkout Cart"],
        parameters=[
            OpenApiParameter(
                name="language",
                description="Language ISO2 for country labels",
                examples=[OpenApiExample(name="english", value="en")],
            ),
        ],
    )
    def get(self, request, **kwargs):
        channel = self.get_channel()
        language = request.query_params.get("language")
        return Response(_build_countries_response(channel, language))
