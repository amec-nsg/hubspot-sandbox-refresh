from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hubspot_sandbox_refresh.config import ObjectConfig
from hubspot_sandbox_refresh.schemas import (
    STALE_SCHEMA_CACHE_DAYS,
    SchemaDiscoveryError,
    _build_deal_pipeline_maps,
    _build_value_maps,
    _normalize_label,
    _relaxed_label_key,
    discover_schemas,
    schema_cache_is_stale,
)


class FakeClient:
    def __init__(self, *, properties=None, association_labels=None, pipelines=None, schemas=None):
        self.properties = properties or {}
        self.association_labels = association_labels or {}
        self.pipelines = pipelines or {}
        self.schemas = schemas or []

    def list_schemas(self):
        return self.schemas

    def list_properties(self, object_type):
        return self.properties.get(object_type, [])

    def list_association_labels(self, from_type, to_type):
        return self.association_labels.get((from_type, to_type), [])

    def list_pipelines(self, object_type):
        return self.pipelines.get(object_type, [])


def _enum_prop(name, options):
    return {
        "name": name,
        "type": "enumeration",
        "field_type": "select",
        "options": [{"value": value, "label": label} for value, label in options],
    }


# --- _normalize_label / _relaxed_label_key -------------------------------------------------


def test_normalize_label_collapses_whitespace_and_case():
    assert _normalize_label("  Foo   Bar  ") == "foo bar"


def test_normalize_label_none_input():
    assert _normalize_label(None) == ""


def test_relaxed_label_key_strips_trailing_digits():
    assert _relaxed_label_key("Widget Tier 12") == "widget tier"


def test_relaxed_label_key_none_input():
    assert _relaxed_label_key(None) == ""


# --- _build_value_maps -----------------------------------------------------------------------


def test_build_value_maps_exact_label_match():
    prod_props = [_enum_prop("region", [("1", "North")])]
    sandbox_props = [_enum_prop("region", [("10", "North")])]

    value_maps, unmapped = _build_value_maps(prod_props, sandbox_props)

    assert value_maps == {"region": {"1": "10"}}
    assert unmapped == {}


def test_build_value_maps_relaxed_match_strips_trailing_digits():
    prod_props = [_enum_prop("tier", [("1", "Widget Tier 1")])]
    sandbox_props = [_enum_prop("tier", [("9", "Widget Tier")])]

    value_maps, unmapped = _build_value_maps(prod_props, sandbox_props)

    assert value_maps == {"tier": {"1": "9"}}
    assert unmapped == {}


def test_build_value_maps_ambiguous_relaxed_match_is_unmapped():
    prod_props = [_enum_prop("region", [("1", "Region")])]
    sandbox_props = [_enum_prop("region", [("10", "Region 1"), ("20", "Region 2")])]

    value_maps, unmapped = _build_value_maps(prod_props, sandbox_props)

    assert value_maps == {}
    assert unmapped == {"region": [{"label": "Region", "value": "1"}]}


def test_build_value_maps_identical_values_produce_no_entry():
    prod_props = [_enum_prop("region", [("1", "North")])]
    sandbox_props = [_enum_prop("region", [("1", "North")])]

    value_maps, unmapped = _build_value_maps(prod_props, sandbox_props)

    assert value_maps == {}
    assert unmapped == {}


def test_build_value_maps_ignores_non_enumeration_and_missing_sandbox_props():
    prod_props = [
        {"name": "notes", "type": "string"},
        _enum_prop("missing_in_sandbox", [("1", "North")]),
    ]
    sandbox_props = []

    value_maps, unmapped = _build_value_maps(prod_props, sandbox_props)

    assert value_maps == {}
    assert unmapped == {}


# --- _build_deal_pipeline_maps -----------------------------------------------------------------


def test_build_deal_pipeline_maps_matches_by_label():
    prod_pipelines = [
        {
            "id": "111",
            "label": "Sales",
            "stages": [{"id": "10", "label": "Won"}],
        }
    ]
    sandbox_pipelines = [
        {
            "id": "222",
            "label": "Sales",
            "stages": [{"id": "20", "label": "Won"}],
        }
    ]

    pipeline_map, stage_map = _build_deal_pipeline_maps(prod_pipelines, sandbox_pipelines)

    assert pipeline_map == {"111": "222"}
    assert stage_map == {"10": "20"}


def test_build_deal_pipeline_maps_unmatched_pipeline_produces_no_entries():
    prod_pipelines = [{"id": "111", "label": "Marketing", "stages": []}]
    sandbox_pipelines = [{"id": "222", "label": "Sales", "stages": []}]

    pipeline_map, stage_map = _build_deal_pipeline_maps(prod_pipelines, sandbox_pipelines)

    assert pipeline_map == {}
    assert stage_map == {}


