"""Time-relative validation rules that would reject the data.

HubSpot's API can re-create such rules but never remove them, so the load asks the
operator to remove them in the sandbox UI, verifies, writes, and re-creates them —
also when a write fails, and (via a pending file) on the next run after a hard kill.
When nobody removes them, only the violating values are dropped.
"""

from __future__ import annotations

import json
from datetime import date

import pytest

from hubspot_sandbox_refresh.config import ObjectConfig
from hubspot_sandbox_refresh.hubspot_client import HubSpotAPIError
from hubspot_sandbox_refresh.load import (
    PENDING_RULES_FILE,
    _period_days,
    _value_date,
    make_rule_removal_prompt,
    run_load,
)

CHANGE_ORDER = ObjectConfig(
    logical_name="change_order",
    file_name="change_orders.json",
    external_id_properties=("change_order_id",),
    kind="custom",
    custom_label_plural="Change Orders",
)

SCHEMAS_DOC = {
    "objects": {
        "change_order": {
            "prod_internal_name": "p1_change_orders",
            "sandbox_internal_name": "p2_change_orders",
            "properties": [{"name": "change_order_id"}],
            "sandbox_properties": [
                {"name": "change_order_id", "type": "string"},
                {"name": "complete_estimate_by", "type": "date"},
                {"name": "effective_on", "type": "date"},
                {"name": "title", "type": "string"},
            ],
            "value_maps": {},
            "sandbox_pipeline_values": {},
        },
    },
    "association_types": [],
}

RULES = [
    {
        "propertyName": "complete_estimate_by",
        "propertyValidationRules": [
            {
                "ruleType": "AFTER_DURATION",
                "ruleArguments": ["P0D"],
                "shouldApplyNormalization": None,
            }
        ],
    },
    {
        "propertyName": "effective_on",
        "propertyValidationRules": [{"ruleType": "BEFORE_DURATION", "ruleArguments": ["P0D"]}],
    },
    {
        "propertyName": "title",
        "propertyValidationRules": [{"ruleType": "MAX_LENGTH", "ruleArguments": ["64"]}],
    },
]
AFTER_KEY = ("complete_estimate_by", "AFTER_DURATION")


class _FakeSandbox:
    def __init__(self, *, fail_upsert=False, fail_restore=False):
        self.fail_upsert = fail_upsert
        self.fail_restore = fail_restore
        self.calls: list[tuple] = []
        self.rules = {
            (e["propertyName"], r["ruleType"]): r
            for e in RULES
            for r in e["propertyValidationRules"]
        }
        self.upserted: list[dict] = []

    def list_schemas(self):
        return [{"fullyQualifiedName": "p2_change_orders", "objectTypeId": "2-99"}]

    def list_property_validations(self, object_type):
        self.calls.append(("list", object_type))
        by_prop: dict[str, list] = {}
        for (prop, _), rule in self.rules.items():
            by_prop.setdefault(prop, []).append(dict(rule))
        return [{"propertyName": p, "propertyValidationRules": r} for p, r in by_prop.items()]

    def put_property_validation_rule(
        self, object_type, property_name, rule_type, rule_arguments, should_apply_normalization=None
    ):
        self.calls.append(("put", object_type, property_name, rule_type, rule_arguments))
        if self.fail_restore:
            raise HubSpotAPIError("restore failed")
        self.rules[(property_name, rule_type)] = {
            "ruleType": rule_type,
            "ruleArguments": rule_arguments,
            "shouldApplyNormalization": should_apply_normalization,
        }
        return {}

    def batch_upsert(self, object_type, records, id_property):
        self.calls.append(("upsert", object_type))
        if self.fail_upsert:
            raise HubSpotAPIError("boom")
        self.upserted.extend(records)
        for row in records:
            value = row["properties"].get("complete_estimate_by")
            if value is not None and value < str(date.today()):
                assert AFTER_KEY not in self.rules, "past date written while the rule is on"
        return [
            {"id": f"s{row['external_id']}", "properties": {id_property: row["external_id"]}}
            for row in records
        ], []

    def batch_read_by_id_property(self, object_type, id_property, external_ids):
        return []

    def batch_create_associations(self, from_type, to_type, rows):
        return []


def _operator_who_removes(sandbox):
    """A prompt whose operator really removes the rules in the UI before answering y."""

    def prompt(logical, rules):
        for rule in rules:
            sandbox.rules.pop((rule["property_name"], rule["rule_type"]), None)
        return True

    return prompt


def _write_data(tmp_path, rows):
    (tmp_path / "change_orders.json").write_text(json.dumps(rows))
    (tmp_path / "associations.json").write_text(json.dumps([]))


def _row(ext, **props):
    return {"external_id": ext, "properties": {"change_order_id": ext, "title": "Roof", **props}}


def _kinds(sandbox):
    return [c[0] for c in sandbox.calls]


