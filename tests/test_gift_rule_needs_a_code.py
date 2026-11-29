# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""A gift rule is offered only through its codes and never applies automatically.

The cart offers ``gratis_stepped`` and ``gratis_by_sku_in_cart`` rules by their codes and leaves them out of the
automatic path (``test_gratis_stock.TestAGiftIsOfferedOnlyThroughItsCode``). Every write path refuses an automatic gift
rule; a gift rule without a code is reported (``not_offerable_reason``, check ``django_checkout.W004``).
"""

import pytest
from django.contrib import admin
from django.core.checks import Tags, run_checks
from django.db import connections
from rest_framework.test import APIRequestFactory, force_authenticate

from django_checkout.api.v2.views.admin.discount_views import (
    AdminDiscountCodeDetailView,
    AdminDiscountCodeListView,
    AdminDiscountRuleDetailView,
    AdminDiscountRuleListView,
)
from django_checkout.models import DiscountCode, DiscountRuleCode
from django_checkout.worker.import_discount_rules import creating_in_db_for_each_line

factory = APIRequestFactory()
CHECK_ID = "django_checkout.W004"
GIFTS = {
    "gratis_stepped": {"100": 1, "700": 2},
    "gratis_by_sku_in_cart": {"sku": ["MUG"], "quantity": 1},
}


@pytest.fixture(autouse=True)
def v2_errors(settings):
    """The v2 error envelope, as the service wires it (the module's test settings keep DRF's default handler)."""
    settings.REST_FRAMEWORK = {
        **settings.REST_FRAMEWORK,
        "EXCEPTION_HANDLER": "django_utils.api.v2_errors.v2_exception_handler",
    }


def _call(view, method, user, data=None, **kwargs):
    request = getattr(factory, method)("/", data, format="json")
    force_authenticate(request, user=user)
    return view.as_view()(request, **kwargs)


def _create(channel, user, **body):
    return _call(AdminDiscountRuleListView, "post", user, {"name": "Gift", **body}, channel_idx=channel.idx)


def _patch(channel, user, rule, **body):
    return _call(AdminDiscountRuleDetailView, "patch", user, body, channel_idx=channel.idx, rule_id=rule.pk)


def _get(channel, user, rule):
    return _call(AdminDiscountRuleDetailView, "get", user, channel_idx=channel.idx, rule_id=rule.pk)


def _rule(channel, modifier="gratis_stepped", *, automatic=False, codes=(), is_active=True, name="Gift"):
    rule = DiscountRuleCode.objects.create(
        name=name,
        modifier=modifier,
        extra_value=GIFTS.get(modifier, 10),
        automatic_applications=automatic,
        is_active=is_active,
    )
    rule.channels.add(channel)
    for code in codes:
        DiscountCode.objects.create(rule=rule, code=code)
    return rule


def _refused_on(response, field: str) -> str:
    assert response.status_code == 400, response.data
    assert response.data["error"] == "VALIDATION_ERROR"
    (detail,) = response.data["details"]
    assert detail["field"] == field
    assert detail["issue"] == "INVALID"
    return detail["description"]


# --- refused: create ---


@pytest.mark.django_db
@pytest.mark.parametrize("modifier", GIFTS)
def test_an_automatic_gift_rule_is_refused_on_create(channel, admin_user, modifier):
    response = _create(
        channel,
        admin_user,
        modifier=modifier,
        extra_value=GIFTS[modifier],
        automatic_applications=True,
        codes=[{"code": "GIFT"}],
    )

    description = _refused_on(response, "automatic_applications")
    assert modifier in description
    assert "only through its codes" in description
    assert not DiscountRuleCode.objects.exists()
    assert not DiscountCode.objects.exists()


# --- refused: update ---


@pytest.mark.django_db
@pytest.mark.parametrize("modifier", GIFTS)
def test_switching_automatic_on_for_a_gift_rule_is_refused(channel, admin_user, modifier):
    rule = _rule(channel, modifier, codes=["GIFT"])

    response = _patch(channel, admin_user, rule, automatic_applications=True)

    _refused_on(response, "automatic_applications")
    rule.refresh_from_db()
    assert rule.automatic_applications is False


@pytest.mark.django_db
@pytest.mark.parametrize("modifier", GIFTS)
def test_switching_an_automatic_rule_to_a_gift_modifier_is_refused(channel, admin_user, modifier):
    rule = _rule(channel, "percent_discount", automatic=True)

    response = _patch(channel, admin_user, rule, modifier=modifier, extra_value=GIFTS[modifier])

    _refused_on(response, "modifier")
    rule.refresh_from_db()
    assert rule.modifier == "percent_discount"


@pytest.mark.django_db
def test_the_whole_rule_the_cms_sends_is_refused_on_automatic_applications(channel, admin_user):
    rule = _rule(channel, "percent_discount")

    response = _patch(
        channel,
        admin_user,
        rule,
        name="Gift",
        modifier="gratis_stepped",
        extra_value={"100": 1},
        automatic_applications=True,
    )

    _refused_on(response, "automatic_applications")


@pytest.mark.django_db
def test_a_stored_automatic_gift_rule_keeps_other_edits_and_is_reported(channel, admin_user):
    """Stored before the refusal: an edit of another field goes through, the response names the state."""
    rule = _rule(channel, automatic=True, codes=["GIFT"])

    response = _patch(channel, admin_user, rule, name="Renamed")

    assert response.status_code == 200, response.data
    assert response.data["not_offerable_reason"] == "automatic_gift"


@pytest.mark.django_db
def test_switching_automatic_off_fixes_a_stored_automatic_gift_rule(channel, admin_user):
    rule = _rule(channel, automatic=True, codes=["GIFT"])

    response = _patch(channel, admin_user, rule, modifier="gratis_stepped", automatic_applications=False)

    assert response.status_code == 200, response.data
    assert response.data["not_offerable_reason"] is None


def _cms_body(channel, rule, **changes) -> dict:
    """The whole rule, as the admin CMS sends it on every save (``PromoEdit.vue`` ``buildPayload``)."""
    return {
        "name": rule.name,
        "modifier": rule.modifier,
        "target": "all",
        "min_order_amount": "0.00",
        "free_shipping": False,
        "free_order": False,
        "is_omnibus": False,
        "is_active": rule.is_active,
        "show_when_invalid": True,
        "combine_with_other_rules": False,
        "automatic_applications": rule.automatic_applications,
        "priority": 0,
        "currencies": [],
        "free_shipping_methods": [],
        "channels": [channel.idx],
        "extra_value": rule.extra_value,
        **changes,
    }


@pytest.mark.django_db
@pytest.mark.parametrize("change", [{"name": "Renamed"}, {"is_active": False}], ids=["rename", "switch-off"])
def test_the_cms_saves_a_stored_automatic_gift_rule_sent_back_unchanged(channel, admin_user, change):
    """The stored pair (modifier, automatic_applications) comes back as it is: only the other edit is made."""
    rule = _rule(channel, automatic=True, codes=["GIFT"])

    response = _patch(channel, admin_user, rule, **_cms_body(channel, rule, **change))

    assert response.status_code == 200, response.data
    assert response.data["not_offerable_reason"] == "automatic_gift"
    rule.refresh_from_db()
    assert (rule.name, rule.is_active) == (change.get("name", "Gift"), change.get("is_active", True))


@pytest.mark.django_db
def test_changing_the_gift_type_of_a_stored_automatic_gift_rule_is_refused(channel, admin_user):
    rule = _rule(channel, "gratis_stepped", automatic=True, codes=["GIFT"])
    body = _cms_body(channel, rule, modifier="gratis_by_sku_in_cart", extra_value=GIFTS["gratis_by_sku_in_cart"])

    _refused_on(_patch(channel, admin_user, rule, **body), "modifier")
    rule.refresh_from_db()
    assert rule.modifier == "gratis_stepped"

    fixed = _patch(channel, admin_user, rule, **{**body, "automatic_applications": False})
    assert fixed.status_code == 200, fixed.data
    assert fixed.data["modifier"] == "gratis_by_sku_in_cart"
    assert fixed.data["not_offerable_reason"] is None


# --- accepted as before ---


@pytest.mark.django_db
def test_an_automatic_rule_that_is_no_gift_still_works(channel, admin_user):
    response = _create(channel, admin_user, modifier="percent_discount", extra_value=10, automatic_applications=True)

    assert response.status_code == 201, response.data
    assert response.data["automatic_applications"] is True
    assert response.data["not_offerable_reason"] is None
    rule = DiscountRuleCode.objects.get()
    assert _patch(channel, admin_user, rule, automatic_applications=True, name="Kaskada").status_code == 200


@pytest.mark.django_db
@pytest.mark.parametrize("modifier", GIFTS)
def test_a_gift_rule_with_a_code_works_as_before(channel, admin_user, modifier):
    response = _create(channel, admin_user, modifier=modifier, extra_value=GIFTS[modifier], codes=[{"code": "GIFT"}])

    assert response.status_code == 201, response.data
    assert response.data["code_count"] == 1
    assert response.data["not_offerable_reason"] is None


@pytest.mark.django_db
@pytest.mark.parametrize("modifier", ["cheapest_gratis", "most_expensive_gratis"])
def test_the_cheapest_and_most_expensive_free_rules_may_stay_automatic(channel, admin_user, modifier):
    """They discount a line of the cart; nobody picks a gift, so the automatic path applies them."""
    response = _create(channel, admin_user, modifier=modifier, extra_value=1, automatic_applications=True)

    assert response.status_code == 201, response.data
    assert response.data["not_offerable_reason"] is None


# --- a gift rule without a code is reported ---


@pytest.mark.django_db
def test_a_gift_rule_without_a_code_is_reported_until_it_gets_one(channel, admin_user):
    """The CMS creates the rule first and adds its codes after, so creation cannot refuse it."""
    created = _create(channel, admin_user, modifier="gratis_stepped", extra_value={"100": 1})
    assert created.status_code == 201, created.data
    assert created.data["not_offerable_reason"] == "gift_without_code"
    rule = DiscountRuleCode.objects.get()

    listed = _call(AdminDiscountRuleListView, "get", admin_user, channel_idx=channel.idx)
    assert listed.data["results"][0]["not_offerable_reason"] == "gift_without_code"

    added = _call(
        AdminDiscountCodeListView, "post", admin_user, {"code": "GIFT"}, channel_idx=channel.idx, rule_id=rule.pk
    )
    assert added.status_code == 201, added.data
    assert _get(channel, admin_user, rule).data["not_offerable_reason"] is None


@pytest.mark.django_db
def test_deleting_the_last_code_leaves_the_gift_rule_visibly_not_offerable(channel, admin_user):
    rule = _rule(channel, codes=["GIFT"])
    code = rule.codes.get()

    deleted = _call(
        AdminDiscountCodeDetailView, "delete", admin_user, channel_idx=channel.idx, rule_id=rule.pk, code_id=code.pk
    )

    assert deleted.status_code == 204
    assert _get(channel, admin_user, rule).data["not_offerable_reason"] == "gift_without_code"


@pytest.mark.django_db
def test_a_rule_that_is_no_gift_reports_nothing_without_a_code(channel, admin_user):
    rule = _rule(channel, "percent_discount")

    assert _get(channel, admin_user, rule).data["not_offerable_reason"] is None


# --- Django admin and import ---


@pytest.fixture
def admin_request(rf, admin_user):
    request = rf.get("/")
    request.user = admin_user
    return request


def _rule_form(request, channel, *, modifier, automatic, instance=None):
    import django_checkout.admin  # noqa: F401 — registers the admins (no autodiscover in the test settings)

    data = {
        "channels": [channel.pk],
        "name": "Gift",
        "is_active": "on",
        "target": "all",
        "extra_value": '{"100": 1}',
        "extension": "{}",
        "modifier": modifier,
        "min_order_amount": "0",
        "show_when_invalid": "on",
        "created_at_0": "2026-01-01",
        "created_at_1": "00:00:00",
    }
    if automatic:
        data["automatic_applications"] = "on"
    form_class = admin.site.get_model_admin(DiscountRuleCode).get_form(request, instance)
    return form_class(data=data, instance=instance)


@pytest.mark.django_db
def test_the_rule_admin_refuses_an_automatic_gift_rule(channel, admin_request):
    form = _rule_form(admin_request, channel, modifier="gratis_stepped", automatic=True)

    assert not form.is_valid()
    assert "only through its codes" in form.errors["automatic_applications"][0]


@pytest.mark.django_db
def test_the_rule_admin_saves_a_gift_rule_that_is_not_automatic(channel, admin_request):
    assert _rule_form(admin_request, channel, modifier="gratis_stepped", automatic=False).is_valid()


@pytest.mark.django_db
def test_the_rule_admin_keeps_a_stored_automatic_gift_rule_editable(channel, admin_request):
    rule = _rule(channel, automatic=True)
    rule.created_at = rule.created_at.replace(year=2026, month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    rule.save()

    form = _rule_form(admin_request, channel, modifier="gratis_stepped", automatic=True, instance=rule)

    assert form.is_valid(), form.errors


@pytest.mark.django_db
def test_the_import_skips_an_automatic_gift_rule_row(channel):
    row = {
        "name": "Imported gift",
        "free_shipping": "False",
        "min_order_amount": "0",
        "free_order": "False",
        "is_omnibus": "False",
        "target": "all",
        "modifier": "gratis_stepped",
        "priority": 1,
        "combine_with_other_rules": "False",
        "automatic_applications": "True",
        "created_at": "2026-01-01T00:00:00Z",
        "extra_value": "{'100': 1}",
        "channels": channel.idx,
        "free_shipping_methods": None,
    }

    errors, total = creating_in_db_for_each_line([row])

    assert (errors, total) == (1, 1)
    assert not DiscountRuleCode.objects.exists()


def _gift_csv_row(channel, automatic, name="Imported gift") -> dict:
    """A row as ``better_read_from_csv`` hands it over: strings, an empty cell is None."""
    return {
        "name": name,
        "free_shipping": "False",
        "min_order_amount": "0",
        "free_order": "False",
        "is_omnibus": "False",
        "target": "all",
        "modifier": "gratis_stepped",
        "priority": "1",
        "combine_with_other_rules": "False",
        "automatic_applications": automatic,
        "created_at": "2026-01-01T00:00:00Z",
        "extra_value": "{'100': 1}",
        "channels": channel.idx,
        "free_shipping_methods": None,
    }


@pytest.mark.django_db
@pytest.mark.parametrize("automatic", ["true", None], ids=["lowercase-true", "empty-cell"])
def test_the_import_counts_a_gift_row_whose_flag_is_no_boolean(channel, automatic):
    errors, total = creating_in_db_for_each_line([_gift_csv_row(channel, automatic)])

    assert (errors, total) == (1, 1)
    assert not DiscountRuleCode.objects.exists()


@pytest.mark.django_db
def test_the_import_still_updates_an_existing_rule_from_a_row_that_is_no_gift(channel, other_channel):
    """The flag of a row that matches an existing rule by name is never read: its channels and codes still land."""
    rule = _rule(channel, "percent_discount", name="Existing")
    row = _gift_csv_row(other_channel, None, name="Existing") | {
        "modifier": "percent_discount",
        "extra_value": "10",
        "code_1": "NEWCODE",
        "max_used_1": "1",
        "max_uses_per_user_1": None,
        "current_used_1": "0",
        "active_from_1": None,
        "active_to_1": None,
        "max_products_qty_1": None,
    }

    errors, _ = creating_in_db_for_each_line([row])

    assert errors == 0
    assert list(rule.channels.values_list("idx", flat=True)) == [other_channel.idx]
    assert list(rule.codes.values_list("code", flat=True)) == ["NEWCODE"]


# --- system check ---


def _gift_warnings(databases=("default",)) -> list:
    return [m for m in run_checks(tags=[CHECK_ID], databases=databases) if m.id == CHECK_ID]


@pytest.mark.django_db
def test_the_check_lists_active_gift_rules_that_are_automatic_or_have_no_code(channel, other_channel):
    automatic = _rule(channel, automatic=True, codes=["GIFT"], name="Automatic")
    codeless = _rule(channel, "gratis_by_sku_in_cart", name="Codeless")
    codeless.channels.add(other_channel)
    _rule(channel, codes=["FINE"], name="Fine")
    _rule(channel, is_active=False, name="Inactive")
    _rule(channel, "percent_discount", automatic=True, name="Automatic percent")

    warnings = _gift_warnings()

    by_channel = {w.obj["scope"]: w for w in warnings}
    assert sorted(by_channel) == sorted([channel.idx, other_channel.idx])
    assert by_channel[channel.idx].hint.startswith(
        f"rule {automatic.pk} 'Automatic' (automatic); rule {codeless.pk} 'Codeless' (no code). "
    )
    assert by_channel[other_channel.idx].hint.startswith(f"rule {codeless.pk} 'Codeless' (no code). ")
    assert by_channel[channel.idx].obj["fix_url"].endswith("#a-gift-rule-needs-a-code")


@pytest.mark.django_db
def test_the_check_is_quiet_for_gift_rules_with_codes(channel):
    _rule(channel, codes=["GIFT"])

    assert _gift_warnings() == []


@pytest.mark.django_db
def test_the_check_is_a_configuration_health_check(channel):
    """Tag ``entirius_config`` (munin) plus its id; it reads the database only when the run passes one."""
    _rule(channel)

    config = run_checks(tags=["entirius_config"], databases=["default"])
    database = run_checks(tags=[Tags.database], databases=["default"])

    assert any(m.id == CHECK_ID for m in config)
    assert not any(m.id == CHECK_ID for m in database)
    assert _gift_warnings(databases=None) == []


@pytest.mark.django_db
def test_the_check_reports_nothing_before_migrate(channel, monkeypatch):
    _rule(channel)
    monkeypatch.setattr(connections["default"].introspection, "table_names", lambda *args, **kwargs: [])

    assert _gift_warnings() == []
