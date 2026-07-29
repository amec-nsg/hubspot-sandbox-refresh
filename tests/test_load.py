from __future__ import annotations

from hubspot_sandbox_refresh.hubspot_client import HubSpotAPIError
from hubspot_sandbox_refresh.load import (
    _collect_missing_enum_values,
    _create_missing_enum_options,
    _drop_invalid_enum_values,
    _drop_rows_with_unmapped_pipeline_or_stage,
    _strip_skipped_properties,
    _translate_row_values,
    _truncate_overlong_string_values,
    _warn_batch_errors,
)


# --- _strip_skipped_properties -------------------------------------------------------------------


def test_strip_skipped_properties_removes_skip_list_and_calculated_keys():
    rows = [
        {
            "properties": {
                "hubspot_owner_id": "123",
                "hs_pinned_engagement_id": "375124522705",
                "hs_calculated_foo": "x",
                "name": "Acme",
            }
        },
        {"properties": {"hs_owning_teams": "348255127", "region": "10"}},
    ]

    stripped = _strip_skipped_properties(rows)

    assert rows[0]["properties"] == {"name": "Acme"}
    assert rows[1]["properties"] == {"region": "10"}
    assert stripped == {
        "hubspot_owner_id",
        "hs_pinned_engagement_id",
        "hs_calculated_foo",
        "hs_owning_teams",
    }


def test_strip_skipped_properties_noop_on_clean_rows():
    rows = [{"properties": {"name": "Acme"}}]

    assert _strip_skipped_properties(rows) == set()
    assert rows[0]["properties"] == {"name": "Acme"}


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


def test_drop_invalid_enum_values_leaves_pipeline_properties_alone():
    rows = [{"properties": {"pipeline": "default", "dealstage": "s1"}}]
    sandbox_props = [
        _enum_sandbox_prop("pipeline", []),
        _enum_sandbox_prop("dealstage", []),
    ]

    invalid = _drop_invalid_enum_values(rows, sandbox_props)

    assert rows[0]["properties"] == {"pipeline": "default", "dealstage": "s1"}
    assert invalid == {}


# --- _collect_missing_enum_values ---------------------------------------------------------------


def test_collect_missing_enum_values_splits_multi_values():
    rows = [{"properties": {"region": "10;99", "tags": "a"}}]
    sandbox_props = [
        _enum_sandbox_prop("region", ["10"]),
        _enum_sandbox_prop("tags", ["a"]),
    ]

    missing = _collect_missing_enum_values(rows, sandbox_props)

    assert missing == {"region": {"99"}}


def test_collect_missing_enum_values_excludes_pipeline_properties():
    rows = [{"properties": {"pipeline": "px", "dealstage": "sx"}}]
    sandbox_props = [
        _enum_sandbox_prop("pipeline", ["p1"]),
        _enum_sandbox_prop("dealstage", ["s1"]),
    ]

    assert _collect_missing_enum_values(rows, sandbox_props) == {}


# --- _create_missing_enum_options ----------------------------------------------------------------


class _FakePropertyClient:
    def __init__(self, live_properties):
        self.live_properties = live_properties
        self.patches = []
        self.patch_error = None

    def get_property(self, object_type, property_name):
        payload = self.live_properties[property_name]
        if isinstance(payload, Exception):
            raise payload
        return payload

    def update_property(self, object_type, property_name, payload):
        if self.patch_error is not None:
            raise self.patch_error
        self.patches.append((object_type, property_name, payload))
        return {}


def _prod_enum_prop(name, options):
    return {
        "name": name,
        "type": "enumeration",
        "options": [{"value": v, "label": label} for v, label in options],
    }


def test_create_missing_enum_options_patches_and_updates_cache():
    rows = [{"properties": {"region": "10;99"}}]
    sandbox_props = [_enum_sandbox_prop("region", ["10"])]
    prod_props = [_prod_enum_prop("region", [("10", "Ten"), ("99", "Ninety Nine")])]
    client = _FakePropertyClient(
        {"region": {"options": [{"label": "Ten", "value": "10"}], "modificationMetadata": {}}}
    )

    created = _create_missing_enum_options(
        client, "widget", "widgets", rows, sandbox_props, prod_props
    )

    assert created == {"region": ["99"]}
    assert len(client.patches) == 1
    object_type, property_name, payload = client.patches[0]
    assert (object_type, property_name) == ("widgets", "region")
    assert payload["options"] == [
        {"label": "Ten", "value": "10"},
        {"label": "Ninety Nine", "value": "99", "hidden": False, "displayOrder": -1},
    ]
    # Downstream validation must now accept the created value.
    assert _drop_invalid_enum_values(rows, sandbox_props) == {}


