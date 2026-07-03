from __future__ import annotations

from hubspot_sandbox_refresh.load import (
    _drop_invalid_enum_values,
    _drop_rows_with_unmapped_pipeline_or_stage,
    _translate_row_values,
    _truncate_overlong_string_values,
    _warn_batch_errors,
)


# --- _translate_row_values -------------------------------------------------------------------


def test_translate_row_values_single_value():
    rows = [{"properties": {"region": "1"}}]
    _translate_row_values(rows, {"region": {"1": "10"}})
    assert rows[0]["properties"]["region"] == "10"


def test_translate_row_values_multi_value():
    rows = [{"properties": {"region": "1;2"}}]
    _translate_row_values(rows, {"region": {"1": "10", "2": "20"}})
    assert rows[0]["properties"]["region"] == "10;20"


def test_translate_row_values_unmapped_value_passed_through():
    rows = [{"properties": {"region": "3"}}]
    _translate_row_values(rows, {"region": {"1": "10"}})
    assert rows[0]["properties"]["region"] == "3"


def test_translate_row_values_empty_or_none_left_alone():
    rows = [{"properties": {"region": None, "other": ""}}]
    _translate_row_values(rows, {"region": {"1": "10"}, "other": {"1": "10"}})
    assert rows[0]["properties"]["region"] is None
    assert rows[0]["properties"]["other"] == ""


def test_translate_row_values_all_parts_empty_pops_property():
    rows = [{"properties": {"region": " ; "}}]
    _translate_row_values(rows, {"region": {"1": "10"}})
    assert "region" not in rows[0]["properties"]


# --- _drop_invalid_enum_values ----------------------------------------------------------------


def _enum_sandbox_prop(name, values):
    return {"name": name, "type": "enumeration", "options": [{"value": v} for v in values]}


def test_drop_invalid_enum_values_drops_invalid_and_reports():
    rows = [{"properties": {"region": "10;99"}}]
    sandbox_props = [_enum_sandbox_prop("region", ["10"])]

    invalid = _drop_invalid_enum_values(rows, sandbox_props)

    assert rows[0]["properties"]["region"] == "10"
    assert invalid == {"region": {"99"}}


def test_drop_invalid_enum_values_keeps_valid_parts():
    rows = [{"properties": {"region": "10;20"}}]
    sandbox_props = [_enum_sandbox_prop("region", ["10", "20"])]

    invalid = _drop_invalid_enum_values(rows, sandbox_props)

    assert rows[0]["properties"]["region"] == "10;20"
    assert invalid == {}


def test_drop_invalid_enum_values_pops_property_when_nothing_survives():
    rows = [{"properties": {"region": "99"}}]
    sandbox_props = [_enum_sandbox_prop("region", ["10"])]

    invalid = _drop_invalid_enum_values(rows, sandbox_props)

    assert "region" not in rows[0]["properties"]
    assert invalid == {"region": {"99"}}


# --- _drop_rows_with_unmapped_pipeline_or_stage -----------------------------------------------


def _dealstage_sandbox_props():
    return [
        {"name": "pipeline", "type": "enumeration", "options": [{"value": "p1"}]},
        {"name": "dealstage", "type": "enumeration", "options": [{"value": "s1"}, {"value": "s2"}]},
    ]


def test_drop_rows_with_unmapped_pipeline_or_stage_skips_untranslatable_dealstage():
    rows = [
        {"properties": {"pipeline": "p1", "dealstage": "unmapped"}},
        {"properties": {"pipeline": "p1", "dealstage": "s1"}},
    ]

    kept, skipped, invalid = _drop_rows_with_unmapped_pipeline_or_stage(
        rows, _dealstage_sandbox_props()
    )

    assert kept == [{"properties": {"pipeline": "p1", "dealstage": "s1"}}]
    assert skipped == 1
    assert invalid == {"dealstage": {"unmapped"}}


def test_drop_rows_with_unmapped_pipeline_or_stage_passes_through_valid_rows():
    rows = [{"properties": {"pipeline": "p1", "dealstage": "s2"}}]

    kept, skipped, invalid = _drop_rows_with_unmapped_pipeline_or_stage(
        rows, _dealstage_sandbox_props()
    )

    assert kept == rows
    assert skipped == 0
    assert invalid == {}


def test_drop_rows_with_unmapped_pipeline_or_stage_noop_without_pipeline_properties():
    rows = [{"properties": {"name": "Acme"}}]
    sandbox_props = [{"name": "name", "type": "string"}]

    kept, skipped, invalid = _drop_rows_with_unmapped_pipeline_or_stage(rows, sandbox_props)

    assert kept == rows
    assert skipped == 0
    assert invalid == {}


# --- _truncate_overlong_string_values -----------------------------------------------------------


def test_truncate_overlong_string_values_truncates_and_counts():
    rows = [
        {"properties": {"description": "abcdefgh"}},
        {"properties": {"description": "short"}},
    ]
    sandbox_props = [{"name": "description", "max_length": 5}]

    truncated = _truncate_overlong_string_values(rows, sandbox_props, {})

    assert rows[0]["properties"]["description"] == "abcde"
    assert rows[1]["properties"]["description"] == "short"
    assert truncated == {"description": 1}


def test_truncate_overlong_string_values_skips_enumeration_properties():
    rows = [{"properties": {"region": "10;20;30"}}]
    sandbox_props = [
        {"name": "region", "type": "enumeration", "max_length": 5, "options": []}
    ]

    truncated = _truncate_overlong_string_values(rows, sandbox_props, {})

    assert rows[0]["properties"]["region"] == "10;20;30"
    assert truncated == {}


def test_truncate_overlong_string_values_uses_known_max_length_as_fallback():
    rows = [{"properties": {"custom_name": "abcdefgh"}}]

    truncated = _truncate_overlong_string_values(rows, [], {"custom_name": 5})

    assert rows[0]["properties"]["custom_name"] == "abcde"
    assert truncated == {"custom_name": 1}


# --- _warn_batch_errors ------------------------------------------------------------------------


def test_warn_batch_errors_no_op_when_empty(capsys):
    _warn_batch_errors("widget upsert", [])
    assert capsys.readouterr().out == ""


def test_warn_batch_errors_prints_context_and_messages(capsys):
    _warn_batch_errors("widget upsert", [{"message": "boom"}])
    out = capsys.readouterr().out
    assert "widget upsert" in out
    assert "boom" in out

