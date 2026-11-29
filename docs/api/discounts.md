# DISCOUNT
Aby role koszykowe działały poprawnie należy dobrze ustawić pola w DiscountRule:
![Discount](./discount_rule.png)

Aby dodać disocunt do koszyka należy dodać go za pomocą PATCH/POST
Przykład PATCH:

```json
{
    "cart": {
        "items": [
            {"sku": "MAX-36-Czarny", "quantity": 6},
            {"sku": "MAX-38-Czarny", "quantity": 6}
        ],
        "discounts": [
            {"code": "test"}
        ]
    }
}
```

Aby dodać gratis do koszyka należy dodać go za pomocą PATCH/POST. Więcej o gratisach w [gratis.md](gratis.md).
Przykład PATCH:

```json
{
    "cart": {
        "items": [
            {"sku": "MAX-36-Czarny", "quantity": 6},
            {"sku": "MAX-38-Czarny", "quantity": 6}
        ],
        "discounts": [
            {
              "code": "test_step",
              "sku": "demo-120150-403",
              "quantity": 1
            }
        ]
    }
}
```

## One code per channel and currency

A code (`DiscountCode.code`, matched exactly, case included) is unique per channel and currency. Two rules clash on
a code when both hold it, share a channel and share a currency; a rule without currencies holds every currency.
Every rule counts, active or not, typed or automatic, so switching a rule on never makes a clash. The same code
on rules of other channels, or of currencies that do not overlap, is fine: `GRATIS_STEP` on an EUR rule and on a
PLN rule of one channel is the pattern for a code per currency.

| Rule A | Rule B, same channel | Same code allowed |
|---|---|---|
| EUR | PLN | yes |
| EUR | EUR, PLN | no (EUR) |
| EUR | no currencies | no (EUR) |
| no currencies | no currencies | no (every currency) |
| EUR, channel `a` | EUR, channel `b` | yes |

Why: the cart applies a code from one rule and the v1 order counts its use on one code row; with two rows in
the same channel and currency they can pick different rows, so `max_used` and `max_uses_per_user` drift.

Every write path refuses a new clash; a clash stored before keeps working, and an edit that does not touch it
(the CMS sends the whole rule and the whole code on every save) goes through:

| Path | Refused when | Answer |
|---|---|---|
| v2 admin `POST discount-rules/{id}/codes/`, `PATCH .../codes/{code_id}/` | the new or renamed code clashes, another row of the same rule included | 400 `VALIDATION_ERROR`, `details[0]`: `field` `code`, `issue` `UNIQUE` |
| v2 admin `POST discount-rules/` with `codes` | one of them clashes, or one code comes twice | 400 on `codes.<i>.code`; nothing is created |
| v2 admin `PATCH discount-rules/{id}/` | new `channels` or `currencies` make a code of the rule clash with a row it did not clash with before | 400 on `currencies` (or `channels` when only they changed); nothing changes |
| Django admin, code page and the rule's codes inline | the same, checked against the channels and currencies the rule form is about to save | form error |
| `import-discount-rules` (and the CSV import in the Django admin) | a code clashes: the code is skipped with a warning in the log; new channels clash: the row is skipped | |

The `description` names the code, the other rule, the channel and the shared currencies:
`Code 'SUMMER' is already used by discount rule 140 in channel default-europe for EUR; a code is unique per
channel and currency.` Fixtures (`loaddata`) and direct ORM writes bypass the check.

List the clashes stored before (read-only); the CMS shows the same rows through django-munin:

```bash
python manage.py check --database default --tag checkout.discount_codes
```

One warning per channel, e.g. `CHEAPEST_FREE: rules 102, 130 (EUR); TWICE: rule 7 twice (every currency)`. Clean
up by giving each rule its own code or by narrowing a rule's currencies; the database has no constraint for it
(channels and currencies are many-to-many), so the check is the only report.

## A gift rule needs a code

A gift rule (`gratis_stepped`, `gratis_by_sku_in_cart`) reaches a shopper only through one of its codes: the cart
lists the gifts of a rule by trying each of its codes (`available_gratis_rules`, `GET .../gratis-rules/`), and the
shopper claims one by sending that code with the picked SKU ([gratis.md](gratis.md)). The automatic path leaves gift
rules out, and a typed code of an automatic rule is not accepted. So a gift rule is never automatic, and without a
code it is stored, listed as active and never offered. `cheapest_gratis` and `most_expensive_gratis` are not gift
rules in this sense: nobody picks a product, and they may be automatic.

| Path | Refused when | Answer |
|---|---|---|
| v2 admin `POST discount-rules/` | a gift modifier with `automatic_applications: true` | 400 `VALIDATION_ERROR`, `details[0]`: `field` `automatic_applications`, `issue` `INVALID`; nothing is created |
| v2 admin `PATCH discount-rules/{id}/` | the pair (`modifier`, `automatic_applications`) changes from its stored values into a gift modifier with `automatic_applications: true` | 400 on `automatic_applications` when the request switches the flag on, else on `modifier`; nothing changes |
| Django admin, rule form | the same: the form changes either field and ends with that pair | form error on `automatic_applications` |
| `import-discount-rules` (and the CSV import in the Django admin) | the row is a gift rule with `automatic_applications`, or a gift row whose `automatic_applications` is no boolean (`True`/`False`, `1`/`0`, `t`/`f`) | the row is skipped and counted with a warning in the log; other rows are read as before |

The `description`: `A gift rule (gratis_stepped) is offered to shoppers only through its codes and never applies
automatically; set automatic_applications to false and give the rule a code.` A rule stored that way before keeps
its other edits: the CMS sends the whole rule on every save, and a body that carries the stored pair unchanged
(renaming the rule, `is_active: false`) passes. A request that turns `automatic_applications` off passes and fixes
the rule in place; one that changes either field and still ends automatic with a gift modifier (say from
`gratis_stepped` to `gratis_by_sku_in_cart`, flag left on) is refused.

An automatic gift rule takes no part in the priority arbitration of automatic rules, as it is left out of the
automatic rules the cart applies. Before, a stored one with the lowest priority and not combinable won the
arbitration (a gift rule matches every product of the channel) and kept every other rule out: automatic rules
vanished and typed codes came back `blocked_by_exclusive_rule`. A coded gift rule arbitrates as any coded rule.

A gift rule without a code is not refused: the CMS creates the rule first and adds its codes after, and deleting
the last code stays allowed, so a code can be replaced. The rule says so instead: `not_offerable_reason` in the rule
list and the rule detail of the admin API (read-only) is `gift_without_code` for a gift rule without a code,
`automatic_gift` for an automatic gift rule stored before the refusal, and `null` when the rule's setup does not rule
it out (expired or used-up codes and an inactive rule are not covered). Adding a code clears `gift_without_code`.

List the active gift rules stored that way (read-only); the CMS shows the same rows through django-munin:

```bash
python manage.py check --database default --tag django_checkout.W004
```

One warning per channel, e.g. `rule 12 'Mug with coffee' (no code); rule 15 'Free sample' (automatic)`. Fixtures
(`loaddata`) and direct ORM writes bypass the refusal; the check reports what they stored.
