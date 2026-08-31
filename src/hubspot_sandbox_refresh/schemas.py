from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from itertools import permutations
from pathlib import Path
from typing import Any

from hubspot_sandbox_refresh.config import (
    EXTERNAL_ID_SOURCE_RECORD_ID,
    MATCH_STRATEGY_UPSERT,
    ObjectConfig,
    SCHEMAS_FILE,
)
from hubspot_sandbox_refresh.hubspot_client import HubSpotAPIError, HubSpotClient
from hubspot_sandbox_refresh.logging_utils import get_verbose_logger
from hubspot_sandbox_refresh.ui import info


class SchemaDiscoveryError(RuntimeError):
    pass


def _normalize(value: str | None) -> str:
    return (value or "").strip().lower()


def _normalize_label(value: str | None) -> str:
    normalized = _normalize(value)
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized


def _relaxed_label_key(value: str | None) -> str:
    normalized = _normalize_label(value)
    normalized = re.sub(r"\s+\d+$", "", normalized)
    return normalized


def _match_custom_schema(
    custom_schemas: list[dict[str, Any]], label_plural: str
) -> dict[str, Any]:
    expected = _normalize(label_plural)
    for schema in custom_schemas:
        labels = schema.get("labels", {})
        if _normalize(labels.get("plural")) == expected or _normalize(schema.get("name")) == expected:
            return schema
    raise SchemaDiscoveryError(
        f"Could not find custom object schema with label plural '{label_plural}'"
    )


