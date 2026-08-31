from __future__ import annotations

import inspect
import json

from hubspot_sandbox_refresh.config import ObjectConfig
from hubspot_sandbox_refresh.dump import _sanitize_properties, run_dump


def test_run_dump_has_no_dry_run_parameter():
    assert "dry_run" not in inspect.signature(run_dump).parameters


def test_sanitize_properties_strips_global_skip_list():
    props = {"createdate": "2024-01-01", "name": "Acme"}
    out = _sanitize_properties(props, read_only_names=set())
    assert out == {"name": "Acme"}


def test_sanitize_properties_strips_read_only():
    props = {"score": "42", "name": "Acme"}
    out = _sanitize_properties(props, read_only_names={"score"})
    assert out == {"name": "Acme"}


def test_sanitize_properties_strips_hs_calculated_prefix():
    props = {"hs_calculated_total": "100", "name": "Acme"}
    out = _sanitize_properties(props, read_only_names=set())
    assert out == {"name": "Acme"}


def test_sanitize_properties_keeps_everything_else():
    props = {"name": "Acme", "custom_field": "value"}
    out = _sanitize_properties(props, read_only_names=set())
    assert out == {"name": "Acme", "custom_field": "value"}


# --- fallback external ID ----------------------------------------------------------------------


class _FakeProdClient:
    def __init__(self, records_by_type=None, associations=None):
        self.records_by_type = records_by_type or {}
        self.associations = associations or {}

    def list_objects(self, object_type, properties):
        return self.records_by_type.get(object_type, [])

    def batch_read_associations(self, from_type, to_type, from_ids):
        return self.associations.get((from_type, to_type), [])


def _change_order_cfg():
    return ObjectConfig(
        logical_name="change_order",
        file_name="change_orders.json",
        external_id_properties=("request_id", "change_order_id"),
        kind="custom",
        custom_label_plural="Change Orders",
        pipeline_properties=("hs_pipeline", "hs_pipeline_stage"),
        match_strategy="index",
    )


def _change_order_schemas_doc():
    return {
        "objects": {
            "change_order": {
                "prod_internal_name": "p1_change_orders",
                "properties": [
                    {"name": "request_id"},
                    {"name": "change_order_id"},
                    {"name": "name"},
                ],
            }
        },
        "association_types": [],
    }


def _dump_change_orders(tmp_path, records):
    prod = _FakeProdClient({"p1_change_orders": records})
    summary = run_dump(
        prod, _change_order_schemas_doc(), {"change_order": _change_order_cfg()}, tmp_path
    )
    rows = json.loads((tmp_path / "change_orders.json").read_text())
    return rows, summary["objects"][0]


def test_run_dump_records_which_property_supplied_the_key(tmp_path):
    records = [
        # Request path: created as a request, later promoted, so both IDs are set.
        {"id": "1", "properties": {"request_id": "R1", "change_order_id": "C1"}},
        # Direct path: created straight as a change order, so no request id.
        {"id": "2", "properties": {"request_id": "", "change_order_id": "C2"}},
    ]

    rows, summary = _dump_change_orders(tmp_path, records)

    # Preference order, not "last non-empty wins": the promoted record keeps the key
    # it was created with, so the key never flips mid-lifecycle.
    assert [(r["id_property"], r["external_id"]) for r in rows] == [
        ("request_id", "R1"),
        ("change_order_id", "C2"),
    ]
    assert summary["skipped_missing_external_id"] == 0


def test_run_dump_writes_envelope_timestamps_outside_properties(tmp_path):
    # createdate / hs_lastmodifieddate are in GLOBAL_SKIP_PROPERTIES, so the only
    # surviving creation timestamp is the one lifted off the record envelope. It has to
    # stay out of `properties` or load would try to write it to the sandbox.
    records = [
        {
            "id": "1",
            "createdAt": "2026-03-14T09:22:11.000Z",
            "updatedAt": "2026-07-01T18:03:44.000Z",
            "properties": {
                "request_id": "R1",
                "createdate": "2026-03-14T09:22:11.000Z",
                "hs_lastmodifieddate": "2026-07-01T18:03:44.000Z",
            },
        }
    ]

    rows, _ = _dump_change_orders(tmp_path, records)

    assert rows[0]["created_at"] == "2026-03-14T09:22:11.000Z"
    assert rows[0]["updated_at"] == "2026-07-01T18:03:44.000Z"
    assert rows[0]["properties"] == {"request_id": "R1"}


