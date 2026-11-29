# Test gateway (test stacks only)

The payment provider `test_gateway` is an online gateway for every rule of the module that never calls outside and
moves no money. It exists so a test stack without network can run the flows of an online payment: the order e-mails
(no confirmation while the order is unpaid, one when it is confirmed, none when it is canceled unpaid) and the order
status flow. A real gateway (`payu`, `stripe`, ...) calls its provider when an order is placed; this one does not.

## What it does

- It counts as online (`ONLINE_GATEWAY_PROVIDERS`), like PayU or Stripe: the confirmation e-mail waits for the first
  `confirmed` transition.
- Placing an order leaves the order `unpaid` and its payment intent `pending`. The answer of `POST orders/` carries
  no `redirect_url`.
- It never marks anything paid and has no notification endpoint. Staff move the order on, as with any other order:
  `PATCH /api/checkout/v2/admin/{channel}/orders/{uid}/status/` with `{"status": "confirmed"}`, or
  `POST /api/checkout/v2/admin/{channel}/orders/{uid}/cancel/`. The payment intent stays `pending` either way.

## Turning it on

Off by default. It is on only when both hold:

- `CHECKOUT_TEST_GATEWAY = True` in the service settings (exactly `True`: `"1"` or `"true"` keep it off);
- `ENVIRONMENT` is exactly `"development"`, `"local"` or `"test"` (`TEST_GATEWAY_ENVIRONMENTS`). Any other name, another
  casing (`"Test"`), `"prod"`, `"staging"`, or no `ENVIRONMENT` at all keeps it off; there is no setting to widen the
  list. A deployment that names its test environments differently cannot use the test gateway.

While it is off a method with the provider `test_gateway` is not listed for a cart (v1 and v2
`carts/{id}/payment-methods/`) and a cart that names it is invalid ("Payment method with this code does not exists.").
Placing an order from such a cart, also one stored while the gateway was on, is refused as a cart without a usable
payment method: v2 `POST orders/` answers 409 `PAYMENT_OPTION_NOT_SELECTED`, v1 403 with the same status, and nothing
is created. Resolving its provider raises `TestGatewayDisabled`. A setting changed at runtime needs the service and
the workers restarted.

The system check `django_checkout.W003` (a warning, no database) reports the setting on in an environment outside the
list.

Downgrading: delete every `test_gateway` payment-method row before going back to a module version without the gate.
An older version treats such a row as an ordinary offline method (no gate, the confirmation at placement).

## Setting up a test stack

1. In the settings of the stack: `CHECKOUT_TEST_GATEWAY = True` and `ENVIRONMENT` one of `"development"`, `"local"`,
   `"test"`.
2. A payment method of the channel with that provider, any code. Name it so the storefront says it is a test, e.g.
   as a fixture:

```yaml
- model: django_checkout.paymentmethod
  fields:
    channel: <channel pk>
    provider: test_gateway
    code: test_gateway
    name_t9n: {en: "TEST payment (no money moves)", pl: "Płatność TESTOWA (bez pieniędzy)"}
    countries: [<country pk>, ...]
    currencies: [<currency pk>, ...]
```

The method is configured like any other (countries, currencies, fee, customer group, product limits); no
`additional_data`.

## The three online-payment flows over the HTTP API

Storefront calls carry `X-API-KEY`; admin calls a staff JWT. `{channel}` is the channel idx.

1. Placed and unpaid: `POST /api/checkout/v2/{channel}/carts/` (`items`, `currency_code`), `PATCH carts/{id}/addresses/`
   (`billing_address`, `shipping_address`), `PATCH carts/{id}/shipping/` (`code`), `PATCH carts/{id}/payment/`
   (`{"code": "test_gateway"}`), `POST orders/` (`{"cart_id": ...}`). Answer 201, `order_status` `unpaid`, no
   `redirect_url`; no order e-mail.
2. Confirmed: flow 1, then `PATCH /api/checkout/v2/admin/{channel}/orders/{order_pretty_id}/status/`
   `{"status": "confirmed"}`. One confirmation e-mail goes out (`mails` of the admin order detail).
3. Canceled unpaid: flow 1, then `POST /api/checkout/v2/admin/{channel}/orders/{order_pretty_id}/cancel/`. No e-mail.

The module's own tests run these flows with every Python-level network connection refused
(`tests/test_offline_test_gateway.py`).