def _props_from_list(properties: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for prop in properties:
        name = prop.get("name")
        if not name:
            continue
        entry: dict[str, Any] = {
            "name": name,
            "type": prop.get("type"),
            "field_type": prop.get("fieldType"),
            "read_only": bool(
                prop.get("modificationMetadata", {}).get("readOnlyValue", False)
            ),
            # batch/upsert's idProperty only matches on unique-value properties, and
            # fails silently otherwise — see _verify_external_id_properties.
            "unique": bool(prop.get("hasUniqueValue", prop.get("unique", False))),
        }
        max_length = prop.get("maxLength") or prop.get("max_length")
        if max_length is not None:
            entry["max_length"] = int(max_length)
        if prop.get("type") == "enumeration":
            entry["options"] = [
                {"value": opt.get("value"), "label": opt.get("label")}
                for opt in prop.get("options", [])
                if opt.get("value") is not None
            ]
        out.append(entry)
    return out


def _build_value_maps(
    prod_props: list[dict[str, Any]], sandbox_props: list[dict[str, Any]]
) -> tuple[dict[str, dict[str, str]], dict[str, list[dict[str, str]]]]:
    sandbox_by_name = {p["name"]: p for p in sandbox_props}
    value_maps: dict[str, dict[str, str]] = {}
    unmapped: dict[str, list[dict[str, str]]] = {}

    for prod_prop in prod_props:
        if prod_prop.get("type") != "enumeration":
            continue
        sandbox_prop = sandbox_by_name.get(prod_prop["name"])
        if not sandbox_prop or sandbox_prop.get("type") != "enumeration":
            continue

        exact_label_to_values: dict[str, list[str]] = {}
        relaxed_label_to_values: dict[str, list[str]] = {}
        for opt in sandbox_prop.get("options", []):
            label = opt.get("label")
            value = opt.get("value")
            if label is None or value is None:
                continue
            exact_label_to_values.setdefault(_normalize_label(label), []).append(str(value))
            relaxed_label_to_values.setdefault(_relaxed_label_key(label), []).append(str(value))

        mapping: dict[str, str] = {}
        prop_unmapped: list[dict[str, str]] = []
        for opt in prod_prop.get("options", []):
            prod_value = opt.get("value")
            prod_label = opt.get("label")
            if prod_value is None or prod_label is None:
                continue

            exact_matches = exact_label_to_values.get(_normalize_label(prod_label), [])
            relaxed_matches = relaxed_label_to_values.get(_relaxed_label_key(prod_label), [])

            sandbox_value: str | None = None
            if len(exact_matches) == 1:
                sandbox_value = exact_matches[0]
            elif len(relaxed_matches) == 1:
                sandbox_value = relaxed_matches[0]

            if sandbox_value is None:
                prop_unmapped.append({"label": str(prod_label), "value": str(prod_value)})
                continue
            if str(prod_value) != str(sandbox_value):
                mapping[str(prod_value)] = str(sandbox_value)

        if mapping:
            value_maps[prod_prop["name"]] = mapping
        if prop_unmapped:
            unmapped[prod_prop["name"]] = prop_unmapped

    return value_maps, unmapped


def _build_pipeline_maps(
    prod_pipelines: list[dict[str, Any]],
    sandbox_pipelines: list[dict[str, Any]],
    pipeline_property: str,
    stage_property: str,
) -> dict[str, dict[str, str]]:
    """Map prod pipeline/stage IDs to sandbox ones by label match.

    Returns {property_name: {prod_id: sandbox_id}} keyed by the object's own pipeline
    and stage property names (deals use pipeline/dealstage, custom objects use
    hs_pipeline/hs_pipeline_stage). Properties with nothing to translate are omitted.
    """
    sandbox_by_label = {
        _normalize_label(p.get("label")): p for p in sandbox_pipelines if p.get("label") and p.get("id")
    }
    pipeline_map: dict[str, str] = {}
    stage_map: dict[str, str] = {}

    for prod_pipeline in prod_pipelines:
        prod_pipeline_id = prod_pipeline.get("id")
        prod_pipeline_label = prod_pipeline.get("label")
        if not prod_pipeline_id or not prod_pipeline_label:
            continue
        sandbox_pipeline = sandbox_by_label.get(_normalize_label(prod_pipeline_label))
        if not sandbox_pipeline:
            continue
        sandbox_pipeline_id = sandbox_pipeline.get("id")
        if sandbox_pipeline_id and str(prod_pipeline_id) != str(sandbox_pipeline_id):
            pipeline_map[str(prod_pipeline_id)] = str(sandbox_pipeline_id)

        sandbox_stages_by_label = {
            _normalize_label(s.get("label")): s
            for s in sandbox_pipeline.get("stages", [])
            if s.get("label") and s.get("id")
        }
        for prod_stage in prod_pipeline.get("stages", []):
            prod_stage_id = prod_stage.get("id")
            prod_stage_label = prod_stage.get("label")
            if not prod_stage_id or not prod_stage_label:
                continue
            sandbox_stage = sandbox_stages_by_label.get(_normalize_label(prod_stage_label))
            if not sandbox_stage:
                continue
            sandbox_stage_id = sandbox_stage.get("id")
            if sandbox_stage_id and str(prod_stage_id) != str(sandbox_stage_id):
                stage_map[str(prod_stage_id)] = str(sandbox_stage_id)

    maps: dict[str, dict[str, str]] = {}
    if pipeline_map:
        maps[pipeline_property] = pipeline_map
    if stage_map:
        maps[stage_property] = stage_map
    return maps


def _resolve_object(
    client: HubSpotClient,
    custom_schemas: list[dict[str, Any]],
    objects: dict[str, ObjectConfig],
    logical: str,
) -> dict[str, Any]:
    cfg = objects[logical]
    if cfg.kind == "native":
        assert cfg.native_object_type is not None
        properties = client.list_properties(cfg.native_object_type)
        return {
            "internal_name": cfg.native_object_type,
            "properties": _props_from_list(properties),
        }

    assert cfg.custom_label_plural is not None
    schema = _match_custom_schema(custom_schemas, cfg.custom_label_plural)
    internal_name = (
        schema.get("fullyQualifiedName")
        or schema.get("objectTypeId")
        or schema.get("name")
    )
    return {
        "internal_name": internal_name,
        "properties": _props_from_list(schema.get("properties", [])),
    }


def _collect_association_types(
    client: HubSpotClient,
    object_mapping: dict[str, dict[str, Any]],
    side_key: str,
    objects: dict[str, ObjectConfig],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int]] = set()
    unavailable = 0

    for from_logical, to_logical in permutations(objects.keys(), 2):
        from_internal = object_mapping[from_logical][side_key]
        to_internal = object_mapping[to_logical][side_key]
        try:
            labels = client.list_association_labels(from_internal, to_internal)
        except HubSpotAPIError as exc:  # pair may not be legal on this portal
            # Most object pairs are simply not associable, so this is expected noise;
            # the per-pair detail goes to the log and only a count is printed.
            unavailable += 1
            get_verbose_logger().warning(
                "labels %s->%s unavailable: %s", from_logical, to_logical, exc
            )
            continue

        for label in labels:
            type_id = label.get("typeId") or label.get("id")
            if type_id is None:
                continue
            type_id = int(type_id)
            key = (from_logical, to_logical, type_id)
            if key in seen:
                continue
            seen.add(key)
            rows.append(
                {
                    "from_type": from_logical,
                    "to_type": to_logical,
                    "type_id": type_id,
                    "category": label.get("category", "HUBSPOT_DEFINED"),
                    "name": label.get("label") or label.get("name"),
                }
            )

    if unavailable:
        portal = getattr(client, "portal_label", side_key)
        info(
            f"{portal}: {unavailable} object pair(s) have no association labels "
            f"(not associable on this portal); see log for detail"
        )

    return sorted(rows, key=lambda x: (x["from_type"], x["to_type"], x["type_id"]))