def test_run_dump_records_without_envelope_timestamps_get_none(tmp_path):
    rows, _ = _dump_change_orders(tmp_path, [{"id": "1", "properties": {"request_id": "R1"}}])

    assert rows[0]["created_at"] is None
    assert rows[0]["updated_at"] is None


def test_run_dump_skips_records_with_no_candidate_property_set(tmp_path):
    records = [
        {"id": "1", "properties": {"request_id": "R1"}},
        {"id": "2", "properties": {"request_id": "", "change_order_id": None}},
        {"id": "3", "properties": {}},
    ]

    rows, summary = _dump_change_orders(tmp_path, records)

    assert [r["external_id"] for r in rows] == ["R1"]
    assert summary["skipped_missing_external_id"] == 2


def test_run_dump_keeps_colliding_ids_from_different_properties_distinct(tmp_path):
    # Request 500 and change order 500 are different records; keying the row on the
    # raw value alone would collapse them and mis-wire their associations.
    records = [
        {"id": "1", "properties": {"request_id": "500"}},
        {"id": "2", "properties": {"change_order_id": "500"}},
    ]

    rows, _ = _dump_change_orders(tmp_path, records)

    assert {(r["id_property"], r["external_id"]) for r in rows} == {
        ("request_id", "500"),
        ("change_order_id", "500"),
    }


def test_run_dump_writes_id_properties_on_associations(tmp_path):
    schemas_doc = {
        "objects": {
            "deal": {"prod_internal_name": "deals", "properties": [{"name": "deal_ext_id"}]},
            "change_order": _change_order_schemas_doc()["objects"]["change_order"],
        },
        "association_types": [
            {
                "from_type": "deal",
                "to_type": "change_order",
                "prod_type_id": 1,
                "sandbox_type_id": 1,
                "category": "USER_DEFINED",
            }
        ],
    }
    objects = {
        "deal": ObjectConfig(
            logical_name="deal",
            file_name="deals.json",
            external_id_properties=("deal_ext_id",),
            kind="native",
            native_object_type="deals",
        ),
        "change_order": _change_order_cfg(),
    }
    prod = _FakeProdClient(
        records_by_type={
            "deals": [{"id": "10", "properties": {"deal_ext_id": "D1"}}],
            "p1_change_orders": [
                {"id": "1", "properties": {"request_id": "500"}},
                {"id": "2", "properties": {"change_order_id": "500"}},
            ],
        },
        associations={
            ("deals", "p1_change_orders"): [
                {
                    "from": {"id": "10"},
                    "to": [
                        {"toObjectId": "1", "associationTypes": [{"typeId": 1}]},
                        {"toObjectId": "2", "associationTypes": [{"typeId": 1}]},
                    ],
                }
            ]
        },
    )

    run_dump(prod, schemas_doc, objects, tmp_path)
    assoc_rows = json.loads((tmp_path / "associations.json").read_text())

    assert [(r["to_id_property"], r["to_ext_id"]) for r in assoc_rows] == [
        ("request_id", "500"),
        ("change_order_id", "500"),
    ]
    assert {r["from_id_property"] for r in assoc_rows} == {"deal_ext_id"}


# --- record-ID keyed objects ---------------------------------------------------------------


def _ticket_cfg():
    return ObjectConfig(
        logical_name="ticket",
        file_name="tickets.json",
        external_id_properties=("prod_object_id",),
        kind="native",
        native_object_type="tickets",
        pipeline_properties=("hs_pipeline", "hs_pipeline_stage"),
        external_id_source="record_id",
    )


def test_run_dump_record_id_source_keys_rows_on_envelope_id(tmp_path):
    # prod_object_id exists only in the sandbox, so no prod record carries it — with
    # external_id_source = "record_id" the envelope id is the key and nothing skips.
    records = [
        {"id": "9001", "properties": {"subject": "A"}},
        {"id": "9002", "properties": {"subject": "B"}},
    ]
    prod = _FakeProdClient({"tickets": records})
    schemas_doc = {
        "objects": {
            "ticket": {
                "prod_internal_name": "tickets",
                "properties": [{"name": "subject"}],
            }
        },
        "association_types": [],
    }

    summary = run_dump(prod, schemas_doc, {"ticket": _ticket_cfg()}, tmp_path)
    rows = json.loads((tmp_path / "tickets.json").read_text())

    assert [(r["id_property"], r["external_id"]) for r in rows] == [
        ("prod_object_id", "9001"),
        ("prod_object_id", "9002"),
    ]
    # The key lives outside `properties` until load injects it for the sandbox write.
    assert all("prod_object_id" not in r["properties"] for r in rows)
    assert summary["objects"][0]["skipped_missing_external_id"] == 0
