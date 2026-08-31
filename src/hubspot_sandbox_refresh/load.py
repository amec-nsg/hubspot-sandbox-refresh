from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from hubspot_sandbox_refresh.config import (
    CALCULATED_PREFIXES,
    DATA_DIR,
    EXTERNAL_ID_SOURCE_RECORD_ID,
    GLOBAL_SKIP_PROPERTIES,
    MATCH_STRATEGY_INDEX,
    ObjectConfig,
    parse_iso_datetime,
    pick_external_id,
)
from hubspot_sandbox_refresh.hubspot_client import HubSpotAPIError, HubSpotClient
from hubspot_sandbox_refresh.logging_utils import get_verbose_logger
from hubspot_sandbox_refresh.schemas import _props_from_list
from hubspot_sandbox_refresh.ui import (
    info,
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


def _inject_record_id_property(rows: list[dict], cfg: ObjectConfig) -> None:
    """For external_id_source = "record_id" objects, write each row's key (the prod
    record's HubSpot ID) into the sandbox-only ID property.

    batch/upsert would set the property from the `id` field on create anyway, but
    setting it explicitly also covers batch/update and keeps the index strategy and
    dry-run row contents honest.
    """
    if cfg.external_id_source != EXTERNAL_ID_SOURCE_RECORD_ID:
        return
    id_property = cfg.external_id_properties[0]
    for row in rows:
        props = row.setdefault("properties", {})
        props[id_property] = str(row["external_id"])


def _strip_skipped_properties(rows: list[dict]) -> set[str]:
    """Drop always-skip properties at load time too, so skip-list changes take
    effect on existing data files without a re-dump. Returns the stripped names."""
    stripped: set[str] = set()
    for row in rows:
        props = row.get("properties") or {}
        for key in list(props):
            if key in GLOBAL_SKIP_PROPERTIES or key.startswith(CALCULATED_PREFIXES):
                del props[key]
                stripped.add(key)
    return stripped


def _drop_rows_created_after(
    rows: list[dict], cutoff: datetime, file_name: str
) -> tuple[list[dict], int]:
    """Keep only rows created strictly before `cutoff`.

    Errors rather than filtering when a row has no usable `created_at`: silently
    dropping every row (or none) is far worse than stopping. Data files dumped before
    cut-off support existed carry no timestamp at all, hence the re-dump message.
    """
    kept: list[dict] = []
    skipped = 0
    for row in rows:
        raw = row.get("created_at")
        if raw is None or raw == "":
            raise RuntimeError(
                f"{file_name} has no created_at field — it predates cut-off support. "
                f"Re-run `hubspot-sandbox-refresh dump` before using --created-before."
            )
        try:
            created_at = parse_iso_datetime(str(raw))
        except ValueError as exc:
            raise RuntimeError(
                f"{file_name}: could not parse created_at {raw!r} on external_id="
                f"{row.get('external_id')!r}"
            ) from exc
        if created_at < cutoff:
            kept.append(row)
        else:
            skipped += 1
    return kept, skipped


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


def _drop_rows_with_unmapped_pipeline_or_stage(
    rows: list[dict],
    sandbox_props: list[dict[str, Any]],
    pipeline_properties: set[str],
    pipeline_values: dict[str, list[str]] | None = None,
) -> tuple[list[dict], int, dict[str, set[str]]]:
    valid_values_by_prop = {
        prop["name"]: {str(opt.get("value")) for opt in prop.get("options", [])}
        for prop in sandbox_props
        if prop.get("name") in pipeline_properties and prop.get("type") == "enumeration"
    }
    # The pipelines API (captured at schema discovery) is authoritative — the
    # properties API may return the pipeline/stage properties with empty options.
    for prop_name, values in (pipeline_values or {}).items():
        if prop_name in pipeline_properties and values:
            valid_values_by_prop[prop_name] = {str(value) for value in values}
    # An empty valid set means we have no data for that property, not that every
    # value is invalid — skip validation rather than skipping every row.
    valid_values_by_prop = {k: v for k, v in valid_values_by_prop.items() if v}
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


def _collect_missing_enum_values(
    rows: list[dict], sandbox_props: list[dict[str, Any]], pipeline_properties: set[str]
) -> dict[str, set[str]]:
    valid_values_by_prop = {
        prop["name"]: {str(opt.get("value")) for opt in prop.get("options", [])}
        for prop in sandbox_props
        if prop.get("name")
        and prop.get("type") == "enumeration"
        and prop["name"] not in pipeline_properties
    }
    missing: dict[str, set[str]] = {}

    for row in rows:
        props = row.get("properties") or {}
        for prop_name, valid_values in valid_values_by_prop.items():
            raw = props.get(prop_name)
            if raw is None or raw == "":
                continue
            for part in str(raw).split(";"):
                key = part.strip()
                if key and key not in valid_values:
                    missing.setdefault(prop_name, set()).add(key)

    return missing


def _create_missing_enum_options(
    sandbox: HubSpotClient,
    logical: str,
    internal_name: str,
    rows: list[dict],
    sandbox_props: list[dict[str, Any]],
    prod_props: list[dict[str, Any]],
    pipeline_properties: set[str],
    dry_run: bool = False,
) -> dict[str, list[str]]:
    """Create sandbox enum options for prod values used in the data but missing there.

    New options keep the prod internal value (so no value_map is needed) and take the
    prod option's label when one exists, falling back to the raw value. Mutates
    sandbox_props in place so downstream validation accepts the new values.

    The object's pipeline/stage properties are excluded — pipelines and their stages
    must pre-exist, and PATCHing stage IDs onto the property as enum options would
    not create them. Properties whose options are read-only in the sandbox are skipped
    with a warning; their values fall through to the usual drop logic.
    Returns {property_name: [values created]}.
    """
    missing = _collect_missing_enum_values(rows, sandbox_props, pipeline_properties)
    if not missing:
        return {}

    prod_labels: dict[str, dict[str, str]] = {}
    for prop in prod_props:
        if prop.get("type") != "enumeration":
            continue
        prod_labels[prop["name"]] = {
            str(opt["value"]): str(opt.get("label") or opt["value"])
            for opt in prop.get("options", [])
            if opt.get("value") is not None
        }

    sandbox_by_name = {p["name"]: p for p in sandbox_props if p.get("name")}
    created: dict[str, list[str]] = {}

    for prop_name in sorted(missing):
        values = sorted(missing[prop_name])
        labels = prod_labels.get(prop_name, {})
        cached_prop = sandbox_by_name[prop_name]

        if dry_run:
            cached_prop.setdefault("options", []).extend(
                {"value": value, "label": labels.get(value, value)} for value in values
            )
            created[prop_name] = values
            continue

        try:
            live = sandbox.get_property(internal_name, prop_name)
        except HubSpotAPIError as exc:
            warn(f"{logical}.{prop_name}: could not read property to add options: {exc}")
            continue

        modification_metadata = live.get("modificationMetadata", {})
        if modification_metadata.get("readOnlyOptions", False) or modification_metadata.get(
            "readOnlyDefinition", False
        ):
            warn(
                f"{logical}.{prop_name}: options are read-only in sandbox; cannot create: "
                + ", ".join(values)
            )
            continue

        live_options = list(live.get("options", []))
        existing_values = {str(opt.get("value")) for opt in live_options}
        new_values = [value for value in values if value not in existing_values]
        new_options = [
            {
                "label": labels.get(value, value),
                "value": value,
                "hidden": False,
                "displayOrder": -1,
            }
            for value in new_values
        ]

        if new_options:
            try:
                sandbox.update_property(
                    internal_name, prop_name, {"options": live_options + new_options}
                )
            except HubSpotAPIError as exc:
                warn(
                    f"{logical}.{prop_name}: failed to create option(s) "
                    f"{', '.join(new_values)}: {exc}"
                )
                continue
            created[prop_name] = new_values

        # Refresh the cached option list from live state; this also picks up options
        # that already existed live but were missing from a stale schema cache.
        cached_prop["options"] = [
            {"value": str(opt["value"]), "label": opt.get("label")}
            for opt in live_options + new_options
            if opt.get("value") is not None
        ]

    return created


def _drop_invalid_enum_values(
    rows: list[dict], sandbox_props: list[dict[str, Any]], pipeline_properties: set[str]
) -> dict[str, set[str]]:
    # Pipeline/stage properties are validated (and rows skipped) by
    # _drop_rows_with_unmapped_pipeline_or_stage; dropping just the value here
    # would silently land the row in HubSpot's default pipeline.
    valid_values_by_prop = {
        prop["name"]: {str(opt.get("value")) for opt in prop.get("options", [])}
        for prop in sandbox_props
        if prop.get("name")
        and prop.get("type") == "enumeration"
        and prop["name"] not in pipeline_properties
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


def _row_key(row: dict, cfg: ObjectConfig) -> tuple[str, str]:
    """(id_property, external_id) for a dumped row.

    Rows dumped before external_id_properties existed carry no id_property; they were
    keyed on the object's only external-ID property, which is now the first entry.
    """
    id_property = row.get("id_property") or cfg.external_id_properties[0]
    return str(id_property), str(row["external_id"])


def _group_rows_by_id_property(
    rows: list[dict], cfg: ObjectConfig
) -> dict[str, list[dict]]:
    """batch/upsert takes exactly one idProperty per call, so rows keyed on different
    properties have to be issued as separate batches."""
    groups: dict[str, list[dict]] = {}
    for row in rows:
        groups.setdefault(_row_key(row, cfg)[0], []).append(row)
    return groups


def _upsert_rows(
    sandbox: HubSpotClient,
    logical: str,
    internal_name: str,
    rows: list[dict],
    cfg: ObjectConfig,
    progress: Any,
) -> tuple[dict[tuple[str, str], str], int]:
    """Match by HubSpot's batch/upsert, one call per external-ID property in use."""
    resolved: dict[tuple[str, str], str] = {}
    failed = 0

    for id_property, group in _group_rows_by_id_property(rows, cfg).items():
        results, errors = sandbox.batch_upsert(internal_name, group, id_property)
        failed += len(errors)
        _warn_batch_errors(f"{logical} upsert ({id_property})", errors)

        for rec in results:
            rec_id = rec.get("id")
            ext_id = (rec.get("properties") or {}).get(id_property)
            if rec_id and ext_id:
                resolved[(id_property, str(ext_id))] = str(rec_id)

        missing = [
            str(row["external_id"])
            for row in group
            if (id_property, str(row["external_id"])) not in resolved
        ]
        if missing:
            progress_info(
                progress,
                f"{logical}: upsert response missing {len(missing)} IDs, resolving via "
                f"batch read by {id_property}",
            )
            for rec in sandbox.batch_read_by_id_property(internal_name, id_property, missing):
                rec_id = rec.get("id")
                ext_id = (rec.get("properties") or {}).get(id_property)
                if rec_id and ext_id:
                    resolved[(id_property, str(ext_id))] = str(rec_id)

    return resolved, failed


def _build_sandbox_index(
    sandbox: HubSpotClient, internal_name: str, id_properties: tuple[str, ...]
) -> dict[tuple[str, str], str]:
    """Read every sandbox record once and index it by (id_property, external_id)."""
    index: dict[tuple[str, str], str] = {}
    for rec in sandbox.list_objects(internal_name, list(id_properties)):
        rec_id = rec.get("id")
        if rec_id is None:
            continue
        picked = pick_external_id(rec.get("properties") or {}, id_properties)
        if picked is None:
            continue
        index[picked] = str(rec_id)
    return index


def _update_or_create_rows(
    sandbox: HubSpotClient,
    logical: str,
    internal_name: str,
    rows: list[dict],
    cfg: ObjectConfig,
    progress: Any,
    dry_run: bool = False,
) -> tuple[dict[tuple[str, str], str], int, int, int]:
    """Match against an index of the sandbox, then batch/update or batch/create.

    Used when the external-ID properties are not unique-value properties, where
    batch/upsert's idProperty lookup silently matches nothing and duplicates every
    record. Internal IDs carry no uniqueness requirement, so this sidesteps that;
    it costs one extra pass over the sandbox object (paginated at 100/page).

    Returns (resolved ids, failed count, updated count, created count).
    """
    index = _build_sandbox_index(sandbox, internal_name, cfg.external_id_properties)

    resolved: dict[tuple[str, str], str] = {}
    update_inputs: list[dict[str, Any]] = []
    create_inputs: list[dict[str, Any]] = []
    for row in rows:
        key = _row_key(row, cfg)
        properties = row.get("properties") or {}
        sandbox_id = index.get(key)
        if sandbox_id:
            update_inputs.append({"id": sandbox_id, "properties": properties})
            resolved[key] = sandbox_id
        else:
            create_inputs.append({"properties": properties})

    progress_info(
        progress,
        f"{logical}: matched {len(update_inputs)} of {len(rows)} row(s) against "
        f"{len(index)} indexed sandbox record(s); "
        + ("would create" if dry_run else "creating")
        + f" {len(create_inputs)}",
    )
    if dry_run:
        return resolved, 0, len(update_inputs), len(create_inputs)

    failed = 0
    _, update_errors = sandbox.batch_update(internal_name, update_inputs)
    failed += len(update_errors)
    # A failed update leaves the sandbox record in place, so its id stays valid for
    # associations; only the property values are stale.
    _warn_batch_errors(f"{logical} update", update_errors)

    create_results, create_errors = sandbox.batch_create(internal_name, create_inputs)
    failed += len(create_errors)
    _warn_batch_errors(f"{logical} create", create_errors)
    for rec in create_results:
        rec_id = rec.get("id")
        # Re-derive the key from the created record's own properties using the same
        # preference order the dump used, so a row keyed on the fallback property
        # can't be registered under the preferred one.
        picked = pick_external_id(rec.get("properties") or {}, cfg.external_id_properties)
        if rec_id and picked:
            resolved[picked] = str(rec_id)

    return resolved, failed, len(update_inputs), len(create_results)


def run_load(
    sandbox: HubSpotClient,
    schemas_doc: dict,
    objects: dict[str, ObjectConfig],
    max_lengths: dict[str, int],
    data_dir: Path = DATA_DIR,
    dry_run: bool = False,
    created_before: datetime | None = None,
    only: set[str] | None = None,
) -> dict[str, Any]:
    """Load data/*.json into the sandbox, then create associations.

    `only` (from --only) limits which objects are written. The full `objects` dict is
    still required: associations between a loaded object and one that already exists
    in the sandbox from an earlier run are resolved by reading (never writing) the
    excluded object's external-ID index — see the association phase below.
    """
    started_at = time.monotonic()
    # Keyed by (id_property, external_id): objects can have more than one external-ID
    # property, and the same raw value may identify different records under each.
    ext_to_hs: dict[str, dict[tuple[str, str], str]] = {logical: {} for logical in objects}
    object_summaries: list[dict[str, Any]] = []

    selected = objects if only is None else {k: v for k, v in objects.items() if k in only}
    if only is not None:
        excluded_note = ", ".join(sorted(set(objects) - set(selected))) or "none"
        info(
            f"--only: loading {', '.join(sorted(selected))}; not loading: {excluded_note}"
        )

    object_total = len(selected)
    with make_progress(total=object_total) as progress:
        task_id = None if progress is None else progress.add_task("Loading objects", total=object_total)

        for index, (logical, cfg) in enumerate(selected.items(), start=1):
            object_started_at = time.monotonic()
            obj_schema = schemas_doc["objects"][logical]
            internal_name = obj_schema["sandbox_internal_name"]
            value_maps = obj_schema.get("value_maps", {})
            pipeline_properties = set(cfg.pipeline_properties)
            file_path = data_dir / cfg.file_name
            rows = _read_json(file_path)

            if progress is not None and task_id is not None:
                progress.update(task_id, description=f"Loading {logical} into {internal_name}")

            _inject_record_id_property(rows, cfg)
            stripped_props = _strip_skipped_properties(rows)
            if stripped_props:
                progress_info(
                    progress,
                    f"{logical}: stripped always-skip properties still present in the data "
                    f"file (stale dump): {', '.join(sorted(stripped_props))}",
                )

            # Before any translation or enum work: no point translating rows about to
            # be discarded, and it keeps _create_missing_enum_options from creating
            # options only needed by excluded rows.
            skipped_cutoff = 0
            if created_before is not None:
                rows, skipped_cutoff = _drop_rows_created_after(
                    rows, created_before, cfg.file_name
                )
                progress_info(
                    progress,
                    f"{logical}: skipped {skipped_cutoff} row(s) created on or after "
                    f"{created_before.isoformat()}; {len(rows)} row(s) remain",
                )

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
                _drop_rows_with_unmapped_pipeline_or_stage(
                    rows,
                    sandbox_props,
                    pipeline_properties,
                    obj_schema.get("sandbox_pipeline_values"),
                )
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
                    f"pipeline/stage value"
                )

            created_options = _create_missing_enum_options(
                sandbox,
                logical,
                internal_name,
                rows,
                sandbox_props,
                obj_schema.get("properties", []),
                pipeline_properties,
                dry_run=dry_run,
            )
            created_option_count = sum(len(values) for values in created_options.values())
            for prop_name, created_values in created_options.items():
                preview = ", ".join(created_values[:5])
                extra = "" if len(created_values) <= 5 else f" (+{len(created_values) - 5} more)"
                progress_info(
                    progress,
                    f"{logical}.{prop_name}: "
                    + ("would create" if dry_run else "created")
                    + f" {len(created_values)} missing enum option(s) in sandbox: {preview}{extra}",
                )

            invalid_enum_values = _drop_invalid_enum_values(
                rows, sandbox_props, pipeline_properties
            )
            for prop_name, values in invalid_enum_values.items():
                preview = ", ".join(sorted(values)[:5])
                extra = "" if len(values) <= 5 else f" (+{len(values) - 5} more)"
                warn(
                    f"{logical}.{prop_name}: dropped {len(values)} enum value(s) not allowed "
                    f"in sandbox: {preview}{extra}"
                )

            failed_count = 0
            updated_count = 0
            created_count = 0
            if cfg.match_strategy == MATCH_STRATEGY_INDEX:
                resolved, failed_count, updated_count, created_count = _update_or_create_rows(
                    sandbox, logical, internal_name, rows, cfg, progress, dry_run=dry_run
                )
                if dry_run:
                    # No writes happened, so nothing new has a sandbox id; stand in
                    # the external id so association counts stay meaningful.
                    resolved = {_row_key(row, cfg): str(row["external_id"]) for row in rows}
                ext_to_hs[logical].update(resolved)
            elif dry_run:
                for row in rows:
                    ext_to_hs[logical][_row_key(row, cfg)] = str(row["external_id"])
            else:
                resolved, failed_count = _upsert_rows(
                    sandbox, logical, internal_name, rows, cfg, progress
                )
                ext_to_hs[logical].update(resolved)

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
                    "created_options": created_option_count,
                    "updated_records": updated_count,
                    "created_records": created_count,
                    "failed": failed_count,
                    "skipped_cutoff": skipped_cutoff,
                    "skipped_unmapped_pipeline": skipped_unmapped_pipeline,
                    "elapsed_seconds": time.monotonic() - object_started_at,
                }
            )

    association_started_at = time.monotonic()
    assoc_rows = _read_json(data_dir / "associations.json")

    # With --only, associations are still created between a loaded object and one that
    # already exists in the sandbox from an earlier run: rows touching at least one
    # loaded object are kept, and each referenced-but-not-loaded object's sandbox
    # records are read once (never written) to resolve that side's IDs. Rows touching
    # no loaded object at all are out of this run's scope entirely.
    skipped_unselected = 0
    if only is not None:
        kept_rows = [
            row
            for row in assoc_rows
            if row["from_type"] in selected or row["to_type"] in selected
        ]
        skipped_unselected = len(assoc_rows) - len(kept_rows)
        assoc_rows = kept_rows
        if skipped_unselected:
            info(
                f"associations: {skipped_unselected} row(s) between objects outside "
                f"--only excluded"
            )
        referenced_excluded = sorted(
            {
                logical
                for row in assoc_rows
                for logical in (row["from_type"], row["to_type"])
                if logical in objects and logical not in selected
            }
        )
        for logical in referenced_excluded:
            internal_name = schemas_doc["objects"][logical]["sandbox_internal_name"]
            resolved_index = _build_sandbox_index(
                sandbox, internal_name, objects[logical].external_id_properties
            )
            ext_to_hs[logical].update(resolved_index)
            info(
                f"{logical}: not loaded this run; resolved {len(resolved_index)} existing "
                f"sandbox record(s) by external ID for associations (read-only)"
            )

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
        # Associations dumped before external_id_properties existed carry no
        # *_id_property; those rows were keyed on the object's only such property.
        from_key = (
            str(row.get("from_id_property") or objects[from_type].external_id_properties[0]),
            str(row["from_ext_id"]),
        )
        to_key = (
            str(row.get("to_id_property") or objects[to_type].external_id_properties[0]),
            str(row["to_ext_id"]),
        )
        from_id = ext_to_hs[from_type].get(from_key)
        to_id = ext_to_hs[to_type].get(to_key)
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

    if created_before is not None and skipped:
        info(
            f"associations: {skipped} row(s) skipped because one side was excluded by "
            f"--created-before; a high count here is expected with a cut-off active"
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
            "skipped_unselected": skipped_unselected,
            "failed": failed_associations,
            "elapsed_seconds": time.monotonic() - association_started_at,
        },
        "elapsed_seconds": time.monotonic() - started_at,
    }
    print_load_summary(summary)
    return summary
