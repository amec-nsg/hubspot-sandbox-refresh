from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hubspot_sandbox_refresh.config import DEAL_PIPELINE_PROPERTIES, ObjectConfig
from hubspot_sandbox_refresh.schemas import (
    STALE_SCHEMA_CACHE_DAYS,
    SchemaDiscoveryError,
    _build_pipeline_maps,
    _build_value_maps,
    _normalize_label,
    _relaxed_label_key,
    discover_schemas,
    schema_cache_is_stale,
)


def _id_prop(name, unique=True):
    return {"name": name, "type": "string", "hasUniqueValue": unique}


# Discovery asserts every configured external-ID property exists (and, for the upsert
# match strategy, is unique) in both portals, so the default fake portal has them.
DEFAULT_PORTAL_PROPERTIES = {
    "deals": [_id_prop("deal_ext_id")],
    "companies": [_id_prop("company_ext_id")],
}


class FakeClient:
    portal_label = "fake"

    def __init__(self, *, properties=None, association_labels=None, pipelines=None, schemas=None):
        self.properties = DEFAULT_PORTAL_PROPERTIES if properties is None else properties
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


# --- _build_pipeline_maps ----------------------------------------------------------------------


def test_build_pipeline_maps_matches_by_label():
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

    maps = _build_pipeline_maps(prod_pipelines, sandbox_pipelines, "pipeline", "dealstage")

    assert maps == {"pipeline": {"111": "222"}, "dealstage": {"10": "20"}}


def test_build_pipeline_maps_uses_the_given_property_names():
    prod_pipelines = [
        {"id": "111", "label": "Sales", "stages": [{"id": "10", "label": "Won"}]}
    ]
    sandbox_pipelines = [
        {"id": "222", "label": "Sales", "stages": [{"id": "20", "label": "Won"}]}
    ]

    maps = _build_pipeline_maps(
        prod_pipelines, sandbox_pipelines, "hs_pipeline", "hs_pipeline_stage"
    )

    assert maps == {
        "hs_pipeline": {"111": "222"},
        "hs_pipeline_stage": {"10": "20"},
    }


def test_build_pipeline_maps_unmatched_pipeline_produces_no_entries():
    prod_pipelines = [{"id": "111", "label": "Marketing", "stages": []}]
    sandbox_pipelines = [{"id": "222", "label": "Sales", "stages": []}]

    assert _build_pipeline_maps(prod_pipelines, sandbox_pipelines, "pipeline", "dealstage") == {}


def test_build_pipeline_maps_same_ids_produce_no_entries():
    prod_pipelines = [
        {"id": "1", "label": "Sales", "stages": [{"id": "10", "label": "Won"}]}
    ]
    sandbox_pipelines = [
        {"id": "1", "label": "Sales", "stages": [{"id": "10", "label": "Won"}]}
    ]

    assert _build_pipeline_maps(prod_pipelines, sandbox_pipelines, "pipeline", "dealstage") == {}


# --- discover_schemas association-type mapping ------------------------------------------------


