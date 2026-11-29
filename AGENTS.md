# AGENTS.md

Checkout engine for Django: carts, orders, payment intents, shipping, discounts and sale offers —
distribution `entirius-django-checkout`, Django app `django_checkout`.

Handles cart lifecycle, order creation, payment provider integration (PayU, PayPal, Autopay,
Przelewy24, Paynow, Stripe), discount codes, shipping/payment method selection, stock reservation
and order splitting.

## Commands

| Command | Meaning |
|---|---|
| `make install` | sync dependencies (uv, incl. extras) |
| `make check` | lint + format-check (ruff) |
| `make fix` | auto-fix lint + format |
| `make test` | test suite (pytest + pytest-django) |
| `make test-legacy` | test suite without django_access (legacy key path) |

Tests need PostgreSQL: set `DATABASE_URL` (see `docs/testing.md`).

## Conventions

- English only: code, docs, commits, branches, PRs.
- MPL-2.0: every non-trivial source file carries the license header (pre-commit inserts it).
- Toolchain: uv + ruff + hatchling + pytest; all config in `pyproject.toml`; `uv.lock` committed.
- Git flow: `master` (production) + `develop` (integration); changes land via PR; semver tag on `master`.
- Never rename the package / Django app_label / DB table prefix `django_checkout` — it is a schema contract.
- Migrations are part of the public contract — never edit an already released migration.
- Access: areas and token scopes live on the AppConfig (`access_areas`, `access_token_scopes`,
  `access_route_rules`), every admin view carries `access_area`; a new admin route without one fails
  `tests/test_access_ownership.py`.
- Default: do not commit — git is the user's call.

### Commit Message Format

**NEVER add `Co-Authored-By: Claude ...` (or any other Claude/Anthropic attribution) to commit messages.**

This overrides the default Claude Code behavior of appending a `Co-Authored-By` trailer. Commit messages MUST contain only the user's authored content — no robot footer, no "Generated with Claude Code" line, no co-author trailer.

Same rule applies to PR descriptions: no `Generated with [Claude Code]` footer.

## Architecture

```
src/django_checkout/
├── models/                  # Django models (ORM layer)
│   ├── cart.py              # Cart with JSONField cart_body
│   ├── order.py             # Order with JSONField order_body
│   ├── channel.py           # Checkout channel config (discount mode, split rules)
│   ├── payment_method.py    # Payment methods per channel
│   ├── shipping_method.py   # Shipping methods per channel
│   ├── shipping_option.py   # Country/currency-specific shipping prices
│   ├── discount_code.py     # Discount codes (usage limits, dates)
│   ├── discount_rule_code.py # Discount rules (modifier types)
│   ├── stock.py             # Stock per product per supplier
│   └── ...
├── domain/                  # Business logic (v1/v2 shared)
│   ├── cart.py              # process_cart() — main processing pipeline
│   ├── dto/                 # Marshmallow dataclass DTOs
│   │   ├── cart.py          # CheckoutData, CartRequest, CartResponse
│   │   ├── item.py          # ItemData, ValidatedItemData (price fields)
│   │   ├── shipping.py      # ShippingData, ValidatedShippingData
│   │   ├── payment.py       # PaymentData, ValidatedPaymentData
│   │   ├── discount.py      # DiscountData, ValidatedDiscountData
│   │   └── address.py       # AddressData (billing/shipping)
│   └── validators/          # Cart, item, shipping, payment, discount validators
├── views/                   # v1 function-based views (stays untouched)
├── api/                     # v2 DRF views (new)
│   └── v2/
│       ├── views/           # DRF APIViews (cart, order, admin)
│       ├── urls.py          # v2 URL patterns
│       ├── permissions.py   # ChannelAPIKey, AdminJWT
│       ├── mixins.py        # CheckoutChannelMixin
│       └── exceptions.py    # v2 error format, domain messages -> v2 `_errors` details
├── schemas/                 # Pydantic models (v2 only)
│   ├── common.py            # MoneyField, TaxRateField
│   ├── requests/            # v2 request schemas
│   └── responses/           # v2 response schemas (price field rename layer)
├── services/                # Service layer
│   ├── cart_service.py      # Cart CRUD + sub-resource patches
│   ├── cart_response_builder.py  # Domain -> v2 response translation
│   ├── order_service.py     # v2 order create/list
│   ├── discount_usage.py    # code usage of an order (v1 + v2): counters, UsedCoupon rows
│   ├── customer.py          # Customer anonymization
│   ├── exceptions.py        # ClientError: refusals whose message is written for the client
│   └── stock_sync_service.py # QMS warehouse sync
├── worker/                  # Discount calculation, order splitting
├── enums/                   # Status enums, payment providers
├── management/commands/     # Import/export commands
├── signals/                 # Order/cart event signals
├── migrations/              # single squashed migration (replaces the historical chain)
└── settings.py              # Module config (URL bases, chunk sizes)
```

