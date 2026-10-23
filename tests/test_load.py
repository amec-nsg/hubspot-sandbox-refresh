from __future__ import annotations

from datetime import UTC, datetime

import pytest

from hubspot_sandbox_refresh.config import ObjectConfig, parse_cutoff
from hubspot_sandbox_refresh.hubspot_client import HubSpotAPIError
from hubspot_sandbox_refresh.load import (
    _build_sandbox_index,
    _drop_rows_created_after,
    _collect_missing_enum_values,
    _create_missing_enum_options,
    _drop_invalid_enum_values,
    _drop_rows_with_unmapped_pipeline_or_stage,
    _group_rows_by_id_property,
    _inject_record_id_property,
    _row_key,
    _strip_skipped_properties,
    _translate_row_values,
    _truncate_overlong_string_values,
    _update_or_create_rows,
    _upsert_rows,
    _warn_batch_errors,
)

# Deals name their pipeline properties this way; every helper now takes the set from
# the object's own config rather than a module-level constant.
PIPELINE_PROPS = {"pipeline", "dealstage"}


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

    invalid = _drop_invalid_enum_values(rows, sandbox_props, PIPELINE_PROPS)

    assert rows[0]["properties"]["region"] == "10"
    assert invalid == {"region": {"99"}}


def test_drop_invalid_enum_values_keeps_valid_parts():
    rows = [{"properties": {"region": "10;20"}}]
    sandbox_props = [_enum_sandbox_prop("region", ["10", "20"])]

    invalid = _drop_invalid_enum_values(rows, sandbox_props, PIPELINE_PROPS)

    assert rows[0]["properties"]["region"] == "10;20"
    assert invalid == {}


def test_drop_invalid_enum_values_pops_property_when_nothing_survives():
    rows = [{"properties": {"region": "99"}}]
    sandbox_props = [_enum_sandbox_prop("region", ["10"])]

    invalid = _drop_invalid_enum_values(rows, sandbox_props, PIPELINE_PROPS)

    assert "region" not in rows[0]["properties"]
    assert invalid == {"region": {"99"}}


def test_drop_invalid_enum_values_leaves_pipeline_properties_alone():
    rows = [{"properties": {"pipeline": "default", "dealstage": "s1"}}]
    sandbox_props = [
        _enum_sandbox_prop("pipeline", []),
        _enum_sandbox_prop("dealstage", []),
    ]

    invalid = _drop_invalid_enum_values(rows, sandbox_props, PIPELINE_PROPS)

    assert rows[0]["properties"] == {"pipeline": "default", "dealstage": "s1"}
    assert invalid == {}


# --- _collect_missing_enum_values ---------------------------------------------------------------


def test_collect_missing_enum_values_splits_multi_values():
    rows = [{"properties": {"region": "10;99", "tags": "a"}}]
    sandbox_props = [
        _enum_sandbox_prop("region", ["10"]),
        _enum_sandbox_prop("tags", ["a"]),
    ]

    missing = _collect_missing_enum_values(rows, sandbox_props, PIPELINE_PROPS)

    assert missing == {"region": {"99"}}


def test_collect_missing_enum_values_excludes_pipeline_properties():
    rows = [{"properties": {"pipeline": "px", "dealstage": "sx"}}]
    sandbox_props = [
        _enum_sandbox_prop("pipeline", ["p1"]),
        _enum_sandbox_prop("dealstage", ["s1"]),
    ]

    assert _collect_missing_enum_values(rows, sandbox_props, PIPELINE_PROPS) == {}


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
        client, "widget", "widgets", rows, sandbox_props, prod_props, PIPELINE_PROPS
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
    assert _drop_invalid_enum_values(rows, sandbox_props, PIPELINE_PROPS) == {}


def test_create_missing_enum_options_falls_back_to_value_as_label():
    rows = [{"properties": {"region": "99"}}]
    sandbox_props = [_enum_sandbox_prop("region", ["10"])]
    client = _FakePropertyClient({"region": {"options": [], "modificationMetadata": {}}})

    created = _create_missing_enum_options(
        client, "widget", "widgets", rows, sandbox_props, [], PIPELINE_PROPS
    )

    assert created == {"region": ["99"]}
    payload = client.patches[0][2]
    assert payload["options"][0]["label"] == "99"


