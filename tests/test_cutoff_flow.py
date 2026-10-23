"""Dump -> load with a --created-before cut-off.

The cut-off exists so the sandbox holds the set of records that existed when the dev
database last refreshed from prod, rather than records the dev database has never seen.
Records are filtered at load, from the envelope timestamps the dump carries on each row.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from hubspot_sandbox_refresh.config import ObjectConfig
from hubspot_sandbox_refresh.dump import run_dump
from hubspot_sandbox_refresh.load import run_load

CUTOFF = datetime(2026, 6, 1, tzinfo=UTC)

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
    external_id_properties=("change_order_id",),
    kind="custom",
    custom_label_plural="Change Orders",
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
            "properties": [{"name": "change_order_id"}],
            "sandbox_properties": [{"name": "change_order_id", "type": "string"}],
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
    """One deal, associated to a pre-cutoff and a post-cutoff change order."""

    def list_objects(self, object_type, properties):
        if object_type == "deals":
            return [
                {
                    "id": "10",
                    "createdAt": "2026-01-05T10:00:00.000Z",
                    "updatedAt": "2026-07-20T10:00:00.000Z",
                    "properties": {"deal_ext_id": "D1"},
                }
            ]
        return [
            {
                "id": "1",
                "createdAt": "2026-01-06T10:00:00.000Z",
                "updatedAt": "2026-01-06T10:00:00.000Z",
                "properties": {"change_order_id": "OLD"},
            },
            {
                "id": "2",
                "createdAt": "2026-07-01T10:00:00.000Z",
                "updatedAt": "2026-07-01T10:00:00.000Z",
                "properties": {"change_order_id": "NEW"},
            },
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
        self.upserted = []
        self.created = []
        self.created_associations = []

    # No validation rules in these fakes; the pause/restore path is covered in
    # test_validation_rules.py.
    def list_schemas(self):
        return []

    def list_property_validations(self, object_type):
        return []

    # deal — upsert match strategy
    def batch_upsert(self, object_type, records, id_property):
        self.upserted.extend(records)
        return [
            {"id": "s10", "properties": {id_property: row["external_id"]}} for row in records
        ], []

    def batch_read_by_id_property(self, object_type, id_property, external_ids):
        return []

    # change_order — index match strategy against an empty sandbox
    def list_objects(self, object_type, properties):
        return []

    def batch_update(self, object_type, records):
        return [{"id": r["id"], "properties": r["properties"]} for r in records], []

    def batch_create(self, object_type, records):
        self.created.extend(records)
        return [
            {"id": f"s{index}", "properties": r["properties"]}
            for index, r in enumerate(records, start=100)
        ], []

    def batch_create_associations(self, from_type, to_type, rows):
        self.created_associations.extend(rows)
        return []


def _summary_for(summary, logical):
    return next(row for row in summary["objects"] if row["object"] == logical)


def test_cutoff_excludes_post_cutoff_rows_and_their_associations(tmp_path):
    run_dump(_FakeProd(), SCHEMAS_DOC, OBJECTS, tmp_path)
    sandbox = _FakeSandbox()

    summary = run_load(
        sandbox, SCHEMAS_DOC, OBJECTS, {}, tmp_path, created_before=CUTOFF
    )

    change_orders = _summary_for(summary, "change_order")
    assert change_orders["rows"] == 1
    assert change_orders["skipped_cutoff"] == 1
    # Only the pre-cutoff change order reaches the sandbox...
    assert sandbox.created == [{"properties": {"change_order_id": "OLD"}}]
    # ...so the deal keeps its link to that one, and the link to the excluded record is
    # skipped by the existing "either side missing" path rather than failing the run.
    assert [row["to_id"] for row in sandbox.created_associations] == ["s100"]
    assert summary["associations"]["rows"] == 1
    assert summary["associations"]["skipped"] == 1
    # The deal itself predates the cut-off and is unaffected.
    assert _summary_for(summary, "deal")["skipped_cutoff"] == 0
    assert len(sandbox.upserted) == 1


def test_no_cutoff_loads_rows_that_have_no_created_at(tmp_path):
    # Backward compatibility: data files dumped before cut-off support carry no
    # timestamps, and must still load when no cut-off is requested.
    (tmp_path / "deals.json").write_text(
        json.dumps([{"external_id": "D1", "properties": {"deal_ext_id": "D1"}}])
    )
    (tmp_path / "change_orders.json").write_text(json.dumps([]))
    (tmp_path / "associations.json").write_text(json.dumps([]))
    sandbox = _FakeSandbox()

    summary = run_load(sandbox, SCHEMAS_DOC, OBJECTS, {}, tmp_path)

    assert _summary_for(summary, "deal")["rows"] == 1
    assert _summary_for(summary, "deal")["skipped_cutoff"] == 0
    assert len(sandbox.upserted) == 1


def test_cutoff_against_a_dump_without_created_at_aborts_with_a_redump_message(tmp_path):
    (tmp_path / "deals.json").write_text(
        json.dumps([{"external_id": "D1", "properties": {"deal_ext_id": "D1"}}])
    )
    (tmp_path / "change_orders.json").write_text(json.dumps([]))
    (tmp_path / "associations.json").write_text(json.dumps([]))

    with pytest.raises(RuntimeError, match="deals.json has no created_at"):
        run_load(_FakeSandbox(), SCHEMAS_DOC, OBJECTS, {}, tmp_path, created_before=CUTOFF)
