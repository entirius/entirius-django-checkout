# Configuration

## Settings reference

Module settings live in `django_checkout/settings.py`, read via `getattr(settings, ..., default)`.
Fail-fast (raise at import when unset): `PRIVATE_DIR`, `EXPORT_DIR`; `django_checkout.bi` requires
`BI_ENVIRONMENT` and `BI_BUSINESS_UNIT`.

Key toggles (defaults in parentheses): `USE_PRICE_TUNER_IN_CHECKOUT` (False),
`IS_VAT_OSS_TURN_ON` (False), `COUNTRY_CHECKOUT_MECHANISM` (0),
`TURN_ON_VIES_VALIDATION_AND_0_VAT_WHEN_VALID_AND_OUTSIDE_PL` (False),
`USE_VALIDATE_ITEMS_SIGNAL` (True), `USE_VALIDATE_VOUCHERS_SIGNAL` (False — flip to True in
services that install django-checkout-voucher), `CUSTOMS_THRESHOLD_ENABLED` (False),
`USE_CACHED_VIEWS` (False), `ADD_MAX_AVAILABLE_QUANTITY` (True), `GRATIS_MECHANISM` (1),
`AUTOPAY_HASH_KEY` (None; `{channel_idx: hash key}`, an Autopay ITN of a channel without a non-empty key is refused), `GLOBAL_STOCK_RESERVATION_CHANNELS` ([]; a single-element list raises).

`CHECKOUT_PUBLIC_V2_ENABLED` (True): `False` makes every public `checkout/v2/` route answer 404, for a deployment whose
storefront uses v1 only. `checkout/v2/admin/` and v1 stay. Read when the URLs load, so a change needs a restart.

Guessable codes are rate limited per client (the address rules of `utils/api/throttling.py`), counted only on
requests that carry a code, in a fixed window. A discount code counts only when the cart does not hold it from its
last processing (`cart_service.new_discount_codes`; exact match, as the validator matches codes): the codes a
storefront sends back with every cart edit are not counted. The cart keeps only the codes that applied, so a rejected
code counts each time it is sent; a cart creation counts every code it carries. Each kind has a bucket per client and cart and one per client across
carts; over either the request gets 429. Voucher pay codes: v1 `PAY_CODE_RATE_LIMIT` (30) and
`PAY_CODE_ADDRESS_RATE_LIMIT` (120) per `PAY_CODE_RATE_WINDOW_SECONDS` (60); v2 `PATCH carts/{id}/payment/`
`DEFAULT_THROTTLE_RATES["checkout_cart_payment"]` (`30/minute`, every request) and
`["checkout_cart_payment_address"]` (`120/minute`). Discount codes: v1 cart POST/PUT/PATCH
`DISCOUNT_CODE_RATE_LIMIT` (30) and `DISCOUNT_CODE_ADDRESS_RATE_LIMIT` (120) per
`DISCOUNT_CODE_RATE_WINDOW_SECONDS` (60); v2 `PATCH carts/{id}/discounts/` `["checkout_cart_discount"]`
(`30/minute`) and `["checkout_cart_discount_address"]` (`120/minute`). `MAX_DISCOUNT_CODES_PER_REQUEST` (10) caps the
codes one request carries (v1 and v2 answer their validation error, 400).

Order creation is limited per logged-in customer: `CHECKOUT_ORDER_CREATE_CUSTOMER_RATE_LIMIT` (20) attempts per
`CHECKOUT_ORDER_CREATE_CUSTOMER_RATE_WINDOW_SECONDS` (60), v1 and v2 `POST orders/` together, from any address and
cart; over it 429. Guests are not counted, a cache outage lets the order through, and a zero, negative or non-numeric
value falls back to the default.

Order e-mails (extra `email`, [`docs/api/checkout.md`](api/checkout.md#order-e-mails)): `CHECKOUT_ORDER_CONFIRMATION_EMAIL`
(True) and `CHECKOUT_ORDER_CANCELED_EMAIL` (True) switch each kind off. No beat schedule: every send is triggered by
the order's creation or status change and runs in the Celery task `django_checkout.send_order_mail` (default queue
`celery`); a retried send waits in the broker. `DEFAULT_THROTTLE_RATES["checkout_order_mail_resend"]` overrides the
resend throttle (`30/hour`).

Test gateway ([`docs/api/test-gateway.md`](api/test-gateway.md)): `CHECKOUT_TEST_GATEWAY` (False) turns on the
payment provider `test_gateway`, an online gateway that never calls outside, for test stacks. Only `True` turns it on,
and only where `ENVIRONMENT` is `"development"`, `"local"` or `"test"`; a deployment that names its environments
differently cannot use it. On elsewhere, the system check `django_checkout.W003` warns.

## Soft integrations (optional extras)

| Extra | Package | Used for |
|---|---|---|
| `qms` | entirius-django-qms | stock sync command reads QMS warehouse/xray sources |
| `vault` | entirius-django-vault | card-on-file storage for PayU card payments |
| `returns` | entirius-django-returns | returnable-orders lookup in `views/order.py` |
| `email` | entirius-django-email | order confirmation and cancellation e-mails: `OrderMail` log, send task, admin resend |

Own satellite `django-returns` is imported lazily with graceful fallback; it depends on this
package (never the other way round), hence an extra — not a runtime dep.

Further integration points degrade gracefully when the integrating package is absent:
VAT-id validation (`TURN_ON_VIES_VALIDATION_AND_0_VAT_WHEN_VALID_AND_OUTSIDE_PL`), customer-group
pricing (`USE_PRICE_TUNER_IN_CHECKOUT`) and the voucher payment provider + validation signals
(`USE_VALIDATE_VOUCHERS_SIGNAL`, `validate_vouchers_signal`, `compute_cart_voucher_total_signal`)
are lazy imports / signal emissions with no-op fallbacks — the integrating packages ship outside
this repository.

`compute_cart_voucher_total_signal` hands the receiver `cart_id` and `cart_items`, a list of `(sku, amount)`, one per
line. While the cart is edited the amount is the line total; when the order is created it is what the line costs
after its discount (a gift line at its gift price). The voucher module lowers what it will debit to those lines and
keeps the lower figure, so a discount code added and removed during checkout leaves a voucher's cover alone, and the
order debits what the cart takes off. The cart caps each `per_sku` amount to the line it was handed, takes off at
most its own total, and stores that as `voucher_amount_applied`, which the voucher's payment intent and PayPal's
`discount` carry.