def _objects(**deal_overrides):
    return {
        "deal": ObjectConfig(
            logical_name="deal",
            file_name="deals.json",
            external_id_properties=("deal_ext_id",),
            kind="native",
            native_object_type="deals",
            **deal_overrides,
        ),
        "company": ObjectConfig(
            logical_name="company",
            file_name="companies.json",
            external_id_properties=("company_ext_id",),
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

    doc = discover_schemas(
        prod, sandbox, _objects(pipeline_properties=DEAL_PIPELINE_PROPERTIES)
    )

    assert doc["objects"]["deal"]["sandbox_pipeline_values"] == {
        "pipeline": ["default"],
        "dealstage": ["s1", "s2"],
    }
    # company declares no pipeline properties, so pipeline discovery is skipped for it.
    assert doc["objects"]["company"]["sandbox_pipeline_values"] == {}
    assert doc["objects"]["company"]["pipeline_properties"] == []


def test_discover_schemas_skips_pipeline_discovery_without_pipeline_properties():
    calls = []

    class _RecordingClient(FakeClient):
        def list_pipelines(self, object_type):
            calls.append(object_type)
            return super().list_pipelines(object_type)

    prod = _RecordingClient()
    sandbox = _RecordingClient()

    doc = discover_schemas(prod, sandbox, _objects())

    assert calls == []
    assert doc["objects"]["deal"]["sandbox_pipeline_values"] == {}


def test_discover_schemas_maps_custom_object_pipeline_properties():
    schema = {
        "labels": {"plural": "Change Orders"},
        "fullyQualifiedName": "p1_change_orders",
        "properties": [_id_prop("co_id", unique=False)],
    }
    pipelines = {
        "p1_change_orders": [
            {
                "id": "co-pipeline",
                "label": "Change Orders",
                "stages": [{"id": "1", "label": "Estimate Pending"}],
            }
        ]
    }
    sandbox_pipelines = {
        "p1_change_orders": [
            {
                "id": "co-pipeline",
                "label": "Change Orders",
                "stages": [{"id": "9", "label": "Estimate Pending"}],
            }
        ]
    }
    objects = {
        "change_order": ObjectConfig(
            logical_name="change_order",
            file_name="change_orders.json",
            external_id_properties=("co_id",),
            kind="custom",
            custom_label_plural="Change Orders",
            pipeline_properties=("hs_pipeline", "hs_pipeline_stage"),
            match_strategy="index",
        )
    }

    doc = discover_schemas(
        FakeClient(schemas=[schema], pipelines=pipelines),
        FakeClient(schemas=[schema], pipelines=sandbox_pipelines),
        objects,
    )

    obj = doc["objects"]["change_order"]
    assert obj["value_maps"] == {"hs_pipeline_stage": {"1": "9"}}
    assert obj["sandbox_pipeline_values"] == {
        "hs_pipeline": ["co-pipeline"],
        "hs_pipeline_stage": ["9"],
    }


# --- external-ID property verification ---------------------------------------------------------


def _properties_with_non_unique_deal_id():
    return {
        "deals": [_id_prop("deal_ext_id", unique=False)],
        "companies": [_id_prop("company_ext_id")],
    }


def test_discover_schemas_aborts_when_external_id_property_is_not_unique():
    sandbox = FakeClient(properties=_properties_with_non_unique_deal_id())

    with pytest.raises(SchemaDiscoveryError, match="not a unique-value property in sandbox"):
        discover_schemas(FakeClient(), sandbox, _objects())


def test_discover_schemas_aborts_when_external_id_property_is_missing():
    properties = {"companies": [_id_prop("company_ext_id")]}

    with pytest.raises(SchemaDiscoveryError, match="'deal_ext_id' does not exist in prod"):
        discover_schemas(FakeClient(properties=properties), FakeClient(), _objects())


def test_discover_schemas_allows_non_unique_properties_for_the_index_strategy():
    properties = _properties_with_non_unique_deal_id()
    objects = _objects(match_strategy="index")

    doc = discover_schemas(
        FakeClient(properties=properties), FakeClient(properties=properties), objects
    )

    assert doc["objects"]["deal"]["prod_internal_name"] == "deals"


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


# --- record-ID keyed objects ---------------------------------------------------------------


def _record_id_objects(*, sandbox_prop_unique=True):
    objects = {
        "ticket": ObjectConfig(
            logical_name="ticket",
            file_name="tickets.json",
            external_id_properties=("prod_object_id",),
            kind="native",
            native_object_type="tickets",
            external_id_source="record_id",
        ),
    }
    prod_properties = {"tickets": [{"name": "subject", "type": "string"}]}
    sandbox_properties = {
        "tickets": [
            {"name": "subject", "type": "string"},
            _id_prop("prod_object_id", unique=sandbox_prop_unique),
        ]
    }
    return objects, prod_properties, sandbox_properties


def test_discover_schemas_record_id_property_not_required_in_prod():
    objects, prod_properties, sandbox_properties = _record_id_objects()

    doc = discover_schemas(
        FakeClient(properties=prod_properties),
        FakeClient(properties=sandbox_properties),
        objects,
    )

    assert doc["objects"]["ticket"]["sandbox_internal_name"] == "tickets"


def test_discover_schemas_record_id_property_still_checked_in_sandbox():
    objects, prod_properties, sandbox_properties = _record_id_objects()
    sandbox_properties = {"tickets": [{"name": "subject", "type": "string"}]}

    with pytest.raises(
        SchemaDiscoveryError, match="'prod_object_id' does not exist in sandbox"
    ):
        discover_schemas(
            FakeClient(properties=prod_properties),
            FakeClient(properties=sandbox_properties),
            objects,
        )


def test_discover_schemas_record_id_property_must_be_unique_for_upsert():
    objects, prod_properties, sandbox_properties = _record_id_objects(
        sandbox_prop_unique=False
    )

    with pytest.raises(SchemaDiscoveryError, match="not a unique-value property in sandbox"):
        discover_schemas(
            FakeClient(properties=prod_properties),
            FakeClient(properties=sandbox_properties),
            objects,
        )