def _load(sandbox, tmp_path, **kwargs):
    return run_load(sandbox, SCHEMAS_DOC, {"change_order": CHANGE_ORDER}, {}, tmp_path, **kwargs)


# --- unit helpers ---------------------------------------------------------------------------


def test_period_days_parses_iso_periods_and_clamps_negatives():
    assert _period_days("P0D") == 0
    assert _period_days("P30D") == 30
    assert _period_days("P1Y") == 365
    assert _period_days("P2W") == 14
    assert _period_days("-P200Y") == 0  # HubSpot treats a negative period as zero
    assert _period_days("garbage") is None


def test_value_date_handles_iso_and_epoch_millis():
    assert str(_value_date("2026-07-23")) == "2026-07-23"
    assert str(_value_date("2026-07-23T10:00:00Z")) == "2026-07-23"
    assert str(_value_date("1784764800000")) == "2026-07-23"
    assert _value_date("") is None
    assert _value_date("not a date") is None


# --- flows ----------------------------------------------------------------------------------


def test_operator_removes_rule_values_load_and_rule_is_recreated(tmp_path):
    _write_data(tmp_path, [_row("CO1", complete_estimate_by="2020-01-01")])
    sandbox = _FakeSandbox()

    summary = _load(sandbox, tmp_path, rule_removal_prompt=_operator_who_removes(sandbox))

    # list -> prompt (operator removes) -> re-list to verify -> write -> re-create
    assert _kinds(sandbox) == ["list", "list", "upsert", "put"]
    assert sandbox.upserted[0]["properties"]["complete_estimate_by"] == "2020-01-01"
    assert sandbox.rules[AFTER_KEY]["ruleArguments"] == ["P0D"]
    obj = summary["objects"][0]
    assert (obj["paused_rules"], obj["dropped_rule_values"]) == (1, 0)
    assert not (tmp_path / PENDING_RULES_FILE).exists()


def test_rule_is_recreated_even_when_the_write_fails(tmp_path):
    _write_data(tmp_path, [_row("CO1", complete_estimate_by="2020-01-01")])
    sandbox = _FakeSandbox(fail_upsert=True)

    with pytest.raises(HubSpotAPIError, match="boom"):
        _load(sandbox, tmp_path, rule_removal_prompt=_operator_who_removes(sandbox))

    assert _kinds(sandbox) == ["list", "list", "upsert", "put"]
    assert AFTER_KEY in sandbox.rules
    assert not (tmp_path / PENDING_RULES_FILE).exists()


def test_declined_prompt_drops_only_the_violating_values(tmp_path):
    _write_data(
        tmp_path,
        [
            _row("CO1", complete_estimate_by="2020-01-01"),  # past: violates
            _row("CO2", complete_estimate_by="2099-01-01"),  # future: fine
        ],
    )
    sandbox = _FakeSandbox()

    summary = _load(sandbox, tmp_path, rule_removal_prompt=lambda logical, rules: False)

    assert _kinds(sandbox) == ["list", "upsert"]
    by_id = {r["external_id"]: r["properties"] for r in sandbox.upserted}
    assert "complete_estimate_by" not in by_id["CO1"]
    assert by_id["CO2"]["complete_estimate_by"] == "2099-01-01"
    assert by_id["CO1"]["title"] == "Roof"  # the record itself still loads
    obj = summary["objects"][0]
    assert (obj["paused_rules"], obj["dropped_rule_values"]) == (0, 1)


def test_no_prompt_callable_behaves_like_declining(tmp_path):
    _write_data(tmp_path, [_row("CO1", complete_estimate_by="2020-01-01")])
    sandbox = _FakeSandbox()

    summary = _load(sandbox, tmp_path)

    assert _kinds(sandbox) == ["list", "upsert"]
    assert summary["objects"][0]["dropped_rule_values"] == 1


def test_operator_says_yes_but_rule_is_still_there_falls_back_to_dropping(tmp_path):
    _write_data(tmp_path, [_row("CO1", complete_estimate_by="2020-01-01")])
    sandbox = _FakeSandbox()

    summary = _load(sandbox, tmp_path, rule_removal_prompt=lambda logical, rules: True)

    assert _kinds(sandbox) == ["list", "list", "upsert"]  # verified, nothing to re-create
    assert "complete_estimate_by" not in sandbox.upserted[0]["properties"]
    obj = summary["objects"][0]
    assert (obj["paused_rules"], obj["dropped_rule_values"]) == (0, 1)