def test_create_missing_enum_options_falls_back_to_value_as_label():
    rows = [{"properties": {"region": "99"}}]
    sandbox_props = [_enum_sandbox_prop("region", ["10"])]
    client = _FakePropertyClient({"region": {"options": [], "modificationMetadata": {}}})

    created = _create_missing_enum_options(client, "widget", "widgets", rows, sandbox_props, [])

    assert created == {"region": ["99"]}
    payload = client.patches[0][2]
    assert payload["options"][0]["label"] == "99"


def test_create_missing_enum_options_skips_read_only_options(capsys):
    rows = [{"properties": {"region": "99"}}]
    sandbox_props = [_enum_sandbox_prop("region", ["10"])]
    client = _FakePropertyClient(
        {"region": {"options": [], "modificationMetadata": {"readOnlyOptions": True}}}
    )

    created = _create_missing_enum_options(client, "widget", "widgets", rows, sandbox_props, [])

    assert created == {}
    assert client.patches == []
    assert "read-only" in capsys.readouterr().out


def test_create_missing_enum_options_skips_read_only_definition(capsys):
    rows = [{"properties": {"region": "99"}}]
    sandbox_props = [_enum_sandbox_prop("region", ["10"])]
    client = _FakePropertyClient(
        {"region": {"options": [], "modificationMetadata": {"readOnlyDefinition": True}}}
    )

    created = _create_missing_enum_options(client, "widget", "widgets", rows, sandbox_props, [])

    assert created == {}
    assert client.patches == []
    assert "read-only" in capsys.readouterr().out


def test_create_missing_enum_options_stale_cache_skips_patch_but_refreshes():
    rows = [{"properties": {"region": "99"}}]
    sandbox_props = [_enum_sandbox_prop("region", ["10"])]
    client = _FakePropertyClient(
        {
            "region": {
                "options": [{"label": "Ten", "value": "10"}, {"label": "NN", "value": "99"}],
                "modificationMetadata": {},
            }
        }
    )

    created = _create_missing_enum_options(client, "widget", "widgets", rows, sandbox_props, [])

    assert created == {}
    assert client.patches == []
    assert _drop_invalid_enum_values(rows, sandbox_props) == {}


def test_create_missing_enum_options_patch_failure_leaves_cache_untouched(capsys):
    rows = [{"properties": {"region": "99"}}]
    sandbox_props = [_enum_sandbox_prop("region", ["10"])]
    client = _FakePropertyClient({"region": {"options": [], "modificationMetadata": {}}})
    client.patch_error = HubSpotAPIError("boom")

    created = _create_missing_enum_options(client, "widget", "widgets", rows, sandbox_props, [])

    assert created == {}
    assert "boom" in capsys.readouterr().out
    assert _drop_invalid_enum_values(rows, sandbox_props) == {"region": {"99"}}


def test_create_missing_enum_options_dry_run_updates_cache_without_api_calls():
    rows = [{"properties": {"region": "99"}}]
    sandbox_props = [_enum_sandbox_prop("region", ["10"])]
    prod_props = [_prod_enum_prop("region", [("99", "Ninety Nine")])]

    created = _create_missing_enum_options(
        None, "widget", "widgets", rows, sandbox_props, prod_props, dry_run=True
    )

    assert created == {"region": ["99"]}
    assert _drop_invalid_enum_values(rows, sandbox_props) == {}


def test_create_missing_enum_options_noop_when_all_values_valid():
    rows = [{"properties": {"region": "10"}}]
    sandbox_props = [_enum_sandbox_prop("region", ["10"])]

    created = _create_missing_enum_options(None, "widget", "widgets", rows, sandbox_props, [])

    assert created == {}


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


def test_drop_rows_with_unmapped_pipeline_or_stage_prefers_pipeline_values():
    # Properties API returned pipeline/dealstage with no options; the pipelines API
    # data captured at schema discovery must win.
    rows = [
        {"properties": {"pipeline": "default", "dealstage": "s1"}},
        {"properties": {"pipeline": "default", "dealstage": "bogus"}},
    ]
    sandbox_props = [
        _enum_sandbox_prop("pipeline", []),
        _enum_sandbox_prop("dealstage", []),
    ]
    pipeline_values = {"pipeline": ["default"], "dealstage": ["s1", "s2"]}

    kept, skipped, invalid = _drop_rows_with_unmapped_pipeline_or_stage(
        rows, sandbox_props, pipeline_values
    )

    assert kept == [{"properties": {"pipeline": "default", "dealstage": "s1"}}]
    assert skipped == 1
    assert invalid == {"dealstage": {"bogus"}}


def test_drop_rows_with_unmapped_pipeline_or_stage_empty_options_mean_no_validation():
    # No option data at all (empty options, no pipelines-API data, e.g. an old
    # schema cache) must not skip every row.
    rows = [{"properties": {"pipeline": "default", "dealstage": "s1"}}]
    sandbox_props = [
        _enum_sandbox_prop("pipeline", []),
        _enum_sandbox_prop("dealstage", []),
    ]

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

