"""Association rows must survive a sandbox portal swap.

Custom association labels get fresh type ids in every sandbox, so a dump that recorded
the sandbox id would only load into the portal the schema cache described at dump time.
The dump therefore records the prod id and the load translates it against the current
cache; rows from older dumps (sandbox `type_id`) still resolve when the portal is unchanged.
"""

from __future__ import annotations

import copy
import json

from hubspot_sandbox_refresh.config import ObjectConfig
from hubspot_sandbox_refresh.dump import run_dump
from hubspot_sandbox_refresh.load import run_load

DEAL = ObjectConfig(
    logical_name="deal",
    file_name="deals.json",
    external_id_properties=("deal_ext_id",),
    kind="native",
    native_object_type="deals",
    pipeline_properties=("pipeline", "dealstage"),
)
PROPERTY = ObjectConfig(
    logical_name="property",
    file_name="properties.json",
    external_id_properties=("property_id",),
    kind="custom",
    custom_label_plural="Properties",
)
OBJECTS = {"deal": DEAL, "property": PROPERTY}

# The cache as it stood at dump time: old sandbox, custom label typeId 68.
OLD_SANDBOX_DOC = {
    "objects": {
        "deal": {
            "prod_internal_name": "deals",
            "sandbox_internal_name": "deals",
            "properties": [{"name": "deal_ext_id"}],
            "sandbox_properties": [{"name": "deal_ext_id", "type": "string"}],
            "value_maps": {},
            "sandbox_pipeline_values": {},
        },
        "property": {
            "prod_internal_name": "p1_properties",
            "sandbox_internal_name": "p2_properties",
            "properties": [{"name": "property_id"}],
            "sandbox_properties": [{"name": "property_id", "type": "string"}],
            "value_maps": {},
            "sandbox_pipeline_values": {},
        },
    },
    "association_types": [
        {
            "from_type": "deal",
            "to_type": "property",
            "prod_type_id": 22,
            "sandbox_type_id": 68,
            "category": "USER_DEFINED",
        }
    ],
}

# The cache after `schemas` ran against a brand-new sandbox: same prod id, new sandbox id.
NEW_SANDBOX_DOC = copy.deepcopy(OLD_SANDBOX_DOC)
NEW_SANDBOX_DOC["objects"]["property"]["sandbox_internal_name"] = "p3_properties"
NEW_SANDBOX_DOC["association_types"][0]["sandbox_type_id"] = 94


class _FakeProd:
    def list_objects(self, object_type, properties):
        if object_type == "deals":
            return [{"id": "10", "properties": {"deal_ext_id": "D1"}}]
        if object_type == "p1_properties":
            return [{"id": "1", "properties": {"property_id": "P1"}}]
        return []

    def batch_read_associations(self, from_type, to_type, from_ids):
        if (from_type, to_type) != ("deals", "p1_properties"):
            return []
        return [
            {
                "from": {"id": "10"},
                "to": [{"toObjectId": "1", "associationTypes": [{"typeId": 22}]}],
            }
        ]


class _FakeSandbox:
    def __init__(self):
        self.created_associations: list[tuple[str, str, dict]] = []

    # No validation rules in these fakes; the pause/restore path is covered in
    # test_validation_rules.py.
    def list_schemas(self):
        return []

    def list_property_validations(self, object_type):
        return []

    def batch_upsert(self, object_type, records, id_property):
        return [
            {"id": f"s{row['external_id']}", "properties": {id_property: row["external_id"]}}
            for row in records
        ], []

    def batch_read_by_id_property(self, object_type, id_property, external_ids):
        return []

    def batch_create_associations(self, from_type, to_type, rows):
        self.created_associations.extend((from_type, to_type, row) for row in rows)
        return []


def test_dump_records_the_prod_type_id_not_the_sandbox_one(tmp_path):
    run_dump(_FakeProd(), OLD_SANDBOX_DOC, OBJECTS, tmp_path)

    rows = json.loads((tmp_path / "associations.json").read_text())
    assert len(rows) == 1
    assert rows[0]["prod_type_id"] == 22
    assert "type_id" not in rows[0]


def test_load_translates_prod_type_id_against_the_current_sandbox(tmp_path):
    run_dump(_FakeProd(), OLD_SANDBOX_DOC, OBJECTS, tmp_path)
    sandbox = _FakeSandbox()

    summary = run_load(sandbox, NEW_SANDBOX_DOC, OBJECTS, {}, tmp_path)

    assert summary["associations"]["skipped_invalid_type"] == 0
    assert sandbox.created_associations == [
        (
            "deals",
            "p3_properties",
            {"from_id": "sD1", "to_id": "sP1", "type_id": 94, "category": "USER_DEFINED"},
        )
    ]


def test_legacy_rows_with_a_sandbox_type_id_still_load_into_the_same_portal(tmp_path):
    (tmp_path / "deals.json").write_text(
        json.dumps([{"external_id": "D1", "properties": {"deal_ext_id": "D1"}}])
    )
    (tmp_path / "properties.json").write_text(
        json.dumps([{"external_id": "P1", "properties": {"property_id": "P1"}}])
    )
    (tmp_path / "associations.json").write_text(
        json.dumps(
            [
                {
                    "from_type": "deal",
                    "from_ext_id": "D1",
                    "to_type": "property",
                    "to_ext_id": "P1",
                    "type_id": 68,
                    "category": "USER_DEFINED",
                }
            ]
        )
    )
    sandbox = _FakeSandbox()

    summary = run_load(sandbox, OLD_SANDBOX_DOC, OBJECTS, {}, tmp_path)

    assert summary["associations"]["skipped_invalid_type"] == 0
    assert [row["type_id"] for _, _, row in sandbox.created_associations] == [68]


def test_legacy_rows_are_skipped_as_invalid_after_a_portal_swap(tmp_path):
    # This is the failure the prod-id rows exist to avoid: a pre-swap dump against a
    # post-swap cache can only be counted, never wired up.
    (tmp_path / "deals.json").write_text(
        json.dumps([{"external_id": "D1", "properties": {"deal_ext_id": "D1"}}])
    )
    (tmp_path / "properties.json").write_text(
        json.dumps([{"external_id": "P1", "properties": {"property_id": "P1"}}])
    )
    (tmp_path / "associations.json").write_text(
        json.dumps(
            [
                {
                    "from_type": "deal",
                    "from_ext_id": "D1",
                    "to_type": "property",
                    "to_ext_id": "P1",
                    "type_id": 68,
                    "category": "USER_DEFINED",
                }
            ]
        )
    )
    sandbox = _FakeSandbox()

    summary = run_load(sandbox, NEW_SANDBOX_DOC, OBJECTS, {}, tmp_path)

    assert summary["associations"]["skipped_invalid_type"] == 1
    assert sandbox.created_associations == []