def test_values_that_satisfy_the_rules_never_trigger_a_prompt(tmp_path):
    # Future complete_estimate_by and past effective_on both pass; title's rule is
    # not time-relative. No prompt, nothing dropped.
    _write_data(
        tmp_path, [_row("CO1", complete_estimate_by="2099-01-01", effective_on="2020-01-01")]
    )
    sandbox = _FakeSandbox()
    asked = []

    _load(sandbox, tmp_path, rule_removal_prompt=lambda *a: asked.append(a) or True)

    assert asked == []
    assert _kinds(sandbox) == ["list", "upsert"]
    assert sandbox.upserted[0]["properties"]["complete_estimate_by"] == "2099-01-01"


def test_before_duration_rule_blocks_future_dates(tmp_path):
    _write_data(tmp_path, [_row("CO1", effective_on="2099-01-01")])
    sandbox = _FakeSandbox()
    asked = []

    _load(
        sandbox, tmp_path, rule_removal_prompt=lambda logical, rules: asked.extend(rules) or False
    )

    assert [(r["property_name"], r["rule_type"], r["violating"]) for r in asked] == [
        ("effective_on", "BEFORE_DURATION", 1)
    ]


def test_dry_run_reports_but_neither_prompts_nor_drops(tmp_path):
    _write_data(tmp_path, [_row("CO1", complete_estimate_by="2020-01-01")])
    sandbox = _FakeSandbox()
    asked = []

    summary = _load(sandbox, tmp_path, dry_run=True, rule_removal_prompt=lambda *a: asked.append(a))

    assert asked == []
    assert _kinds(sandbox) == ["list"]
    assert summary["objects"][0]["dropped_rule_values"] == 0
    assert not (tmp_path / PENDING_RULES_FILE).exists()


def test_failed_recreate_is_recorded_and_retried_on_the_next_run(tmp_path):
    _write_data(tmp_path, [_row("CO1", complete_estimate_by="2020-01-01")])
    sandbox = _FakeSandbox(fail_restore=True)

    _load(sandbox, tmp_path, rule_removal_prompt=_operator_who_removes(sandbox))

    pending = json.loads((tmp_path / PENDING_RULES_FILE).read_text())
    assert [
        (r["object_type"], r["property_name"], r["rule_type"], r["rule_arguments"]) for r in pending
    ] == [("2-99", "complete_estimate_by", "AFTER_DURATION", ["P0D"])]

    # Next run re-creates the leftover first, then proceeds normally.
    sandbox2 = _FakeSandbox()
    del sandbox2.rules[AFTER_KEY]  # the sandbox really is missing it
    _load(sandbox2, tmp_path, rule_removal_prompt=_operator_who_removes(sandbox2))
    assert _kinds(sandbox2)[0] == "put"
    assert not (tmp_path / PENDING_RULES_FILE).exists()


def test_pending_rules_are_left_alone_by_a_dry_run(tmp_path):
    _write_data(tmp_path, [])
    (tmp_path / PENDING_RULES_FILE).write_text(
        json.dumps(
            [
                {
                    "object": "change_order",
                    "object_type": "2-99",
                    "property_name": "complete_estimate_by",
                    "rule_type": "AFTER_DURATION",
                    "rule_arguments": ["P0D"],
                    "should_apply_normalization": None,
                }
            ]
        )
    )
    sandbox = _FakeSandbox()

    _load(sandbox, tmp_path, dry_run=True)

    assert "put" not in _kinds(sandbox)
    assert (tmp_path / PENDING_RULES_FILE).exists()


def test_unreadable_rules_are_a_warning_not_an_abort(tmp_path, capsys):
    _write_data(tmp_path, [_row("CO1")])

    class _NoScope(_FakeSandbox):
        def list_property_validations(self, object_type):
            raise HubSpotAPIError("403 forbidden")

    _load(_NoScope(), tmp_path)

    assert "could not read validation rules" in capsys.readouterr().out


# --- the prompt itself ----------------------------------------------------------------------

BLOCKING = [
    {
        "object": "change_order",
        "object_type": "2-99",
        "property_name": "complete_estimate_by",
        "rule_type": "AFTER_DURATION",
        "rule_arguments": ["P0D"],
        "should_apply_normalization": None,
        "violating": 31,
    }
]


def test_prompt_accepts_only_an_explicit_yes():
    assert make_rule_removal_prompt(assume_yes=False, reader=lambda _: "y")("co", BLOCKING)
    assert make_rule_removal_prompt(assume_yes=False, reader=lambda _: "YES")("co", BLOCKING)
    assert not make_rule_removal_prompt(assume_yes=False, reader=lambda _: "")("co", BLOCKING)
    assert not make_rule_removal_prompt(assume_yes=False, reader=lambda _: "n")("co", BLOCKING)


def test_prompt_with_yes_flag_never_asks_and_answers_no(capsys):
    def reader(_):
        raise AssertionError("must not prompt under --yes")

    assert not make_rule_removal_prompt(assume_yes=True, reader=reader)("co", BLOCKING)
    out = capsys.readouterr().out
    assert "complete_estimate_by" in out and "31 value(s)" in out
