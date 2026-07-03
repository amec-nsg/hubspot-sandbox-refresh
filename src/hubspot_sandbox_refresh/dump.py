from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from hubspot_sandbox_refresh.config import (
    CALCULATED_PREFIXES,
    DATA_DIR,
    GLOBAL_SKIP_PROPERTIES,
    ObjectConfig,
)
from hubspot_sandbox_refresh.hubspot_client import HubSpotClient
from hubspot_sandbox_refresh.ui import (
    make_progress,
    print_dump_summary,
    progress_success,
)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _properties_for_dump(schema_object: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for prop in schema_object.get("properties", []):
        name = prop.get("name")
        if name:
            names.append(name)
    return sorted(set(names))


def _sanitize_properties(props: dict[str, Any], read_only_names: set[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in props.items():
        if key in GLOBAL_SKIP_PROPERTIES:
            continue
        if key in read_only_names:
            continue
        if any(key.startswith(prefix) for prefix in CALCULATED_PREFIXES):
            continue
        out[key] = value
    return out


def _parse_association_targets(result: dict[str, Any]) -> list[dict[str, Any]]:
    targets = result.get("to")
    if isinstance(targets, list):
        return targets
    return []


def _target_id(target: dict[str, Any]) -> str | None:
    value = target.get("toObjectId") or target.get("id")
    return str(value) if value is not None else None


def _target_type_ids(target: dict[str, Any]) -> set[int]:
    out: set[int] = set()
    types = target.get("associationTypes") or target.get("types") or []
    if isinstance(types, list):
        for item in types:
            type_id = item.get("typeId") or item.get("associationTypeId") or item.get("id")
            if type_id is not None:
                out.add(int(type_id))
    return out


def run_dump(
    prod: HubSpotClient,
    schemas_doc: dict[str, Any],
    objects: dict[str, ObjectConfig],
    data_dir: Path = DATA_DIR,
) -> dict[str, Any]:
    started_at = time.monotonic()
    data_dir.mkdir(parents=True, exist_ok=True)

    id_map: dict[str, dict[str, str]] = {logical: {} for logical in objects}
    object_summaries: list[dict[str, Any]] = []

    object_total = len(objects)
    with make_progress(total=object_total) as progress:
        task_id = None if progress is None else progress.add_task("Dumping objects", total=object_total)
        for index, (logical, cfg) in enumerate(objects.items(), start=1):
            object_started_at = time.monotonic()
            schema_obj = schemas_doc["objects"][logical]
            internal_name = schema_obj["prod_internal_name"]
            properties = _properties_for_dump(schema_obj)
            read_only_names = {
                p["name"]
                for p in schema_obj.get("properties", [])
                if p.get("read_only") and p.get("name")
            }

            if progress is not None and task_id is not None:
                progress.update(task_id, description=f"Dumping {logical} from {internal_name}")

            records = prod.list_objects(internal_name, properties)
            output_rows: list[dict[str, Any]] = []
            skipped_missing_external = 0

            for rec in records:
                hs_id = str(rec.get("id"))
                props = rec.get("properties", {})
                ext_id = props.get(cfg.external_id_property)
                if not ext_id:
                    skipped_missing_external += 1
                    continue
                ext_id = str(ext_id)
                id_map[logical][hs_id] = ext_id
                output_rows.append(
                    {
                        "external_id": ext_id,
                        "properties": _sanitize_properties(props, read_only_names),
                    }
                )

            _write_json(data_dir / cfg.file_name, output_rows)
            if progress is not None and task_id is not None:
                progress.advance(task_id)
            progress_success(
                progress,
                completed=index,
                total=object_total,
                elapsed_seconds=time.monotonic() - started_at,
                message=(
                    f"Dumped {logical}: wrote {len(output_rows)} rows to {data_dir / cfg.file_name} "
                    f"(skipped missing external id: {skipped_missing_external})"
                ),
            )
            object_summaries.append(
                {
                    "object": logical,
                    "source": internal_name,
                    "rows": len(output_rows),
                    "skipped_missing_external_id": skipped_missing_external,
                    "file": str(data_dir / cfg.file_name),
                    "elapsed_seconds": time.monotonic() - object_started_at,
                }
            )

    association_started_at = time.monotonic()
    associations: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str, int]] = set()
    association_types = schemas_doc.get("association_types", [])
    association_total = max(len(association_types), 1)

    with make_progress(total=association_total) as progress:
        task_id = None
        if progress is not None:
            task_id = progress.add_task("Dumping associations", total=association_total)
        for assoc in association_types:
            from_type = assoc["from_type"]
            to_type = assoc["to_type"]
            prod_type_id = int(assoc["prod_type_id"])
            sandbox_type_id = int(assoc["sandbox_type_id"])
            category = assoc.get("category", "HUBSPOT_DEFINED")

            from_internal = schemas_doc["objects"][from_type]["prod_internal_name"]
            to_internal = schemas_doc["objects"][to_type]["prod_internal_name"]

            if progress is not None and task_id is not None:
                progress.update(task_id, description=f"Associations {from_type} -> {to_type}")

            from_ids = list(id_map[from_type].keys())
            raw_results = prod.batch_read_associations(from_internal, to_internal, from_ids)

            for result in raw_results:
                from_hs_id = str((result.get("from") or {}).get("id"))
                from_ext = id_map[from_type].get(from_hs_id)
                if not from_ext:
                    continue
                for target in _parse_association_targets(result):
                    to_hs_id = _target_id(target)
                    if not to_hs_id:
                        continue
                    to_ext = id_map[to_type].get(to_hs_id)
                    if not to_ext:
                        continue
                    target_type_ids = _target_type_ids(target)
                    if target_type_ids and prod_type_id not in target_type_ids:
                        continue
                    dedupe_key = (from_type, from_ext, to_type, to_ext, sandbox_type_id)
                    if dedupe_key in seen:
                        continue
                    seen.add(dedupe_key)
                    associations.append(
                        {
                            "from_type": from_type,
                            "from_ext_id": from_ext,
                            "to_type": to_type,
                            "to_ext_id": to_ext,
                            "type_id": sandbox_type_id,
                            "category": category,
                        }
                    )
            if progress is not None and task_id is not None:
                progress.advance(task_id)

    associations_path = data_dir / "associations.json"
    _write_json(associations_path, associations)
    progress_success(
        progress,
        completed=association_total,
        total=association_total,
        elapsed_seconds=time.monotonic() - started_at,
        message=f"Dumped associations: wrote {len(associations)} rows to {associations_path}",
    )

    summary = {
        "objects": object_summaries,
        "associations": {
            "rows": len(associations),
            "pairs": len(association_types),
            "file": str(associations_path),
            "elapsed_seconds": time.monotonic() - association_started_at,
        },
        "elapsed_seconds": time.monotonic() - started_at,
    }
    print_dump_summary(summary)
    return summary
