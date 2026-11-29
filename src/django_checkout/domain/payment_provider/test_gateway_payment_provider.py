# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The test gateway: an online gateway for every rule of the module that never calls outside and moves no money.

Placing an order leaves its payment pending; staff confirm or cancel the order as they would any other. Nothing here
marks a payment paid, and the gateway has no notification endpoint. It exists only while ``CHECKOUT_TEST_GATEWAY``
is ``True`` and ``ENVIRONMENT`` names a non-production environment of ``TEST_GATEWAY_ENVIRONMENTS``
(``is_test_gateway_allowed``).
"""

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from django_checkout import settings as checkout_settings
from django_checkout.domain.payment_provider.base_payment_provider import BasePaymentProvider

# Fail closed: any other name, another casing, or no ENVIRONMENT at all keeps the test gateway off.
TEST_GATEWAY_ENVIRONMENTS = frozenset({"development", "local", "test"})


class TestGatewayDisabled(ImproperlyConfigured):
    """A test gateway method was dispatched where the test gateway is not allowed."""


def is_test_gateway_allowed() -> bool:
    """Only an explicit ``True`` turns it on, and only in an environment of ``TEST_GATEWAY_ENVIRONMENTS``."""
    if checkout_settings.CHECKOUT_TEST_GATEWAY is not True:
        return False
    return getattr(settings, "ENVIRONMENT", None) in TEST_GATEWAY_ENVIRONMENTS


class TestGatewayPaymentProvider(BasePaymentProvider):
    """``process_order`` and the payment step of the base provider: no outside call, the payment stays pending."""

    def __init__(self, payment_method) -> None:  # noqa: ANN001 - the PaymentMethod row
        if not is_test_gateway_allowed():
            raise TestGatewayDisabled(
                f"Payment method '{payment_method.code}' is a test gateway; it is not allowed here."
            )
        super().__init__(payment_method)