Two API generations coexist: v1 (function-based views, marshmallow DTOs) and v2 (DRF APIViews, Pydantic schemas,
sub-resource PATCH pattern).

Soft integrations (optional extras, lazy imports with graceful fallback): `qms` (stock sync command reads QMS
sources), `vault` (card-on-file storage for PayU card payments), `returns` (returnable-orders lookup in
`views/order.py`), `email` (order confirmation and cancellation e-mails: `OrderMail`, `worker/order_mail_tasks.py`).

| Topic | Where |
|---|---|
| Data model | `docs/data-model.md` |
| API surface (v1, v2), cart interfaces | `docs/api/checkout.md` |
| API keys, errors, discounts, gratis | `docs/api/auth.md`, `docs/api/errors.md`, `docs/api/discounts.md`, `docs/api/gratis.md` |
| Payment providers | `docs/api/payu.md`, `docs/api/paypal.md`, `docs/api/przelewy24.md`, `docs/api/test-gateway.md` (offline, test stacks) |
| Settings reference, soft integrations | `docs/configuration.md` |
| Management commands | `docs/commands/README.md` |
| Price fields of the cart | `docs/django_checkout_prices_info.md` |
| Testing | `docs/testing.md` |

## Settings

Fail-fast (raise at import when unset): `PRIVATE_DIR`, `EXPORT_DIR`; `django_checkout.bi` requires
`BI_ENVIRONMENT` and `BI_BUSINESS_UNIT`. Every other setting has a default in `django_checkout/settings.py`;
toggles and defaults: `docs/configuration.md`.

## Gotchas

- `cart_body` JSONField is the shared contract between v1 and v2. Both read/write the same blob.
- A refusal whose text reaches the client is a `ClientError` (`services/exceptions.py`) and the view answers
  `exc.client_message`, never `str(exc)`: any other exception goes to the v2 handler (500 with `debug_id`). Cart
  messages (`process_cart` → `_errors`) reach the client too: no exception text in them, log it instead.
- `process_cart()` in `domain/cart.py` is the main processing pipeline — shared by v1 and v2.
- v1 and v2 URLs coexist. v2 patterns MUST be before v1's `<str:version>` in `urls.py`.
- Payment webhooks stay v1 only (external provider contracts).
- `tax_rate` is integer `23` in v1 domain, decimal string `"0.23"` in v2 response.
- Discount modifier types include stepped, gratis, percentage, fixed.
- Order splitting creates multiple orders from one cart based on feature/attribute rules.
- Keys: `utils/api_keys.py` `key_is_valid` is the one check (v1 decorators, v2 permission). With
  `django_access` installed it calls `verify_api_key` (scopes `checkout.storefront` / `checkout.erase`) and never
  reads `APIKey` / `APIAdminKey`; legacy keys work only as imported tokens. Soft dependency — never in `pyproject.toml`.
  Without `django_access`, legacy keys come only from `generate-api-key` / `generate-api-admin-key` (the admin masks
  keys, so a key added there could not be read back). Erase tokens need `--expires-days` (secret scope).
  A pinned erase token anonymises only its channel's orders and carts (`erase_channel`); an unpinned one every channel.
- Payment throttles (`utils/api/throttling.py`): the ident is DRF's `get_ident` when `NUM_PROXIES` is set, the TCP
  peer otherwise, plus the cart id where the request names one. Behind a proxy `NUM_PROXIES` must be set.
- `payment_method` is a list (`[voucher, gateway]`): a provider reads its own entry (`own_payment_data`), never
  `primary_payment_method`; which method settles the rest and that vouchers are debited first live in
  `domain/payment_selection.py`. The method that settles the rest carries the cart's fee and cash on delivery
  (`process_cart`, `Order.create`) and its PaymentIntent the status the payment bridge reports
  (`settling_payment_intent`; never `payment_items.first()`); the cart status and product limits read every entry. A voucher on a cart that splits is refused (`voucher_not_supported_on_split_order`):
  split parts are created with the gateway alone.
- PayU notifications need `second_key` in the method's `additional_data` (403 without it); `checks.py` reports
  PayU methods that lack it as `django_checkout.W001` (database-tagged: `manage.py check --database default`).
- PayPal notifications need `webhook_id` in the method's `additional_data` and are verified by PayPal's
  verify-webhook-signature postback (403 without the id, on a failed or unreachable check, or for a non-PayPal
  payment); `checks.py` reports PayPal methods that lack it as `django_checkout.W002`.
