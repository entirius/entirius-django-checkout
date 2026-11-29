# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Configuration checks; all but ``django_checkout.W003`` read the database (``manage.py check --database default``).

``checkout.discount_codes``, ``django_checkout.W002`` and ``django_checkout.W004`` carry the ``entirius_config`` tag
and their code instead of ``database``, so django-munin shows them in the CMS; they read the database only when the
run passes one.
"""

from django.conf import settings
from django.core.checks import Tags, register
from django.core.checks import Warning as CheckWarning
from django.db import DatabaseError, connections

from django_checkout import settings as checkout_settings
from django_checkout.domain.payment_provider.paypal_webhook import WEBHOOK_ID_FIELD
from django_checkout.domain.payment_provider.payu_signature import SECOND_KEY_FIELD
from django_checkout.domain.payment_provider.test_gateway_payment_provider import TEST_GATEWAY_ENVIRONMENTS
from django_checkout.enums import PaymentProvider

PAYU_PROVIDERS = (PaymentProvider.PAYU, PaymentProvider.PAYU_CARD, PaymentProvider.PAYU_BLIK)
CODE_CLASHES = "checkout.discount_codes"
PAYPAL_WEBHOOK_ID = "django_checkout.W002"
TEST_GATEWAY_OUTSIDE_TEST_ENVIRONMENTS = "django_checkout.W003"
UNOFFERABLE_GIFT_RULES = "django_checkout.W004"
PAYPAL_FIX_URL = "https://github.com/entirius/entirius-django-checkout/blob/master/docs/api/paypal.md"
CODE_CLASHES_FIX_URL = "https://github.com/entirius/entirius-django-checkout/blob/master/docs/api/discounts.md#one-code-per-channel-and-currency"
GIFT_RULES_FIX_URL = (
    "https://github.com/entirius/entirius-django-checkout/blob/master/docs/api/discounts.md#a-gift-rule-needs-a-code"
)


class _Subject(dict):
    """Row metadata munin reads as a dict; `manage.py check` prints `str(obj)` as the label, so name the subject."""

    def __str__(self) -> str:
        return self.get("scope") or "discount codes"


def _methods_without(database: str, providers: tuple[str, ...], field: str) -> list[str]:
    from django_checkout.models import PaymentMethod

    rows = (
        PaymentMethod.objects.using(database)
        .filter(provider__in=providers)
        .values_list("channel__idx", "code", "additional_data")
    )
    try:
        return [f"[{idx}] {code}" for idx, code, data in rows if not (data or {}).get(field)]
    except DatabaseError:  # `migrate` runs the checks first: the tables may not exist yet
        return []


def _missing(databases, providers: tuple[str, ...], field: str) -> list[str]:
    return sorted({name for database in databases or () for name in _methods_without(database, providers, field)})


@register(Tags.database)
def payu_methods_have_second_key(app_configs, databases=None, **kwargs) -> list[CheckWarning]:
    """PayU notifications are refused (403) for a method without ``second_key``: its payments stay unconfirmed."""
    missing = _missing(databases, PAYU_PROVIDERS, SECOND_KEY_FIELD)
    if not missing:
        return []
    return [
        CheckWarning(
            f"PayU payment methods without '{SECOND_KEY_FIELD}' in additional_data: {', '.join(missing)}. "
            "Their payment notifications are refused, so paid orders are never confirmed.",
            hint=f"Set '{SECOND_KEY_FIELD}' (the second key of the POS in the PayU merchant panel) on each method.",
            id="django_checkout.W001",
        )
    ]


@register("entirius_config", PAYPAL_WEBHOOK_ID)
def paypal_methods_have_webhook_id(app_configs, databases=None, **kwargs) -> list[CheckWarning]:
    """PayPal notifications are refused (403) for a method without ``webhook_id``: only the buyer's return confirms.

    Tagged ``entirius_config`` so django-munin shows it in the CMS; the CMS writes its own title, so the methods are
    named in the hint.
    """
    missing = _missing(databases, (PaymentProvider.PAYPAL,), WEBHOOK_ID_FIELD)
    if not missing:
        return []
    return [
        CheckWarning(
            f"PayPal payment methods without '{WEBHOOK_ID_FIELD}' in additional_data",
            hint=(
                f"{', '.join(missing)}. Their webhook notifications are refused, so an order is confirmed only when "
                f"the buyer returns to the shop. Set '{WEBHOOK_ID_FIELD}' (PayPal developer dashboard: the app's "
                "Webhooks, Webhook ID) on each method."
            ),
            id=PAYPAL_WEBHOOK_ID,
            obj=_Subject(scope="PayPal payment methods", state="unconfigured", severity="high", fix_url=PAYPAL_FIX_URL),
        )
    ]


@register("entirius_config", CODE_CLASHES)
def discount_codes_unique(app_configs, databases=None, **kwargs) -> list[CheckWarning]:
    """A code on two rules that share a channel and a currency: the cart and the usage count may pick different rows."""
    if not _discount_tables_ready(databases):
        return []
    from django_checkout.services.code_clashes import stored_clashes

    return [_clash_warning(channel, pairs) for channel, pairs in sorted(stored_clashes().items())]


def _discount_tables_ready(databases) -> bool:
    from django_checkout.models import DiscountCode

    return (
        "default" in (databases or ())
        and DiscountCode._meta.db_table in connections["default"].introspection.table_names()
    )


def _clash_warning(channel: str, pairs: list[str]) -> CheckWarning:
    return CheckWarning(
        "Discount codes shared by rules of one channel and currency",
        hint=(
            f"{'; '.join(pairs)}. A cart applies one of the rules and an order may count the use on the other, so "
            "usage limits drift. Give each rule its own code, or split the rules' currencies; the admin refuses new "
            "clashes, these were stored before."
        ),
        id=CODE_CLASHES,
        obj=_Subject(scope=channel, state="unconfigured", severity="medium", fix_url=CODE_CLASHES_FIX_URL),
    )


@register("entirius_config", UNOFFERABLE_GIFT_RULES)
def gift_rules_offerable(app_configs, databases=None, **kwargs) -> list[CheckWarning]:
    """An active gift rule that is automatic or has no code is shown as active and never reaches a cart."""
    if not _discount_tables_ready(databases):
        return []
    from django_checkout.services.gift_rules import stored_unofferable_gifts

    by_channel: dict[str, list[str]] = {}
    for rule in stored_unofferable_gifts():
        for channel in sorted(c.idx for c in rule.channels.all()) or ["no channel"]:
            by_channel.setdefault(channel, []).append(_unofferable_gift(rule))
    return [_gift_warning(channel, rules) for channel, rules in sorted(by_channel.items())]


def _unofferable_gift(rule) -> str:
    why = "automatic" if rule.automatic_applications else "no code"
    return f"rule {rule.pk} '{rule.name or ''}' ({why})"


def _gift_warning(channel: str, rules: list[str]) -> CheckWarning:
    return CheckWarning(
        "Active gift rules that are never offered to shoppers",
        hint=(
            f"{'; '.join(rules)}. A gift rule is offered only through its codes and never applies automatically. An "
            "automatic one may have kept other discounts out of carts until now: it took part in priority "
            "arbitration. Switch automatic_applications off and add a code, or deactivate the rule."
        ),
        id=UNOFFERABLE_GIFT_RULES,
        obj=_Subject(scope=channel, state="unconfigured", severity="medium", fix_url=GIFT_RULES_FIX_URL),
    )


@register(Tags.security)
def warn_test_gateway_outside_test_environments(app_configs, **kwargs) -> list[CheckWarning]:
    """``CHECKOUT_TEST_GATEWAY`` on where the environment keeps the test gateway off: a mistake either way. No database."""
    environment = getattr(settings, "ENVIRONMENT", None)
    if checkout_settings.CHECKOUT_TEST_GATEWAY is not True or environment in TEST_GATEWAY_ENVIRONMENTS:
        return []
    return [
        CheckWarning(
            f"CHECKOUT_TEST_GATEWAY is on, but ENVIRONMENT is {environment!r}: the test gateway stays off here.",
            hint=(
                f"The test gateway is for test stacks only ({', '.join(sorted(TEST_GATEWAY_ENVIRONMENTS))}). "
                "Remove the setting from this deployment's settings."
            ),
            id=TEST_GATEWAY_OUTSIDE_TEST_ENVIRONMENTS,
        )
    ]
