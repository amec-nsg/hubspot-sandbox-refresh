from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from hubspot_sandbox_refresh.config import DATA_DIR, ObjectConfig
from hubspot_sandbox_refresh.hubspot_client import HubSpotClient
from hubspot_sandbox_refresh.logging_utils import get_verbose_logger
from hubspot_sandbox_refresh.schemas import _props_from_list
from hubspot_sandbox_refresh.ui import (
    make_progress,
    print_load_summary,
    progress_info,
    progress_success,
    warn,
)


def _warn_batch_errors(context: str, errors: list[dict[str, Any]]) -> None:
    if not errors:
        return
    logger = get_verbose_logger()
    for error in errors:
        logger.error("%s batch error: %s", context, error)
    preview = "; ".join(str(err.get("message", err)) for err in errors[:5])
    extra = "" if len(errors) <= 5 else f" (+{len(errors) - 5} more, see verbose log)"
    warn(f"{context}: {len(errors)} batch error(s): {preview}{extra}")


def _read_json(path: Path):
    if not path.exists():
        raise RuntimeError(
            f"Missing required file: {path}. Run `hubspot-sandbox-refresh dump` first."
        )
    return json.loads(path.read_text(encoding="utf-8"))


def _translate_row_values(
    rows: list[dict],
    value_maps: dict[str, dict[str, str]],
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


def _truncate_overlong_string_values(
    rows: list[dict],
    sandbox_props: list[dict[str, Any]],
    known_max_lengths: dict[str, int],
) -> dict[str, int]:
    max_length_by_prop = {
        prop["name"]: int(prop["max_length"])
        for prop in sandbox_props
        if prop.get("name")
        and prop.get("max_length") is not None
        and prop.get("type") != "enumeration"
    }
    max_length_by_prop.update(
        {k: v for k, v in known_max_lengths.items() if k not in max_length_by_prop}
    )
    truncated: dict[str, int] = {}

    for row in rows:
        props = row.get("properties") or {}
        for prop_name, max_length in max_length_by_prop.items():
            raw = props.get(prop_name)
            if raw is None or raw == "":
                continue
            value = str(raw)
            if len(value) > max_length:
                props[prop_name] = value[:max_length]
                truncated[prop_name] = truncated.get(prop_name, 0) + 1

    return truncated


_PIPELINE_STAGE_PROPERTY_NAMES = {"pipeline", "dealstage"}


def _drop_rows_with_unmapped_pipeline_or_stage(
    rows: list[dict], sandbox_props: list[dict[str, Any]]
) -> tuple[list[dict], int, dict[str, set[str]]]:
    valid_values_by_prop = {
        prop["name"]: {str(opt.get("value")) for opt in prop.get("options", [])}
        for prop in sandbox_props
        if prop.get("name") in _PIPELINE_STAGE_PROPERTY_NAMES and prop.get("type") == "enumeration"
    }
    if not valid_values_by_prop:
        return rows, 0, {}

    kept: list[dict] = []
    invalid: dict[str, set[str]] = {}
    skipped = 0
    for row in rows:
        props = row.get("properties") or {}
        row_is_invalid = False
        for prop_name, valid_values in valid_values_by_prop.items():
            raw = props.get(prop_name)
            if raw is None or raw == "":
                continue
            if str(raw) not in valid_values:
                invalid.setdefault(prop_name, set()).add(str(raw))
                row_is_invalid = True
        if row_is_invalid:
            skipped += 1
        else:
            kept.append(row)

    return kept, skipped, invalid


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
    objects: dict[str, ObjectConfig],
    max_lengths: dict[str, int],
    data_dir: Path = DATA_DIR,
    dry_run: bool = False,
) -> dict[str, Any]:
    started_at = time.monotonic()
    ext_to_hs: dict[str, dict[str, str]] = {logical: {} for logical in objects}
    object_summaries: list[dict[str, Any]] = []

    object_total = len(objects)
    with make_progress(total=object_total) as progress:
        task_id = None if progress is None else progress.add_task("Loading objects", total=object_total)

        for index, (logical, cfg) in enumerate(objects.items(), start=1):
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
                _translate_row_values(rows, value_maps)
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
                sandbox_props = _props_from_list(sandbox.list_properties(internal_name))
            truncated_values = _truncate_overlong_string_values(rows, sandbox_props, max_lengths)
            for prop_name, count in truncated_values.items():
                warn(
                    f"{logical}.{prop_name}: truncated {count} value(s) to sandbox "
                    f"max length"
                )

            rows, skipped_unmapped_pipeline, invalid_pipeline_values = (
                _drop_rows_with_unmapped_pipeline_or_stage(rows, sandbox_props)
            )
            for prop_name, values in invalid_pipeline_values.items():
                preview = ", ".join(sorted(values)[:5])
                extra = "" if len(values) <= 5 else f" (+{len(values) - 5} more)"
                warn(
                    f"{logical}.{prop_name}: {len(values)} unmapped value(s) caused rows to be "
                    f"skipped: {preview}{extra}"
                )
            if skipped_unmapped_pipeline:
                warn(
                    f"{logical}: skipped {skipped_unmapped_pipeline} row(s) with an unmapped "
                    f"pipeline/dealstage value"
                )

            invalid_enum_values = _drop_invalid_enum_values(rows, sandbox_props)
            for prop_name, values in invalid_enum_values.items():
                preview = ", ".join(sorted(values)[:5])
                extra = "" if len(values) <= 5 else f" (+{len(values) - 5} more)"
                warn(
                    f"{logical}.{prop_name}: dropped {len(values)} enum value(s) not allowed "
                    f"in sandbox: {preview}{extra}"
                )

            failed_count = 0
            if dry_run:
                for row in rows:
                    ext_to_hs[logical][str(row["external_id"])] = str(row["external_id"])
            else:
                results, errors = sandbox.batch_upsert(internal_name, rows, cfg.external_id_property)
                failed_count = len(errors)
                _warn_batch_errors(f"{logical} upsert", errors)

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
                    "failed": failed_count,
                    "skipped_unmapped_pipeline": skipped_unmapped_pipeline,
                    "elapsed_seconds": time.monotonic() - object_started_at,
                }
            )

    association_started_at = time.monotonic()
    assoc_rows = _read_json(data_dir / "associations.json")

    create_rows_by_pair: dict[tuple[str, str], list[dict]] = {}
    skipped = 0
    skipped_invalid_type = 0
    association_type_map: dict[tuple[str, str, int], dict[str, Any]] = {}
    valid_sandbox_type_ids: dict[tuple[str, str], set[int]] = {}
    for assoc_type in schemas_doc.get("association_types", []):
        pair = (assoc_type["from_type"], assoc_type["to_type"])
        sandbox_type_id = int(assoc_type["sandbox_type_id"])
        valid_sandbox_type_ids.setdefault(pair, set()).add(sandbox_type_id)
        association_type_map[(pair[0], pair[1], int(assoc_type["prod_type_id"]))] = assoc_type
        association_type_map[(pair[0], pair[1], sandbox_type_id)] = assoc_type

    for row in assoc_rows:
        from_type = row["from_type"]
        to_type = row["to_type"]
        from_id = ext_to_hs[from_type].get(row["from_ext_id"])
        to_id = ext_to_hs[to_type].get(row["to_ext_id"])
        if not from_id or not to_id:
            skipped += 1
            continue

        logical_pair = (from_type, to_type)
        row_type_id = int(row["type_id"])
        assoc_type = association_type_map.get((from_type, to_type, row_type_id))
        if not assoc_type:
            skipped_invalid_type += 1
            continue
        sandbox_type_id = int(assoc_type["sandbox_type_id"])
        if sandbox_type_id not in valid_sandbox_type_ids.get(logical_pair, set()):
            skipped_invalid_type += 1
            continue

        from_internal = schemas_doc["objects"][from_type]["sandbox_internal_name"]
        to_internal = schemas_doc["objects"][to_type]["sandbox_internal_name"]
        key = (from_internal, to_internal)
        create_rows_by_pair.setdefault(key, []).append(
            {
                "from_id": from_id,
                "to_id": to_id,
                "type_id": sandbox_type_id,
                "category": assoc_type.get("category") or row.get("category", "HUBSPOT_DEFINED"),
            }
        )

    if skipped_invalid_type:
        warn(
            f"associations: skipped {skipped_invalid_type} row(s) whose type_id is not valid "
            f"for the current sandbox schema; rerun dump after refreshing schemas if this is unexpected"
        )

    total = 0
    failed_associations = 0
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
                assoc_errors = sandbox.batch_create_associations(
                    from_internal, to_internal, chunk_rows
                )
                failed_associations += len(assoc_errors)
                _warn_batch_errors(f"associations {from_internal} -> {to_internal}", assoc_errors)
            total += len(chunk_rows)
            if progress is not None and task_id is not None:
                progress.advance(task_id)

    progress_success(
        progress,
        completed=association_total,
        total=association_total,
        elapsed_seconds=time.monotonic() - started_at,
        message=(
            f"Prepared associations: would create {total} rows (skipped missing links: {skipped}, skipped invalid types: {skipped_invalid_type})"
            if dry_run
            else (
                f"Created {total - failed_associations} associations (skipped missing links: {skipped}, "
                f"skipped invalid types: {skipped_invalid_type}, failed: {failed_associations})"
            )
        ),
    )

    summary = {
        "objects": object_summaries,
        "associations": {
            "rows": total,
            "groups": groups,
            "skipped": skipped,
            "skipped_invalid_type": skipped_invalid_type,
            "failed": failed_associations,
            "elapsed_seconds": time.monotonic() - association_started_at,
        },
        "elapsed_seconds": time.monotonic() - started_at,
    }
    print_load_summary(summary)
    return summary