def test_create_missing_enum_options_skips_read_only_options(capsys):
    rows = [{"properties": {"region": "99"}}]
    sandbox_props = [_enum_sandbox_prop("region", ["10"])]
    client = _FakePropertyClient(
        {"region": {"options": [], "modificationMetadata": {"readOnlyOptions": True}}}
    )

    created = _create_missing_enum_options(
        client, "widget", "widgets", rows, sandbox_props, [], PIPELINE_PROPS
    )

    assert created == {}
    assert client.patches == []
    assert "read-only" in capsys.readouterr().out


def test_create_missing_enum_options_skips_read_only_definition(capsys):
    rows = [{"properties": {"region": "99"}}]
    sandbox_props = [_enum_sandbox_prop("region", ["10"])]
    client = _FakePropertyClient(
        {"region": {"options": [], "modificationMetadata": {"readOnlyDefinition": True}}}
    )

    created = _create_missing_enum_options(
        client, "widget", "widgets", rows, sandbox_props, [], PIPELINE_PROPS
    )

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

    created = _create_missing_enum_options(
        client, "widget", "widgets", rows, sandbox_props, [], PIPELINE_PROPS
    )

    assert created == {}
    assert client.patches == []
    assert _drop_invalid_enum_values(rows, sandbox_props, PIPELINE_PROPS) == {}


def test_create_missing_enum_options_patch_failure_leaves_cache_untouched(capsys):
    rows = [{"properties": {"region": "99"}}]
    sandbox_props = [_enum_sandbox_prop("region", ["10"])]
    client = _FakePropertyClient({"region": {"options": [], "modificationMetadata": {}}})
    client.patch_error = HubSpotAPIError("boom")

    created = _create_missing_enum_options(
        client, "widget", "widgets", rows, sandbox_props, [], PIPELINE_PROPS
    )

    assert created == {}
    assert "boom" in capsys.readouterr().out
    assert _drop_invalid_enum_values(rows, sandbox_props, PIPELINE_PROPS) == {"region": {"99"}}


def test_create_missing_enum_options_dry_run_updates_cache_without_api_calls():
    rows = [{"properties": {"region": "99"}}]
    sandbox_props = [_enum_sandbox_prop("region", ["10"])]
    prod_props = [_prod_enum_prop("region", [("99", "Ninety Nine")])]

    created = _create_missing_enum_options(
        None, "widget", "widgets", rows, sandbox_props, prod_props, PIPELINE_PROPS, dry_run=True
    )

    assert created == {"region": ["99"]}
    assert _drop_invalid_enum_values(rows, sandbox_props, PIPELINE_PROPS) == {}


def test_create_missing_enum_options_noop_when_all_values_valid():
    rows = [{"properties": {"region": "10"}}]
    sandbox_props = [_enum_sandbox_prop("region", ["10"])]

    created = _create_missing_enum_options(
        None, "widget", "widgets", rows, sandbox_props, [], PIPELINE_PROPS
    )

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
        rows, _dealstage_sandbox_props(), PIPELINE_PROPS
    )

    assert kept == [{"properties": {"pipeline": "p1", "dealstage": "s1"}}]
    assert skipped == 1
    assert invalid == {"dealstage": {"unmapped"}}


def test_drop_rows_with_unmapped_pipeline_or_stage_passes_through_valid_rows():
    rows = [{"properties": {"pipeline": "p1", "dealstage": "s2"}}]

    kept, skipped, invalid = _drop_rows_with_unmapped_pipeline_or_stage(
        rows, _dealstage_sandbox_props(), PIPELINE_PROPS
    )

    assert kept == rows
    assert skipped == 0
    assert invalid == {}


def test_drop_rows_with_unmapped_pipeline_or_stage_noop_without_pipeline_properties():
    rows = [{"properties": {"name": "Acme"}}]
    sandbox_props = [{"name": "name", "type": "string"}]

    kept, skipped, invalid = _drop_rows_with_unmapped_pipeline_or_stage(rows, sandbox_props, PIPELINE_PROPS)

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
        rows, sandbox_props, PIPELINE_PROPS, pipeline_values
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

    kept, skipped, invalid = _drop_rows_with_unmapped_pipeline_or_stage(rows, sandbox_props, PIPELINE_PROPS)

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


# --- multi-key external IDs -------------------------------------------------------------------


def _change_order_cfg(match_strategy="index"):
    return ObjectConfig(
        logical_name="change_order",
        file_name="change_orders.json",
        external_id_properties=("request_id", "change_order_id"),
        kind="custom",
        custom_label_plural="Change Orders",
        pipeline_properties=("hs_pipeline", "hs_pipeline_stage"),
        match_strategy=match_strategy,
    )


def test_row_key_uses_the_property_the_row_was_dumped_with():
    cfg = _change_order_cfg()
    assert _row_key({"external_id": "1", "id_property": "change_order_id"}, cfg) == (
        "change_order_id",
        "1",
    )


