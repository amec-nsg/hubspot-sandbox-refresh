"""Dump -> load -> associations for an object keyed on the prod record's HubSpot ID.

Tickets have no external-system ID, so external_id_source = "record_id" uses the prod
envelope `id` as the key and load writes it into a sandbox-only unique property
(prod_object_id). This covers the reason the mode exists at all: without an ID carrier
the create responses couldn't be matched back to prod rows, so ticket associations
couldn't be wired.
"""

from __future__ import annotations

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
TICKET = ObjectConfig(
    logical_name="ticket",
    file_name="tickets.json",
    external_id_properties=("prod_object_id",),
    kind="native",
    native_object_type="tickets",
    pipeline_properties=("hs_pipeline", "hs_pipeline_stage"),
    external_id_source="record_id",
)
OBJECTS = {"deal": DEAL, "ticket": TICKET}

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
        "ticket": {
            "prod_internal_name": "tickets",
            "sandbox_internal_name": "tickets",
            # prod_object_id deliberately absent from the prod property list: it only
            # exists in the sandbox.
            "properties": [{"name": "subject"}],
            "sandbox_properties": [
                {"name": "subject", "type": "string"},
                {"name": "prod_object_id", "type": "string"},
            ],
            "value_maps": {},
            "sandbox_pipeline_values": {},
        },
    },
    "association_types": [
        {
            "from_type": "ticket",
            "to_type": "deal",
            "prod_type_id": 27,
            "sandbox_type_id": 27,
            "category": "HUBSPOT_DEFINED",
        }
    ],
}


class _FakeProd:
    def list_objects(self, object_type, properties):
        if object_type == "deals":
            return [{"id": "10", "properties": {"deal_ext_id": "D1"}}]
        # No ticket carries any external-ID property; the envelope id is the key.
        return [
            {"id": "9001", "properties": {"subject": "Broken door"}},
            {"id": "9002", "properties": {"subject": "Leaky roof"}},
        ]

    def batch_read_associations(self, from_type, to_type, from_ids):
        if (from_type, to_type) != ("tickets", "deals"):
            return []
        return [
            {
                "from": {"id": "9001"},
                "to": [{"toObjectId": "10", "associationTypes": [{"typeId": 27}]}],
            }
        ]


class _FakeSandbox:
    def __init__(self):
        self.upserts = []
        self.created_associations = []

    # No validation rules in these fakes; the pause/restore path is covered in
    # test_validation_rules.py.
    def list_schemas(self):
        return []

    def list_property_validations(self, object_type):
        return []

    def batch_upsert(self, object_type, records, id_property):
        self.upserts.append((object_type, id_property, records))
        return [
            {"id": f"s{row['external_id']}", "properties": {id_property: row["external_id"]}}
            for row in records
        ], []

    def batch_read_by_id_property(self, object_type, id_property, external_ids):
        return []

    def batch_create_associations(self, from_type, to_type, rows):
        self.created_associations.extend(rows)
        return []


def test_record_id_objects_flow_through_dump_load_and_associations(tmp_path):
    run_dump(_FakeProd(), SCHEMAS_DOC, OBJECTS, tmp_path)

    ticket_rows = json.loads((tmp_path / "tickets.json").read_text())
    assert [(r["id_property"], r["external_id"]) for r in ticket_rows] == [
        ("prod_object_id", "9001"),
        ("prod_object_id", "9002"),
    ]

    sandbox = _FakeSandbox()
    summary = run_load(sandbox, SCHEMAS_DOC, OBJECTS, {}, tmp_path)

    # The upsert went out keyed on prod_object_id, with the prod record ID injected
    # into the written properties.
    (_, ticket_id_property, ticket_records) = next(
        u for u in sandbox.upserts if u[0] == "tickets"
    )
    assert ticket_id_property == "prod_object_id"
    assert [r["properties"]["prod_object_id"] for r in ticket_records] == ["9001", "9002"]

    ticket_summary = next(row for row in summary["objects"] if row["object"] == "ticket")
    assert ticket_summary["rows"] == 2
    assert ticket_summary["resolved_ids"] == 2

    # The ticket -> deal association resolved both sides.
    assert sandbox.created_associations == [
        {
            "from_id": "s9001",
            "to_id": "sD1",
            "type_id": 27,
            "category": "HUBSPOT_DEFINED",
        }
    ]
    assert summary["associations"]["skipped"] == 0
