"""Dump -> load -> associations for an object with two external-ID properties.

Covers the failure mode that motivated carrying the key property on every row: the
external system draws request IDs and change-order IDs from separate sequences, so
the same raw value can identify two different records. Keying the in-memory maps on
the value alone collapses them and wires associations to the wrong record.
"""

from __future__ import annotations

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
CHANGE_ORDER = ObjectConfig(
    logical_name="change_order",
    file_name="change_orders.json",
    external_id_properties=("request_id", "change_order_id"),
    kind="custom",
    custom_label_plural="Change Orders",
    pipeline_properties=("hs_pipeline", "hs_pipeline_stage"),
    match_strategy="index",
)
OBJECTS = {"deal": DEAL, "change_order": CHANGE_ORDER}

SCHEMAS_DOC = {
    "objects": {
        "deal": {
            "prod_internal_name": "deals",
            "sandbox_internal_name": "deals",
            "properties": [{"name": "deal_ext_id"}],
            "sandbox_properties": [{"name": "deal_ext_id", "type": "string"}],
            "value_maps": {},
            "sandbox_pipeline_values": {},
        },
        "change_order": {
            "prod_internal_name": "p1_change_orders",
            "sandbox_internal_name": "p2_change_orders",
            "properties": [{"name": "request_id"}, {"name": "change_order_id"}],
            "sandbox_properties": [
                {"name": "request_id", "type": "string"},
                {"name": "change_order_id", "type": "string"},
            ],
            "value_maps": {},
            "sandbox_pipeline_values": {},
        },
    },
    "association_types": [
        {
            "from_type": "deal",
            "to_type": "change_order",
            "prod_type_id": 1,
            "sandbox_type_id": 2,
            "category": "USER_DEFINED",
        }
    ],
}


class _FakeProd:
    def list_objects(self, object_type, properties):
        if object_type == "deals":
            return [{"id": "10", "properties": {"deal_ext_id": "D1"}}]
        return [
            {"id": "1", "properties": {"request_id": "500"}},
            {"id": "2", "properties": {"change_order_id": "500"}},
        ]

    def batch_read_associations(self, from_type, to_type, from_ids):
        if (from_type, to_type) != ("deals", "p1_change_orders"):
            return []
        return [
            {
                "from": {"id": "10"},
                "to": [
                    {"toObjectId": "1", "associationTypes": [{"typeId": 1}]},
                    {"toObjectId": "2", "associationTypes": [{"typeId": 1}]},
                ],
            }
        ]


class _FakeSandbox:
    def __init__(self):
        self.created_associations = []

    # No validation rules in these fakes; the pause/restore path is covered in
    # test_validation_rules.py.
    def list_schemas(self):
        return []

    def list_property_validations(self, object_type):
        return []

    # deal — upsert match strategy
    def batch_upsert(self, object_type, records, id_property):
        return [
            {"id": "s10", "properties": {id_property: row["external_id"]}} for row in records
        ], []

    def batch_read_by_id_property(self, object_type, id_property, external_ids):
        return []

    # change_order — index match strategy
    def list_objects(self, object_type, properties):
        return [
            {"id": "s1", "properties": {"request_id": "500"}},
            {"id": "s2", "properties": {"change_order_id": "500"}},
        ]

    def batch_update(self, object_type, records):
        return [{"id": r["id"], "properties": r["properties"]} for r in records], []

    def batch_create(self, object_type, records):
        assert not records, "every row should have matched an existing sandbox record"
        return [], []

    def batch_create_associations(self, from_type, to_type, rows):
        self.created_associations.extend(rows)
        return []


def test_colliding_external_ids_stay_distinct_through_dump_load_and_associations(tmp_path):
    run_dump(_FakeProd(), SCHEMAS_DOC, OBJECTS, tmp_path)
    sandbox = _FakeSandbox()

    summary = run_load(sandbox, SCHEMAS_DOC, OBJECTS, {}, tmp_path)

    # Request 500 and change order 500 resolve to two different sandbox records...
    change_order_summary = next(
        row for row in summary["objects"] if row["object"] == "change_order"
    )
    assert change_order_summary["resolved_ids"] == 2
    assert change_order_summary["updated_records"] == 2
    # ...and the deal is associated to both, not twice to one.
    assert sorted(row["to_id"] for row in sandbox.created_associations) == ["s1", "s2"]
    assert {row["from_id"] for row in sandbox.created_associations} == {"s10"}
    assert summary["associations"]["skipped"] == 0