def test_row_key_falls_back_to_the_preferred_property_for_legacy_rows():
    # Rows dumped before external_id_properties existed carry no id_property.
    cfg = _change_order_cfg()
    assert _row_key({"external_id": "1"}, cfg) == ("request_id", "1")


def test_group_rows_by_id_property_partitions_the_two_creation_paths():
    cfg = _change_order_cfg()
    request_path = {"external_id": "R1", "id_property": "request_id", "properties": {}}
    direct_path = {"external_id": "C1", "id_property": "change_order_id", "properties": {}}

    groups = _group_rows_by_id_property([request_path, direct_path], cfg)

    assert groups == {"request_id": [request_path], "change_order_id": [direct_path]}


class _FakeUpsertClient:
    def __init__(self, results_by_property=None):
        self.results_by_property = results_by_property or {}
        self.upserts = []
        self.reads = []

    def batch_upsert(self, object_type, records, id_property):
        self.upserts.append((object_type, id_property, [r["external_id"] for r in records]))
        return self.results_by_property.get(id_property, []), []

    def batch_read_by_id_property(self, object_type, id_property, external_ids):
        self.reads.append((id_property, external_ids))
        return []


def test_upsert_rows_issues_one_batch_per_id_property():
    cfg = _change_order_cfg(match_strategy="upsert")
    rows = [
        {"external_id": "R1", "id_property": "request_id", "properties": {}},
        {"external_id": "C1", "id_property": "change_order_id", "properties": {}},
    ]
    client = _FakeUpsertClient(
        {
            "request_id": [{"id": "100", "properties": {"request_id": "R1"}}],
            "change_order_id": [{"id": "200", "properties": {"change_order_id": "C1"}}],
        }
    )

    resolved, failed = _upsert_rows(client, "change_order", "cos", rows, cfg, None)

    assert client.upserts == [
        ("cos", "request_id", ["R1"]),
        ("cos", "change_order_id", ["C1"]),
    ]
    assert resolved == {("request_id", "R1"): "100", ("change_order_id", "C1"): "200"}
    assert failed == 0
    assert client.reads == []


def test_upsert_rows_falls_back_to_batch_read_per_group():
    cfg = _change_order_cfg(match_strategy="upsert")
    rows = [{"external_id": "C1", "id_property": "change_order_id", "properties": {}}]
    client = _FakeUpsertClient()

    resolved, _ = _upsert_rows(client, "change_order", "cos", rows, cfg, None)

    assert client.reads == [("change_order_id", ["C1"])]
    assert resolved == {}


class _FakeIndexClient:
    def __init__(self, sandbox_records=None, created_ids=None):
        self.sandbox_records = sandbox_records or []
        self.created_ids = list(created_ids or [])
        self.listed = []
        self.updates = []
        self.creates = []

    def list_objects(self, object_type, properties):
        self.listed.append((object_type, properties))
        return self.sandbox_records

    def batch_update(self, object_type, records):
        self.updates.extend(records)
        return [{"id": r["id"], "properties": r["properties"]} for r in records], []

    def batch_create(self, object_type, records):
        self.creates.extend(records)
        results = [
            {"id": self.created_ids.pop(0), "properties": r["properties"]} for r in records
        ]
        return results, []


def test_update_or_create_rows_updates_matches_and_creates_the_rest():
    cfg = _change_order_cfg()
    rows = [
        {"external_id": "R1", "id_property": "request_id", "properties": {"request_id": "R1"}},
        {
            "external_id": "C9",
            "id_property": "change_order_id",
            "properties": {"change_order_id": "C9"},
        },
    ]
    client = _FakeIndexClient(
        sandbox_records=[{"id": "100", "properties": {"request_id": "R1"}}],
        created_ids=["200"],
    )

    resolved, failed, updated, created = _update_or_create_rows(
        client, "change_order", "cos", rows, cfg, None
    )

    assert client.listed == [("cos", ["request_id", "change_order_id"])]
    assert client.updates == [{"id": "100", "properties": {"request_id": "R1"}}]
    assert client.creates == [{"properties": {"change_order_id": "C9"}}]
    assert resolved == {("request_id", "R1"): "100", ("change_order_id", "C9"): "200"}
    assert (failed, updated, created) == (0, 1, 1)


