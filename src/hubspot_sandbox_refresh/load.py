from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from hubspot_sandbox_refresh.config import DATA_DIR, OBJECTS
from hubspot_sandbox_refresh.hubspot_client import HubSpotClient
from hubspot_sandbox_refresh.ui import (
    make_progress,
    print_load_summary,
    progress_info,
    progress_success,
    warn,
)


def _read_json(path: Path):
    if not path.exists():
        raise FileNotFoundError(f"Missing required file: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _translate_row_values(
    rows: list[dict],
    value_maps: dict[str, dict[str, str]],
    unknown: dict[str, set[str]],
) -> None:
    if not value_maps:
        return
    for row in rows:
        props = row.get("properties") or {}
        for prop_name, mapping in value_maps.items():
            raw = props.get(prop_name)
            if raw is None or raw == "":
                continue
            parts = str(raw).split(";")
            translated: list[str] = []
            for part in parts:
                key = part.strip()
                if not key:
                    continue
                if key in mapping:
                    translated.append(mapping[key])
                else:
                    translated.append(key)
            if translated:
                props[prop_name] = ";".join(translated)
            else:
                props.pop(prop_name, None)


def _props_from_live_properties(properties: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for prop in properties:
        name = prop.get("name")
        if not name:
            continue
        entry: dict[str, Any] = {
            "name": name,
            "type": prop.get("type"),
            "field_type": prop.get("fieldType") or prop.get("field_type"),
        }
        if prop.get("type") == "enumeration":
            entry["options"] = [
                {"value": opt.get("value"), "label": opt.get("label")}
                for opt in prop.get("options", [])
                if opt.get("value") is not None
            ]
        out.append(entry)
    return out


def _drop_invalid_enum_values(
    rows: list[dict], sandbox_props: list[dict[str, Any]]
) -> dict[str, set[str]]:
    valid_values_by_prop = {
        prop["name"]: {str(opt.get("value")) for opt in prop.get("options", [])}
        for prop in sandbox_props
        if prop.get("name") and prop.get("type") == "enumeration"
    }
    invalid: dict[str, set[str]] = {}

    for row in rows:
        props = row.get("properties") or {}
        for prop_name, valid_values in valid_values_by_prop.items():
            raw = props.get(prop_name)
            if raw is None or raw == "":
                continue

            kept: list[str] = []
            for part in str(raw).split(";"):
                key = part.strip()
                if not key:
                    continue
                if key in valid_values:
                    kept.append(key)
                else:
                    invalid.setdefault(prop_name, set()).add(key)

            if kept:
                props[prop_name] = ";".join(kept)
            else:
                props.pop(prop_name, None)

    return invalid


def run_load(
    sandbox: HubSpotClient,
    schemas_doc: dict,
    data_dir: Path = DATA_DIR,
    dry_run: bool = False,
) -> dict[str, Any]:
    started_at = time.monotonic()
    ext_to_hs: dict[str, dict[str, str]] = {logical: {} for logical in OBJECTS}
    object_summaries: list[dict[str, Any]] = []

    object_total = len(OBJECTS)
    with make_progress(total=object_total) as progress:
        task_id = None if progress is None else progress.add_task("Loading objects", total=object_total)

        for index, (logical, cfg) in enumerate(OBJECTS.items(), start=1):
            object_started_at = time.monotonic()
            obj_schema = schemas_doc["objects"][logical]
            internal_name = obj_schema["sandbox_internal_name"]
            value_maps = obj_schema.get("value_maps", {})
            file_path = data_dir / cfg.file_name
            rows = _read_json(file_path)

            if progress is not None and task_id is not None:
                progress.update(task_id, description=f"Loading {logical} into {internal_name}")

            translated_count = 0
            unmapped_value_options = obj_schema.get("unmapped_value_options", {})
            if unmapped_value_options:
                for prop_name, items in unmapped_value_options.items():
                    preview = ", ".join(f"{item['label']}={item['value']}" for item in items[:5])
                    extra = "" if len(items) <= 5 else f" (+{len(items) - 5} more)"
                    warn(
                        f"{logical}.{prop_name}: {len(items)} prod enum options have no unique "
                        f"sandbox match: {preview}{extra}"
                    )
            if value_maps:
                for row in rows:
                    props = row.get("properties") or {}
                    for prop_name in value_maps:
                        if prop_name in props and props[prop_name] not in (None, ""):
                            translated_count += 1
                            break
                _translate_row_values(rows, value_maps, {})
                progress_info(
                    progress,
                    f"{logical}: translated enum values on {translated_count} rows across "
                    f"{len(value_maps)} properties",
                )

            sandbox_props = obj_schema.get("sandbox_properties")
            if sandbox_props is None:
                progress_info(
                    progress,
                    f"{logical}: schema cache has no sandbox property list; fetching live properties",
                )
                sandbox_props = _props_from_live_properties(sandbox.list_properties(internal_name))
            invalid_enum_values = _drop_invalid_enum_values(rows, sandbox_props)
            for prop_name, values in invalid_enum_values.items():
                preview = ", ".join(sorted(values)[:5])
                extra = "" if len(values) <= 5 else f" (+{len(values) - 5} more)"
                warn(
                    f"{logical}.{prop_name}: dropped {len(values)} enum value(s) not allowed "
                    f"in sandbox: {preview}{extra}"
                )

            if dry_run:
                for row in rows:
                    ext_to_hs[logical][str(row["external_id"])] = str(row["external_id"])
            else:
                results = sandbox.batch_upsert(internal_name, rows, cfg.external_id_property)

                for rec in results:
                    rec_id = rec.get("id")
                    ext_id = (rec.get("properties") or {}).get(cfg.external_id_property)
                    if rec_id and ext_id:
                        ext_to_hs[logical][str(ext_id)] = str(rec_id)

                missing = [r["external_id"] for r in rows if r["external_id"] not in ext_to_hs[logical]]
                if missing:
                    progress_info(
                        progress,
                        f"{logical}: upsert response missing {len(missing)} IDs, resolving via "
                        f"batch read by {cfg.external_id_property}",
                    )
                    fallback = sandbox.batch_read_by_id_property(
                        internal_name, cfg.external_id_property, missing
                    )
                    for rec in fallback:
                        rec_id = rec.get("id")
                        ext_id = (rec.get("properties") or {}).get(cfg.external_id_property)
                        if rec_id and ext_id:
                            ext_to_hs[logical][str(ext_id)] = str(rec_id)

            if progress is not None and task_id is not None:
                progress.advance(task_id)
            if dry_run:
                progress_success(
                    progress,
                    completed=index,
                    total=object_total,
                    elapsed_seconds=time.monotonic() - started_at,
                    message=(
                        f"Prepared {logical}: would upsert {len(rows)} rows and resolve "
                        f"{len(ext_to_hs[logical])} sandbox IDs"
                    ),
                )
            else:
                progress_success(
                    progress,
                    completed=index,
                    total=object_total,
                    elapsed_seconds=time.monotonic() - started_at,
                    message=(
                        f"Loaded {logical}: upserted {len(rows)} rows and resolved "
                        f"{len(ext_to_hs[logical])} sandbox IDs"
                    ),
                )
            object_summaries.append(
                {
                    "object": logical,
                    "target": internal_name,
                    "rows": len(rows),
                    "resolved_ids": len(ext_to_hs[logical]),
                    "translated_rows": translated_count,
                    "elapsed_seconds": time.monotonic() - object_started_at,
                }
            )

    association_started_at = time.monotonic()
    assoc_rows = _read_json(data_dir / "associations.json")

    create_rows_by_pair: dict[tuple[str, str], list[dict]] = {}
    skipped = 0

    for row in assoc_rows:
        from_type = row["from_type"]
        to_type = row["to_type"]
        from_id = ext_to_hs[from_type].get(row["from_ext_id"])
        to_id = ext_to_hs[to_type].get(row["to_ext_id"])
        if not from_id or not to_id:
            skipped += 1
            continue

        from_internal = schemas_doc["objects"][from_type]["sandbox_internal_name"]
        to_internal = schemas_doc["objects"][to_type]["sandbox_internal_name"]
        key = (from_internal, to_internal)
        create_rows_by_pair.setdefault(key, []).append(
            {
                "from_id": from_id,
                "to_id": to_id,
                "type_id": int(row["type_id"]),
                "category": row.get("category", "HUBSPOT_DEFINED"),
            }
        )

    total = 0
    groups = len(create_rows_by_pair)
    association_total = max(groups, 1)
    with make_progress(total=association_total) as progress:
        task_id = None
        if progress is not None:
            task_id = progress.add_task("Creating associations", total=association_total)
        for (from_internal, to_internal), chunk_rows in create_rows_by_pair.items():
            if progress is not None and task_id is not None:
                progress.update(
                    task_id,
                    description=f"Associations {from_internal} -> {to_internal}",
                )
            if not dry_run:
                sandbox.batch_create_associations(from_internal, to_internal, chunk_rows)
            total += len(chunk_rows)
            if progress is not None and task_id is not None:
                progress.advance(task_id)

    progress_success(
        progress,
        completed=association_total,
        total=association_total,
        elapsed_seconds=time.monotonic() - started_at,
        message=(
            f"Prepared associations: would create {total} rows (skipped missing links: {skipped})"
            if dry_run
            else f"Created {total} associations (skipped missing links: {skipped})"
        ),
    )

    summary = {
        "objects": object_summaries,
        "associations": {
            "rows": total,
            "groups": groups,
            "skipped": skipped,
            "elapsed_seconds": time.monotonic() - association_started_at,
        },
        "elapsed_seconds": time.monotonic() - started_at,
    }
    print_load_summary(summary)
    return summary