def _verify_external_id_properties(
    logical: str,
    cfg: ObjectConfig,
    resolved_by_portal: dict[str, dict[str, Any]],
) -> list[str]:
    """Check that every external-ID property exists in both portals, and — for the
    upsert match strategy — that it is a unique-value property.

    HubSpot's batch/upsert only matches on unique-value properties and gives no error
    when the property isn't unique: the lookup just finds nothing and every run creates
    a fresh duplicate. Catching it here is the difference between a readable abort and
    silent, cumulative duplication.

    With external_id_source = "record_id" the ID property carries the prod record's
    HubSpot ID and exists only in the sandbox, so the prod portal is not checked.
    """
    problems: list[str] = []
    for portal, resolved in resolved_by_portal.items():
        if portal == "prod" and cfg.external_id_source == EXTERNAL_ID_SOURCE_RECORD_ID:
            continue
        by_name = {p["name"]: p for p in resolved["properties"] if p.get("name")}
        for prop_name in cfg.external_id_properties:
            prop = by_name.get(prop_name)
            if prop is None:
                problems.append(
                    f"{logical}: external-ID property '{prop_name}' does not exist in "
                    f"{portal} ({resolved['internal_name']})"
                )
                continue
            if cfg.match_strategy == MATCH_STRATEGY_UPSERT and not prop.get("unique"):
                problems.append(
                    f"{logical}: external-ID property '{prop_name}' is not a unique-value "
                    f"property in {portal}; batch/upsert silently fails to match on "
                    f"non-unique properties and would duplicate every record on each run. "
                    f"Recreate the property with hasUniqueValue=true, or set "
                    f'match_strategy = "index" for this object.'
                )
    return problems