def test_update_or_create_rows_keeps_colliding_values_from_different_properties_distinct():
    # The two 4empire ID sequences may overlap: request 500 and change order 500 are
    # different records, and must not collapse onto one sandbox record.
    cfg = _change_order_cfg()
    rows = [
        {"external_id": "500", "id_property": "request_id", "properties": {"request_id": "500"}},
        {
            "external_id": "500",
            "id_property": "change_order_id",
            "properties": {"change_order_id": "500"},
        },
    ]
    client = _FakeIndexClient(
        sandbox_records=[
            {"id": "100", "properties": {"request_id": "500"}},
            {"id": "200", "properties": {"change_order_id": "500"}},
        ]
    )

    resolved, _, updated, created = _update_or_create_rows(
        client, "change_order", "cos", rows, cfg, None
    )

    assert resolved == {("request_id", "500"): "100", ("change_order_id", "500"): "200"}
    assert (updated, created) == (2, 0)


def test_update_or_create_rows_dry_run_makes_no_writes():
    cfg = _change_order_cfg()
    rows = [{"external_id": "R1", "id_property": "request_id", "properties": {}}]
    client = _FakeIndexClient()

    _, failed, updated, created = _update_or_create_rows(
        client, "change_order", "cos", rows, cfg, None, dry_run=True
    )

    assert client.updates == [] and client.creates == []
    assert (failed, updated, created) == (0, 0, 1)


def test_build_sandbox_index_prefers_the_first_populated_property():
    # A promoted Change Order carries both IDs; it must stay indexed under the
    # request id it was created with, or the next run creates a duplicate.
    cfg = _change_order_cfg()
    client = _FakeIndexClient(
        sandbox_records=[
            {"id": "100", "properties": {"request_id": "R1", "change_order_id": "C1"}},
            {"id": "200", "properties": {"request_id": "", "change_order_id": "C2"}},
        ]
    )

    index = _build_sandbox_index(client, "cos", cfg.external_id_properties)

    assert index == {("request_id", "R1"): "100", ("change_order_id", "C2"): "200"}


# --- pipeline properties on a non-deal object ---------------------------------------------------

CUSTOM_PIPELINE_PROPS = {"hs_pipeline", "hs_pipeline_stage"}


def test_drop_rows_with_unmapped_stage_for_a_custom_object():
    rows = [
        {"properties": {"hs_pipeline": "p1", "hs_pipeline_stage": "s1"}},
        {"properties": {"hs_pipeline": "p1", "hs_pipeline_stage": "unmapped"}},
    ]
    sandbox_props = [
        _enum_sandbox_prop("hs_pipeline", []),
        _enum_sandbox_prop("hs_pipeline_stage", []),
    ]
    pipeline_values = {"hs_pipeline": ["p1"], "hs_pipeline_stage": ["s1"]}

    kept, skipped, invalid = _drop_rows_with_unmapped_pipeline_or_stage(
        rows, sandbox_props, CUSTOM_PIPELINE_PROPS, pipeline_values
    )

    assert kept == [{"properties": {"hs_pipeline": "p1", "hs_pipeline_stage": "s1"}}]
    assert skipped == 1
    assert invalid == {"hs_pipeline_stage": {"unmapped"}}


def test_custom_pipeline_stage_is_excluded_from_enum_handling():
    # Left to the enum path, hs_pipeline_stage would have stage IDs PATCHed onto it as
    # options, or have the stage silently dropped so the row lands in the default stage.
    rows = [{"properties": {"hs_pipeline_stage": "s99"}}]
    sandbox_props = [_enum_sandbox_prop("hs_pipeline_stage", ["s1"])]

    assert _collect_missing_enum_values(rows, sandbox_props, CUSTOM_PIPELINE_PROPS) == {}
    assert _drop_invalid_enum_values(rows, sandbox_props, CUSTOM_PIPELINE_PROPS) == {}
    assert rows[0]["properties"]["hs_pipeline_stage"] == "s99"


def test_object_without_pipeline_properties_treats_stage_like_any_enum():
    rows = [{"properties": {"hs_pipeline_stage": "s99"}}]
    sandbox_props = [_enum_sandbox_prop("hs_pipeline_stage", ["s1"])]

    assert _collect_missing_enum_values(rows, sandbox_props, set()) == {
        "hs_pipeline_stage": {"s99"}
    }


# --- parse_cutoff -------------------------------------------------------------------------------


def test_parse_cutoff_bare_date_is_midnight_utc():
    assert parse_cutoff("2026-06-01") == datetime(2026, 6, 1, tzinfo=UTC)


def test_parse_cutoff_respects_an_explicit_offset():
    # 12:00+02:00 is 10:00 UTC.
    assert parse_cutoff("2026-06-01T12:00:00+02:00") == datetime(2026, 6, 1, 10, 0, tzinfo=UTC)


