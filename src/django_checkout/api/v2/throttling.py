# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Throttles of v2 endpoints: per user for admin endpoints that send mail, per client for guessable codes.

``DEFAULT_THROTTLE_RATES[<scope>]`` overrides a rate; the class ``fallback_rate`` is the safety net when the scope
is unset or malformed. The fallback must not live in a class ``rate``: DRF's ``SimpleRateThrottle.__init__`` calls
``get_rate()`` only when ``rate`` is unset, so a class ``rate`` would silently disable the settings override.
"""

from django.core.exceptions import ImproperlyConfigured
from django.http import Http404
from rest_framework.throttling import SimpleRateThrottle, UserRateThrottle

from django_checkout.services import cart_service
from django_checkout.utils.api.throttling import throttle_ident


class _FallbackRateMixin:
    fallback_rate: str

    def get_rate(self) -> str:
        """Never None or a malformed rate: in DRF None means no throttling, a malformed one a 500."""
        try:
            rate = super().get_rate()
            self.parse_rate(rate)
        except (ImproperlyConfigured, ValueError, KeyError, TypeError):  # unset or malformed
            return self.fallback_rate
        return rate if rate else self.fallback_rate


class OrderMailResendThrottle(_FallbackRateMixin, UserRateThrottle):
    scope = "checkout_order_mail_resend"
    fallback_rate = "30/hour"


class _CodeThrottle(_FallbackRateMixin, SimpleRateThrottle):
    """Counts only requests that carry a code, per client and cart (``per_cart``) or per client across carts.

    Whether the caller is anonymous or JWT-authenticated does not matter: both reach the same codes.
    """

    per_cart = True

    def counts(self, data: dict, view) -> bool:  # noqa: ANN001
        raise NotImplementedError

    def allow_request(self, request, view) -> bool:  # noqa: ANN001
        data = request.data if isinstance(request.data, dict) else {}
        return not self.counts(data, view) or super().allow_request(request, view)

    def get_cache_key(self, request, view) -> str:  # noqa: ANN001
        ident = throttle_ident(request, view.kwargs.get("cart_id") if self.per_cart else None)
        return self.cache_format % {"scope": self.scope, "ident": ident}


class CartDiscountThrottle(_CodeThrottle):
    scope = "checkout_cart_discount"
    fallback_rate = "30/minute"

    def counts(self, data: dict, view) -> bool:  # noqa: ANN001
        """Only codes the caller's cart does not hold yet: the codes it re-sends with every change are not counted."""
        codes = [entry.get("code") for entry in data.get("codes") or [] if isinstance(entry, dict)]
        if not codes:
            return False
        try:
            cart = view.get_cart_record(view.kwargs.get("cart_id"))
        except Http404:
            cart = None
        return bool(cart_service.new_discount_codes(codes, cart))


class CartDiscountAddressThrottle(CartDiscountThrottle):
    scope = "checkout_cart_discount_address"
    fallback_rate = "120/minute"
    per_cart = False


class CartPaymentAddressThrottle(_CodeThrottle):
    """Next to the per-cart payment throttle: the pay codes of one client across carts."""

    scope = "checkout_cart_payment_address"
    fallback_rate = "120/minute"
    per_cart = False

    def counts(self, data: dict, view) -> bool:  # noqa: ANN001
        return bool(data.get("pay_code"))
