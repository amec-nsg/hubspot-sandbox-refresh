"""Partial load (--only) against a complete dump.

Covers the design decision behind the flag: objects outside --only are never written,
but associations between a loaded object and records that already exist in the sandbox
are still created — the excluded side is resolved by reading the sandbox's external-ID
index. Association rows touching no loaded object at all are out of scope.
"""

from __future__ import annotations

import json

from hubspot_sandbox_refresh.config import ObjectConfig
from hubspot_sandbox_refresh.load import run_load

OBJECTS = {
    "deal": ObjectConfig(
        logical_name="deal",
        file_name="deals.json",
        external_id_properties=("deal_ext_id",),
        kind="native",
        native_object_type="deals",
    ),
    "company": ObjectConfig(
        logical_name="company",
        file_name="companies.json",
        external_id_properties=("company_ext_id",),
        kind="native",
        native_object_type="companies",
    ),
    "ticket": ObjectConfig(
        logical_name="ticket",
        file_name="tickets.json",
        external_id_properties=("prod_object_id",),
        kind="native",
        native_object_type="tickets",
        external_id_source="record_id",
    ),
}


def _schema_object(internal_name, id_property):
    return {
        "prod_internal_name": internal_name,
        "sandbox_internal_name": internal_name,
        "properties": [{"name": id_property}],
        "sandbox_properties": [{"name": id_property, "type": "string"}],
        "value_maps": {},
        "sandbox_pipeline_values": {},
    }


SCHEMAS_DOC = {
    "objects": {
        "deal": _schema_object("deals", "deal_ext_id"),
        "company": _schema_object("companies", "company_ext_id"),
        "ticket": _schema_object("tickets", "prod_object_id"),
    },
    "association_types": [
        {
            "from_type": "ticket",
            "to_type": "deal",
            "prod_type_id": 27,
            "sandbox_type_id": 27,
            "category": "HUBSPOT_DEFINED",
        },
        {
            "from_type": "deal",
            "to_type": "company",
            "prod_type_id": 5,
            "sandbox_type_id": 5,
            "category": "HUBSPOT_DEFINED",
        },
    ],
}


class _FakeSandbox:
    def __init__(self):
        self.upserted_types = []
        self.listed_types = []
        self.created_associations = []

    # No validation rules in these fakes; the pause/restore path is covered in
    # test_validation_rules.py.
    def list_schemas(self):
        return []

    def list_property_validations(self, object_type):
        return []

    def batch_upsert(self, object_type, records, id_property):
        self.upserted_types.append(object_type)
        return [
            {"id": f"s{row['external_id']}", "properties": {id_property: row["external_id"]}}
            for row in records
        ], []

    def batch_read_by_id_property(self, object_type, id_property, external_ids):
        return []

    # Called only by _build_sandbox_index for objects outside --only.
    def list_objects(self, object_type, properties):
        self.listed_types.append(object_type)
        assert object_type == "deals", "only the referenced excluded object is read"
        return [{"id": "existing-deal", "properties": {"deal_ext_id": "D1"}}]

    def batch_create_associations(self, from_type, to_type, rows):
        self.created_associations.extend(rows)
        return []


def _write_dump_files(tmp_path):
    files = {
        "deals.json": [
            {"external_id": "D1", "id_property": "deal_ext_id", "properties": {}}
        ],
        "companies.json": [
            {"external_id": "C1", "id_property": "company_ext_id", "properties": {}}
        ],
        "tickets.json": [
            {"external_id": "9001", "id_property": "prod_object_id", "properties": {}}
        ],
        "associations.json": [
            {
                "from_type": "ticket",
                "from_id_property": "prod_object_id",
                "from_ext_id": "9001",
                "to_type": "deal",
                "to_id_property": "deal_ext_id",
                "to_ext_id": "D1",
                "type_id": 27,
                "category": "HUBSPOT_DEFINED",
            },
            # Neither side is in --only ticket: out of the run's scope entirely.
            {
                "from_type": "deal",
                "from_id_property": "deal_ext_id",
                "from_ext_id": "D1",
                "to_type": "company",
                "to_id_property": "company_ext_id",
                "to_ext_id": "C1",
                "type_id": 5,
                "category": "HUBSPOT_DEFINED",
            },
        ],
    }
    for name, payload in files.items():
        (tmp_path / name).write_text(json.dumps(payload))


def test_only_loads_selected_objects_and_wires_associations_to_existing_records(tmp_path):
    _write_dump_files(tmp_path)
    sandbox = _FakeSandbox()

    summary = run_load(sandbox, SCHEMAS_DOC, OBJECTS, {}, tmp_path, only={"ticket"})

    # Only tickets were written; deals were read once for association resolution and
    # companies (referenced only by an out-of-scope row) were never touched.
    assert sandbox.upserted_types == ["tickets"]
    assert sandbox.listed_types == ["deals"]
    assert [row["object"] for row in summary["objects"]] == ["ticket"]

    # The ticket -> deal association landed on the pre-existing sandbox deal.
    assert sandbox.created_associations == [
        {
            "from_id": "s9001",
            "to_id": "existing-deal",
            "type_id": 27,
            "category": "HUBSPOT_DEFINED",
        }
    ]
    assert summary["associations"]["skipped_unselected"] == 1
    assert summary["associations"]["skipped"] == 0


def test_only_none_keeps_full_load_behaviour(tmp_path):
    _write_dump_files(tmp_path)
    sandbox = _FakeSandbox()

    summary = run_load(sandbox, SCHEMAS_DOC, OBJECTS, {}, tmp_path, only=None)

    assert sorted(sandbox.upserted_types) == ["companies", "deals", "tickets"]
    assert sandbox.listed_types == []
    assert summary["associations"]["skipped_unselected"] == 0
    assert summary["associations"]["rows"] == 2