- `test_gateway` (`domain/payment_provider/test_gateway_payment_provider.py`) is an online gateway that never calls
  outside, for test stacks: on only with `CHECKOUT_TEST_GATEWAY is True` and `ENVIRONMENT` in
  `TEST_GATEWAY_ENVIRONMENTS` (`development`, `local`, `test`; fail closed, `is_test_gateway_allowed`). The gate holds where methods are listed and accepted (`PaymentMethod.objects.usable()`
  in `Cart.available_payment_methods` and `validate_payment_method`) and where the provider is resolved (its
  `__init__` raises `TestGatewayDisabled`); `OrderValidation` refuses an order whose revalidated payment entry is
  invalid (409 / 403 `PAYMENT_OPTION_NOT_SELECTED`), so a cart stored while it was on never reaches the provider.
  `checks.py` W003 warns when the setting is on outside those environments. A new place that offers or accepts a method by query starts from
  `usable()`. It never marks a payment paid and has no notification endpoint: keep it that way.
- Gateway statuses go through `domain/payment_provider/notification_state.py` (`apply_payment_status` under
  `lock_payment_intent`): COMPLETE is final, CANCELLED yields only to COMPLETE, orders are confirmed / cancelled only
  while they await payment. BI finish tags are grouped on in reports: keep their wording (`describe`).
- Erasure (`services/customer.py` → `Order.anonymize` / `Cart.anonymize`, table in `docs/api/checkout.md`) covers
  every personal field checkout stores. A new one goes into the scrub with it: body fields in `utils` (`_PII_FIELDS`,
  `_BODY_PII_FIELDS`), columns and related rows in `Order.anonymize`.
  `CustomerService.anonymize_customer` refuses (`ErasureBlocked`, v1 409 `OPEN_ORDERS`) before writing anything while
  one of the orders is outside `SETTLED_ORDER_STATUSES`: the check lives in the service so every entry point gets it.
  `complete-erasures` calls `anonymize()` itself and is never refused. Integrators erase in checkout before deleting
  the account in `django_accounts`; the other way round orders are found only by the e-mails they hold. The
  customer's rows are found by fixed fields (account, e-mail columns, address e-mails, used codes), never by a body
  search: another customer's row that holds the e-mail elsewhere only gets that e-mail replaced
  (`utils.anonymize_email_in_body`, on a locked fresh row), and it never refuses the erasure.
- Gateway payloads (`PaymentIntent.provider_request` / `provider_notify`) are stored through the allowlist in
  `utils/gateway_payload.py` on every `save()`; erasure scrubs rows stored before. A key a reader needs goes into
  `_KEPT_KEYS` with its reason and a test; anything else is dropped. Verify a signature on the raw request, never on
  the stored copy, and log a payload that can hold the buyer only through `scrub_gateway_payload`. A queryset
  `.update()`, `bulk_create` or `loaddata` of these fields bypasses the scrub: do not write them that way.
- A discount code is unique per (channel, currency), a rule without currencies covering every currency
  (`services/code_clashes.py`, `docs/api/discounts.md`). Every write path (v2 admin service, Django admin forms,
  `import-discount-rules`) calls `refuse_clash` / `refuse_scope_change`; a new one must too. No DB constraint
  (channels and currencies are M2M): stored clashes keep working and the `checkout.discount_codes` check
  (`entirius_config`, shown by munin) lists them.
- A gift rule (`gratis_stepped`, `gratis_by_sku_in_cart`) is offered only through its codes and never automatically
  (`services/gift_rules.py`): every write path (v2 admin service, Django admin rule form, `import-discount-rules`)
  calls `refuse_automatic_gift`; a new one must too. A gift rule without a code is allowed (codes come after the rule)
  and reported: `not_offerable_reason` in the admin API, check `django_checkout.W004`. The cart never offers an
  automatic gift rule and leaves it out of priority arbitration (`domain/validators/discounts.py`, `automatic_arbiters`),
  so a stored one blocks no other rule; coded gift rules arbitrate as any coded rule.
- Order e-mails have exactly four hooks: `Order.create` (skipped for a part of a split purchase),
  `split_orders_by_attribute` (once, after every part exists) and the `confirmed` / `canceled` transitions in
  `Order.save`. Each only registers an after-commit callback (`services/order_mail.py`) that reloads the order and
  never raises into the order flow; the unique (order, kind) row of `OrderMail` is the only guard against a second
  e-mail — do not add another. `order_created_signal` is not used: a falsy receiver aborts `Order.create`. Tests run
  the callbacks with `django_capture_on_commit_callbacks(execute=True)`.