def discover_schemas(
    prod: HubSpotClient, sandbox: HubSpotClient, objects: dict[str, ObjectConfig]
) -> dict[str, Any]:
    prod_custom = prod.list_schemas()
    sandbox_custom = sandbox.list_schemas()

    mapping: dict[str, dict[str, Any]] = {}
    external_id_problems: list[str] = []
    for logical, cfg in objects.items():
        prod_resolved = _resolve_object(prod, prod_custom, objects, logical)
        sandbox_resolved = _resolve_object(sandbox, sandbox_custom, objects, logical)
        external_id_problems.extend(
            _verify_external_id_properties(
                logical, cfg, {"prod": prod_resolved, "sandbox": sandbox_resolved}
            )
        )
        value_maps, unmapped_value_options = _build_value_maps(
            prod_resolved["properties"], sandbox_resolved["properties"]
        )

        extra_mappings: dict[str, dict[str, str]] = {}
        sandbox_pipeline_values: dict[str, list[str]] = {}
        if cfg.pipeline_properties:
            pipeline_property, stage_property = cfg.pipeline_properties
            # Custom objects use their fully-qualified name here; deals use "deals".
            prod_pipelines = prod.list_pipelines(prod_resolved["internal_name"])
            sandbox_pipelines = sandbox.list_pipelines(sandbox_resolved["internal_name"])
            extra_mappings = _build_pipeline_maps(
                prod_pipelines, sandbox_pipelines, pipeline_property, stage_property
            )
            # The pipelines API is the source of truth for valid pipeline/stage
            # values — the properties API may return those two with no options.
            sandbox_pipeline_values = {
                pipeline_property: sorted(
                    {str(p["id"]) for p in sandbox_pipelines if p.get("id")}
                ),
                stage_property: sorted(
                    {
                        str(s["id"])
                        for p in sandbox_pipelines
                        for s in p.get("stages", [])
                        if s.get("id")
                    }
                ),
            }

        mapping[logical] = {
            "prod_internal_name": prod_resolved["internal_name"],
            "sandbox_internal_name": sandbox_resolved["internal_name"],
            # Keep the historical "properties" key as the prod property list used by dump.
            "properties": prod_resolved["properties"],
            "sandbox_properties": sandbox_resolved["properties"],
            "value_maps": {**value_maps, **extra_mappings},
            "unmapped_value_options": unmapped_value_options,
            "sandbox_pipeline_values": sandbox_pipeline_values,
            "pipeline_properties": list(cfg.pipeline_properties),
        }

    if external_id_problems:
        raise SchemaDiscoveryError(
            "External-ID property problems:\n"
            + "\n".join(f"- {problem}" for problem in external_id_problems)
        )

    prod_assoc = _collect_association_types(prod, mapping, "prod_internal_name", objects)
    sandbox_assoc = _collect_association_types(sandbox, mapping, "sandbox_internal_name", objects)

    # Map prod type_ids to sandbox type_ids via (from, to, category, name) when IDs don't match.
    sandbox_by_key = {
        (r["from_type"], r["to_type"], int(r["type_id"])): r for r in sandbox_assoc
    }
    sandbox_by_descriptor: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for row in sandbox_assoc:
        descriptor = (
            row["from_type"],
            row["to_type"],
            row.get("category") or "HUBSPOT_DEFINED",
            row.get("name") or "",
        )
        sandbox_by_descriptor[descriptor] = row

    association_types: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for row in prod_assoc:
        direct_key = (row["from_type"], row["to_type"], int(row["type_id"]))
        descriptor = (
            row["from_type"],
            row["to_type"],
            row.get("category") or "HUBSPOT_DEFINED",
            row.get("name") or "",
        )
        sandbox_row = sandbox_by_key.get(direct_key) or sandbox_by_descriptor.get(descriptor)
        if not sandbox_row:
            missing.append(row)
            continue
        association_types.append(
            {
                "from_type": row["from_type"],
                "to_type": row["to_type"],
                "prod_type_id": int(row["type_id"]),
                "sandbox_type_id": int(sandbox_row["type_id"]),
                "category": sandbox_row.get("category") or row.get("category") or "HUBSPOT_DEFINED",
                "name": row.get("name"),
            }
        )

    if missing:
        rendered = "\n".join(
            f"- {row['from_type']} -> {row['to_type']} typeId={row['type_id']} ({row.get('name') or 'unnamed'})"
            for row in missing
        )
        raise SchemaDiscoveryError(
            "Sandbox is missing one or more association labels required by prod:\n" + rendered
        )

    return {
        "objects": mapping,
        "association_types": association_types,
    }


STALE_SCHEMA_CACHE_DAYS = 7


def save_schemas(doc: dict[str, Any], path: Path = SCHEMAS_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    stamped = {**doc, "generated_at": datetime.now(UTC).isoformat()}
    path.write_text(json.dumps(stamped, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def load_schemas(path: Path = SCHEMAS_FILE) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"Schemas file does not exist: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def schema_cache_is_stale(doc: dict[str, Any], *, now: datetime) -> bool:
    generated_at_raw = doc.get("generated_at")
    if not generated_at_raw:
        return True
    try:
        generated_at = datetime.fromisoformat(generated_at_raw)
    except ValueError:
        return True
    return now - generated_at > timedelta(days=STALE_SCHEMA_CACHE_DAYS)