def test_parse_cutoff_accepts_a_z_suffix():
    assert parse_cutoff("2026-06-01T12:00:00Z") == datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


def test_parse_cutoff_assumes_utc_without_an_offset():
    assert parse_cutoff("2026-06-01T12:00:00") == datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


def test_parse_cutoff_rejects_garbage_and_lists_the_formats():
    with pytest.raises(RuntimeError, match="bare date"):
        parse_cutoff("last tuesday")


# --- _drop_rows_created_after -------------------------------------------------------------------


CUTOFF = datetime(2026, 6, 1, tzinfo=UTC)


def _row(external_id, created_at):
    return {"external_id": external_id, "created_at": created_at, "properties": {}}


def test_drop_rows_created_after_keeps_only_earlier_rows():
    rows = [
        _row("A", "2026-05-31T23:59:59.000Z"),
        _row("B", "2026-06-02T09:00:00.000Z"),
        _row("C", "2025-01-05T00:00:00.000Z"),
    ]

    kept, skipped = _drop_rows_created_after(rows, CUTOFF, "deals.json")

    assert [r["external_id"] for r in kept] == ["A", "C"]
    assert skipped == 1


def test_drop_rows_created_after_excludes_a_row_created_exactly_at_the_cutoff():
    # Strictly less-than: --created-before 2026-06-01 keeps nothing created on June 1.
    rows = [_row("A", "2026-06-01T00:00:00.000Z")]

    kept, skipped = _drop_rows_created_after(rows, CUTOFF, "deals.json")

    assert kept == []
    assert skipped == 1


def test_drop_rows_created_after_compares_across_timezones():
    # 2026-06-01T01:00+03:00 is 2026-05-31T22:00Z, i.e. before the cut-off.
    rows = [_row("A", "2026-06-01T01:00:00+03:00")]

    kept, skipped = _drop_rows_created_after(rows, CUTOFF, "deals.json")

    assert [r["external_id"] for r in kept] == ["A"]
    assert skipped == 0


def test_drop_rows_created_after_raises_on_rows_without_created_at():
    with pytest.raises(RuntimeError, match="predates cut-off support"):
        _drop_rows_created_after([{"external_id": "A", "properties": {}}], CUTOFF, "deals.json")


def test_drop_rows_created_after_raises_on_blank_created_at():
    with pytest.raises(RuntimeError, match="predates cut-off support"):
        _drop_rows_created_after([_row("A", "")], CUTOFF, "deals.json")


def test_drop_rows_created_after_raises_on_malformed_created_at():
    with pytest.raises(RuntimeError, match="could not parse created_at"):
        _drop_rows_created_after([_row("A", "not-a-date")], CUTOFF, "deals.json")


# --- _inject_record_id_property --------------------------------------------------------------


def _record_id_ticket_cfg():
    return ObjectConfig(
        logical_name="ticket",
        file_name="tickets.json",
        external_id_properties=("prod_object_id",),
        kind="native",
        native_object_type="tickets",
        external_id_source="record_id",
    )


def test_inject_record_id_property_writes_key_into_properties():
    rows = [
        {"external_id": "9001", "id_property": "prod_object_id", "properties": {"subject": "A"}},
        # A row with no properties key at all still gets one.
        {"external_id": "9002", "id_property": "prod_object_id"},
    ]

    _inject_record_id_property(rows, _record_id_ticket_cfg())

    assert rows[0]["properties"] == {"subject": "A", "prod_object_id": "9001"}
    assert rows[1]["properties"] == {"prod_object_id": "9002"}


def test_inject_record_id_property_noop_for_properties_source():
    cfg = ObjectConfig(
        logical_name="deal",
        file_name="deals.json",
        external_id_properties=("deal_ext_id",),
        kind="native",
        native_object_type="deals",
    )
    rows = [{"external_id": "D1", "id_property": "deal_ext_id", "properties": {"name": "x"}}]

    _inject_record_id_property(rows, cfg)

    assert rows == [
        {"external_id": "D1", "id_property": "deal_ext_id", "properties": {"name": "x"}}
    ]


def test_strip_skipped_properties_honours_per_object_skip_list():
    rows = [{"properties": {"complete_estimate_by": "2026-07-23", "name": "CO-1"}}]

    stripped = _strip_skipped_properties(rows, ("complete_estimate_by",))

    assert rows[0]["properties"] == {"name": "CO-1"}
    assert stripped == {"complete_estimate_by"}