def test_build_deal_pipeline_maps_same_ids_produce_no_entries():
    prod_pipelines = [
        {"id": "1", "label": "Sales", "stages": [{"id": "10", "label": "Won"}]}
    ]
    sandbox_pipelines = [
        {"id": "1", "label": "Sales", "stages": [{"id": "10", "label": "Won"}]}
    ]

    pipeline_map, stage_map = _build_deal_pipeline_maps(prod_pipelines, sandbox_pipelines)

    assert pipeline_map == {}
    assert stage_map == {}


# --- discover_schemas association-type mapping ------------------------------------------------


def _objects():
    return {
        "deal": ObjectConfig(
            logical_name="deal",
            file_name="deals.json",
            external_id_property="deal_ext_id",
            kind="native",
            native_object_type="deals",
        ),
        "company": ObjectConfig(
            logical_name="company",
            file_name="companies.json",
            external_id_property="company_ext_id",
            kind="native",
            native_object_type="companies",
        ),
    }


def test_discover_schemas_direct_type_id_match():
    prod = FakeClient(
        association_labels={
            ("deals", "companies"): [
                {"typeId": 1, "category": "HUBSPOT_DEFINED", "label": "Primary"}
            ]
        }
    )
    sandbox = FakeClient(
        association_labels={
            ("deals", "companies"): [
                {"typeId": 1, "category": "HUBSPOT_DEFINED", "label": "Primary"}
            ]
        }
    )

    doc = discover_schemas(prod, sandbox, _objects())

    assert doc["association_types"] == [
        {
            "from_type": "deal",
            "to_type": "company",
            "prod_type_id": 1,
            "sandbox_type_id": 1,
            "category": "HUBSPOT_DEFINED",
            "name": "Primary",
        }
    ]


def test_discover_schemas_records_sandbox_pipeline_values():
    prod = FakeClient(
        pipelines={
            "deals": [
                {
                    "id": "default",
                    "label": "Sales Pipeline",
                    "stages": [{"id": "s1", "label": "New"}],
                }
            ]
        }
    )
    sandbox = FakeClient(
        pipelines={
            "deals": [
                {
                    "id": "default",
                    "label": "Sales Pipeline",
                    "stages": [{"id": "s1", "label": "New"}, {"id": "s2", "label": "Won"}],
                }
            ]
        }
    )

    doc = discover_schemas(prod, sandbox, _objects())

    assert doc["objects"]["deal"]["sandbox_pipeline_values"] == {
        "pipeline": ["default"],
        "dealstage": ["s1", "s2"],
    }
    assert doc["objects"]["company"]["sandbox_pipeline_values"] == {}


def test_discover_schemas_fallback_descriptor_match():
    prod = FakeClient(
        association_labels={
            ("deals", "companies"): [
                {"typeId": 5, "category": "USER_DEFINED", "label": "Primary"}
            ]
        }
    )
    sandbox = FakeClient(
        association_labels={
            ("deals", "companies"): [
                {"typeId": 105, "category": "USER_DEFINED", "label": "Primary"}
            ]
        }
    )

    doc = discover_schemas(prod, sandbox, _objects())

    assert doc["association_types"] == [
        {
            "from_type": "deal",
            "to_type": "company",
            "prod_type_id": 5,
            "sandbox_type_id": 105,
            "category": "USER_DEFINED",
            "name": "Primary",
        }
    ]


def test_discover_schemas_missing_label_raises_with_offending_rows():
    prod = FakeClient(
        association_labels={
            ("deals", "companies"): [
                {"typeId": 1, "category": "HUBSPOT_DEFINED", "label": "Primary"}
            ]
        }
    )
    sandbox = FakeClient(association_labels={})

    with pytest.raises(SchemaDiscoveryError, match="deal -> company"):
        discover_schemas(prod, sandbox, _objects())


# --- schema_cache_is_stale -----------------------------------------------------------------


def test_schema_cache_is_stale_when_generated_at_missing():
    assert schema_cache_is_stale({}, now=datetime.now(UTC)) is True


def test_schema_cache_is_stale_when_generated_at_unparseable():
    doc = {"generated_at": "not-a-timestamp"}
    assert schema_cache_is_stale(doc, now=datetime.now(UTC)) is True


def test_schema_cache_is_not_stale_when_recent():
    now = datetime.now(UTC)
    doc = {"generated_at": (now - timedelta(days=1)).isoformat()}
    assert schema_cache_is_stale(doc, now=now) is False


def test_schema_cache_is_stale_when_older_than_threshold():
    now = datetime.now(UTC)
    doc = {"generated_at": (now - timedelta(days=STALE_SCHEMA_CACHE_DAYS + 1)).isoformat()}
    assert schema_cache_is_stale(doc, now=now) is True
