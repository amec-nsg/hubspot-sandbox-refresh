# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

Setup and run (Python 3.14 via mise, dependencies via `uv`):

```bash
uv sync                                          # install deps into .venv
cp .env.example .env                             # then fill in HUBSPOT_PROD_TOKEN + HUBSPOT_SANDBOX_TOKEN
cp hubspot-refresh.config.example.toml hubspot-refresh.config.toml  # then fill in object/property config

uv run hubspot-sandbox-refresh                   # full refresh: dump prod -> load sandbox
uv run hubspot-sandbox-refresh dump              # dump only (prod -> data/*.json)
uv run hubspot-sandbox-refresh load              # load only (data/*.json -> sandbox)
uv run hubspot-sandbox-refresh purge             # purge only: archive all sandbox records of configured types
uv run hubspot-sandbox-refresh --purge           # dump -> purge sandbox -> load (exact mirror, not additive)
uv run hubspot-sandbox-refresh --purge --yes     # same, skipping both interactive confirmations
uv run hubspot-sandbox-refresh --purge --allow-production-target  # override the accountType=STANDARD abort
uv run hubspot-sandbox-refresh schemas           # discover + print schema summary, write data/schemas.json
uv run hubspot-sandbox-refresh schemas --print-json  # also print the full schema mapping JSON
uv run hubspot-sandbox-refresh --dry-run         # no writes to any portal; dump still runs fully, load skips upserts/associations
uv run hubspot-sandbox-refresh --created-before 2026-06-01  # load only records created strictly before this UTC instant
uv run hubspot-sandbox-refresh load --only ticket         # limit purge/load to specific objects (repeatable/comma-separated); rejected for dump/schemas
uv run hubspot-sandbox-refresh --data-dir other-dir --config other.toml  # override defaults
```

Equivalent: `uv run python -m hubspot_sandbox_refresh ...`.

### Development

```bash
uv sync --group dev      # install dev tooling (pytest, ruff, mypy)
uv run ruff check .      # lint
uv run mypy src/         # type-check
uv run pytest            # unit tests
```

## Architecture

Two-phase pipeline orchestrated by `main.py` (three with the optional purge), with JSON on disk between phases so a failed load doesn't re-hit prod and runs are diffable:

1. **Dump** (`dump.py`): prod portal -> `data/{deals,companies,properties,management_offices,change_orders}.json` + `data/associations.json`. Each row is `{external_id, id_property, created_at, updated_at, properties}`; `id_property` records which of the object's external-ID properties supplied the key. `created_at` / `updated_at` are the record **envelope's** `createdAt` / `updatedAt` (both list strategies already return them, so no extra requests) — they have to live outside `properties` because `createdate` and `hs_lastmodifieddate` are in `GLOBAL_SKIP_PROPERTIES`, and because load only ever sends `row["properties"]` to the sandbox. `updated_at` is unused today; it's free to carry and avoids a re-dump if a modified-before filter is ever wanted. Records where no candidate external-ID property is set are skipped (count logged).
2. **Purge** (`purge.py`, optional — `--purge` or the `purge` command): archives every sandbox record of the configured object types, so the load produces an exact mirror of the dump instead of a superset. Phase order is deliberately **dump → purge → load**: purging after the dump means a failed dump leaves the sandbox holding the previous run's data rather than nothing. See the purge section below.
3. **Load** (`load.py`): `data/*.json` -> sandbox, matched per `ObjectConfig.match_strategy` (see below). Idempotent. Associations are created after all objects exist, looking up both sides' sandbox IDs by the **`(id_property, external_id)` pair**; rows where either side is missing are skipped with a warning. `--only` (`run_load(..., only=...)`) limits which objects are written; association rows touching one selected side still resolve the excluded side **read-only** via `_build_sandbox_index`, so they wire up against records already in the sandbox, while rows touching no selected side are excluded (`skipped_unselected` in the summary). The dump of a full run is never filtered — a partial dump would rewrite `associations.json` without the cross-type rows — so `--only` is a parse error on `dump`/`schemas`. `--only` names are validated against the config by `config.resolve_only` (unknown names abort). Purge just receives a filtered objects dict.

Schema discovery (`schemas.py`) runs once at startup unless `data/schemas.json` already exists. It produces a single mapping document that downstream phases read; the doc holds, per object:

- `prod_internal_name` / `sandbox_internal_name` — custom object internal names (e.g. `p{portalId}_property`) differ between portals and are resolved by **UI label match** on `labels.plural`. Failing the match aborts with a readable error.
- `properties` — prod property list driving dump (read-only props are stripped on write).
- `sandbox_properties` — used at load time to drop enum values not allowed in sandbox.
- `value_maps` — translations applied at load: enum values mapped by **option label match** (exact, then a relaxed key that strips trailing digits) when prod and sandbox use different internal values; plus, for any object declaring `pipeline_properties`, its pipeline and stage properties mapped by **pipeline/stage label match**.
- `unmapped_value_options` — enum options with no unique sandbox label match; logged as warnings, prod value left in place (HubSpot may reject).
- `sandbox_pipeline_values` / `pipeline_properties` — valid pipeline and stage IDs from the pipelines API (authoritative; the properties API may return those two with empty options), keyed by the object's own pipeline/stage property names.

The doc also contains `association_types`: prod `typeId` -> sandbox `typeId`, matched by `(from_type, to_type, typeId)` and falling back to `(from_type, to_type, category, name)`. Missing labels abort discovery. Object pairs that aren't associable raise per-pair errors during discovery; those go to the verbose log only, with a single count printed per portal (5 objects means 20 ordered pairs, most of them illegal).

Discovery also **asserts every configured external-ID property exists in both portals**, and — for `match_strategy = "upsert"` objects — that it is a unique-value property (`_verify_external_id_properties`). This is the check that catches the silent-duplication failure described under match strategies below. For `external_id_source = "record_id"` objects the property is checked in the **sandbox only** — it deliberately doesn't exist in prod.

### Object model

Objects are loaded from gitignored `hubspot-refresh.config.toml` via `config.load_objects_config()`, called once in `main()` and threaded as an `objects` parameter through `run_dump`, `run_load`, and `discover_schemas` (no module-level global — importing the package doesn't require a config file). `load_objects_config` returns an `AppConfig(objects, max_lengths)`; the optional `[max_lengths]` TOML table covers properties whose max length isn't exposed by the HubSpot schemas API but is still enforced on write. Keep real portal-specific object labels/property names out of committed files; update `hubspot-refresh.config.example.toml` only with placeholders.

Per-object keys beyond `file_name` / `kind` / `native_object_type` / `custom_label_plural`:

- **`external_id_properties`** (`ObjectConfig.external_id_properties`, a tuple) — external-ID properties in **preference order**; the first one set on a record supplies its key (`config.pick_external_id`). TOML accepts either the singular `external_id_property` (normalised to a one-element tuple, so existing config files need no edits) or the plural list, never both.

  The order is a correctness constraint, not a style choice: the chosen key must stay stable for a record's whole life. `change_order` is the case that needs this — one HubSpot object represents two 4empire entities, a Change Order **Request** (*Estimate Pending*) promoted to a Change Order (*Estimate Submitted*), plus records created directly as Change Orders which never have a request ID. A promoted record **keeps** its request ID, so listing `n4empire_change_order_request_id` first means the key never flips; the reverse order would make every promotion create a duplicate.

  Because two logical ID sequences share one object type, `id_map` (dump) and `ext_to_hs` (load) are keyed on the **tuple** `(id_property, external_id)`, and `associations.json` carries `from_id_property` / `to_id_property`. Keying on the bare value would silently collapse request `500` and change order `500` into one record and mis-wire their associations. For single-key objects the property is a constant and nothing changes behaviourally.

- **`pipeline_properties`** — `(pipeline_property, stage_property)`, or empty for objects with no pipeline. Defaults to `("pipeline", "dealstage")` for `native_object_type == "deals"` and `()` otherwise; custom objects use `("hs_pipeline", "hs_pipeline_stage")`. This drives both pipeline discovery and the pipeline/stage exclusions in the enum-handling path — without it `hs_pipeline_stage` is treated as an ordinary enum, so `_create_missing_enum_options` would try to PATCH stage IDs onto the property as options and `_drop_invalid_enum_values` would strip the stage and land the row in the default one.

- **`external_id_source`** — `properties` (default) or `record_id`. `record_id` is for objects with no external-system ID at all (`ticket`): dump keys each row on the prod record's **envelope `id`** (so `skipped_missing_external_id` is always 0), and load writes that ID into the single configured external-ID property via `_inject_record_id_property` — a **sandbox-only** unique-value property (`prod_object_id` for tickets) created by hand in the sandbox portal. Config validation requires exactly one external-ID property in this mode. Everything downstream (upsert matching, idempotency, associations, cutoff, purge) works unchanged; the semantic caveat is that a prod record deleted and re-created gets a new ID and therefore a new sandbox record. This mode exists because the purge-then-blind-create alternative can't wire associations — batch/create responses aren't order-guaranteed, so created sandbox records couldn't be matched back to prod rows without an ID carrier property anyway.

- **`match_strategy`** — how load matches a dumped row to an existing sandbox record:
  - `upsert` (default): `batch/upsert` with `idProperty`, one call per external-ID property in use (`_upsert_rows`). HubSpot only matches on **unique-value** properties here, and fails *silently* otherwise — the lookup returns nothing and every run creates a fresh duplicate, with no error in the load summary. Hence the discovery-time assertion.
  - `index`: `_update_or_create_rows` reads every sandbox record's external-ID properties once (`_build_sandbox_index`), then `batch/update`s matches by HubSpot internal ID and `batch/create`s the rest. Internal IDs have no uniqueness requirement, so this works with non-unique ID properties; it costs one extra paginated read and scales like the upsert path. `change_order` uses it because neither of its ID properties has `hasUniqueValue` set. Created records are re-keyed from the returned properties using the same preference order the dump used, so a row keyed on the fallback property can't be registered under the preferred one.

`GLOBAL_SKIP_PROPERTIES` in `config.py` is the always-strip-on-write list (`hs_object_id`, `createdate`, `hs_lastmodifieddate`, `hubspot_owner_id`, the owner-derived `hs_owning_teams` and `hs_all_assigned_business_unit_ids`, and the engagement-referencing `hs_pinned_engagement_id`). It is applied both at dump time (`_sanitize_properties`) and again at load time (`_strip_skipped_properties`), so skip-list changes take effect on existing data files without a re-dump. Anything with prefix `hs_calculated_` is also stripped. Properties marked `modificationMetadata.readOnlyValue=true` in the schema are stripped per-object.

### Purge and write-target safety (`purge.py`)

`run_purge(sandbox, schemas_doc, objects, *, dry_run, confirm)` resolves each object's `sandbox_internal_name`, lists **every** record (`list_object_ids`, `archived=false`) and archives them in chunks of 100. All object types are listed **before** anything is archived, so `confirm` can show real counts and a listing failure aborts with the sandbox untouched. Archiving removes a record's associations, so object order carries no constraint. Reporting mirrors dump/load: `make_progress`, a `progress_success` line per object (this is the trail showing how far a run that dies mid-purge got — re-running is safe), and `print_purge_summary` with `Object | Target | Found | Archived | Time`.

Scope is the configured object types only — unconfigured types (contacts, notes, engagements, ...) are never listed. Within those types every record goes, not just ones carrying an external ID: the sandbox mirrors a dev database, so nothing hand-made is worth preserving.

HubSpot's `batch/archive` is a **soft** delete (recycle bin, ~90 days). Archived records do **not** reserve their unique external-ID values — verified against the sandbox portal 2026-07-29 — which is what makes purge-then-load work at all. If a refresh ever starts failing wholesale with conflict errors on upsert, suspect that behaviour having changed.

The safety guards live in this module rather than `main.py` so they're testable and so the load path shares them:

- `assert_write_target_allowed(client, *, allow_production_target, dry_run)` reads `get_account_info()` and raises unless `accountType != "STANDARD"`. Called by `main()` for **every command except `dump`** (dump only reads prod and writes local JSON), before schema discovery, so a swapped `HUBSPOT_SANDBOX_TOKEN` fails in one request rather than after a full load. `--dry-run` passes with a warning; `--allow-production-target` is the explicit override. Needs the `oauth` scope on the sandbox token.
- `confirm_automation_disabled(account, *, assume_yes, reader)` asks "Are the sync automation workflows turned off? [y/N]" and **raises** on anything but `y`/`yes`. Record creation in the portal fires the workflows that sync records to 4empire; a refresh creates thousands at once, which exhausts the HubSpot rate limit and floods 4empire's API. Turning them off is a manual HubSpot-UI step this tool can neither perform nor verify, so the prompt is a reminder with teeth, not a check. Called by `main()` once, right after `assert_write_target_allowed` — for every command except `dump`, before schema discovery and (on a full run) before the dump, so it lands while the operator is still at the keyboard. Skipped entirely under `--dry-run` (no records created, no workflows fired); `--yes` skips the prompt.
- `remind_automation_reenable(account)` prints the closing "turn them back on" panel. `main()` records the account in `automation_account` when the confirmation passes and prints the reminder from the `finally` block — last on stdout, and **not** conditional on `exit_code`, because a run that died part-way left the workflows off just the same. Leaving them off is a silent failure mode (no error; records simply stop reaching 4empire), which is why the reminder is unconditional rather than tucked into the success path.
- `confirm_purge(account, counts, *, assume_yes, reader)` prints portal id, account type and per-object counts, then requires the operator to type the portal id exactly. It **raises** to abort (the caller lets it propagate, so no archive call is reached). `--yes` skips the prompt; a non-TTY stdin without `--yes` aborts rather than hanging. `reader` exists for tests.
- `--purge` is rejected at `parse_args` time for the `dump` and `schemas` commands — neither writes to the sandbox, so it can only be a mistake.

### HubSpot client (`hubspot_client.py`)

One `HubSpotClient` instance per portal, wrapping `httpx.Client`. Sequential (no concurrency by design — batch endpoints keep volume low). Handles:

- Bearer-token auth (kept out of `repr()`), JSON content type.
- Retry loop on 429/5xx and transport errors with exponential backoff capped at 30s, honoring `Retry-After` (integer or fractional seconds, via `_parse_retry_after`). Max 6 retries.
- Pagination for `list_objects` (`paging.next.after`). If the joined `properties` list would exceed `MAX_PROPERTIES_QUERY_CHARS` (3000), it switches to an ID-scan (`GET` with no `properties`) followed by `POST .../batch/read` in chunks of 100, to avoid oversized/truncated query strings.
- Chunked batch ops (size 100): `batch_upsert`, `batch_create`, and `batch_update` return `(results, errors)` and `batch_create_associations` returns `errors`, so 207 multi-status partial failures surface to the caller (and the load summary) instead of vanishing; also `batch_read_by_id_property`, `batch_read_associations` (with per-`from` paging continuation), and `batch_archive` (204 with an empty body, which `_request` returns as `{}`).
- `list_object_ids(object_type)` — paginated ID-only scan, shared by the oversized-properties read strategy and by purge.
- `get_account_info()` — `GET /account-info/v3/details`; `portalId` (int) and `accountType` (`STANDARD` / `SANDBOX` / `DEVELOPER_TEST`) are the fields the write-target guard uses. Requires the `oauth` scope.

### Logging and UI

`logging_utils.py` tees stdout/stderr to `data/logs/run-{UTC-timestamp}.log` for every invocation and logs every HTTP request/response (method, path, status, byte count, attempt). The path is printed at startup.

`ui.py` (Rich) provides phase panels, progress bars (only when `stderr.is_terminal`), and summary tables. Output goes to stdout; live progress goes to stderr so logs stay clean.

## Important conventions and gotchas

- **Schema cache is sticky.** `data/schemas.json` is reused on every run. Adding an object to the config is the one case handled automatically — `main()` rediscovers when the cache has no mapping for a configured object, rather than dying on a `KeyError`. Otherwise, if sandbox schema/labels/pipelines change, delete the file or run `... schemas` to refresh — stale caches will misroute writes or fail upserts. Every write stamps a `generated_at` timestamp; on load, a warning is printed if the cache is missing that stamp or older than `STALE_SCHEMA_CACHE_DAYS` (7 days) — it's only a warning, not a block.
- **Label-matching is the cross-portal bridge.** Custom object names, enum option values, pipelines, and pipeline stages are all resolved by UI label match between portals. When labels diverge, the load surfaces it: a hard fail for unmapped association labels, and for an object's pipeline/stage properties specifically — a **skip**: any row whose pipeline or stage value isn't valid in the sandbox is excluded from the upsert entirely (rather than silently landing in HubSpot's default pipeline), counted as `skipped_unmapped_pipeline` in the load summary.
- **Missing enum options are auto-created in sandbox.** Before dropping invalid enum values, `_create_missing_enum_options` in `load.py` PATCHes the sandbox property (`update_property`) to add options for values present in the data but absent from the sandbox — same internal value as prod, prod option label when one exists (so no `value_map` entry is needed). It GETs the live property first and merges (PATCH `options` replaces the full list; this also makes it idempotent against a stale schema cache), mutates the in-memory `sandbox_properties` so `_drop_invalid_enum_values` accepts the new values, and reports counts as `created_options` ("New Options" in the summary). Exclusions: the object's own `pipeline_properties` (pipelines and their stages must pre-exist) and properties with `modificationMetadata.readOnlyOptions=true` — those fall through to the old drop-with-warning path. Requires `crm.schemas.*.write` scopes on the sandbox token. Dry-run skips the API calls but simulates the option additions so row counts match a real run.
- **`--created-before` filters at load, never at dump.** `parse_cutoff` (`config.py`) resolves the value to a tz-aware UTC datetime — bare date, ISO with offset, or ISO without offset (assumed UTC); anything else raises with the accepted formats. `_drop_rows_created_after` (`load.py`) runs per object right after `_strip_skipped_properties` and **before** translation/enum work, so no effort is spent on rows about to be discarded and `_create_missing_enum_options` doesn't create options only excluded rows need. Comparison is **strictly less than**. Keeping the filter at load leaves `data/*.json` a full prod snapshot, so several cut-offs can be re-loaded from one dump. Rows with a missing or malformed `created_at` **raise** (with a re-dump message) rather than being silently kept or dropped — a silent all-or-nothing filter is the worst failure here; with no cut-off requested, timestamp-less rows load normally, so pre-existing data files still work. Counted per object as `skipped_cutoff` ("Skipped Cutoff" in the load summary). Associations need no special handling: a row whose other side was excluded already falls into the existing "either side missing → skip" path, so `associations.skipped` is expected to be high when a cut-off is active (a note says so in the output). Server-side filtering via the search API was deliberately deferred — it caps at 10k results per query and is rate-limited harder than the list endpoints; revisit when any single object approaches 10k, at which point the dump path needs a rolling filter regardless.
- **A cut-off gives records that *existed* then, with *current* values.** The API exposes current property values only, so there's no way to reconstruct as-of-cutoff state; a `--modified-before` flag was rejected for the same reason (it would exclude whole records rather than post-cutoff edits).
- **Owners are intentionally dropped on write** — user IDs don't map between portals; records land un-owned in sandbox.
- **Additive unless purged.** A plain run never deletes: records deleted in prod stay in the sandbox. `--purge` (or the `purge` command) is the opt-in that makes the sandbox an exact mirror — never implicit, guarded by the account-type check and a typed-portal-id confirmation. Archived prod records (`archived=true`) are still never pulled by dump.
- **Custom object schemas, pipelines, stages, and custom association labels must already exist in the sandbox** — this tool does not create schemas.
- **Adding new properties to skip** — drop them into `GLOBAL_SKIP_PROPERTIES` in `config.py`; this is the documented escape hatch when HubSpot rejects a specific field on write.
- **Paths are CWD-relative by default** (`data/`, `hubspot-refresh.config.toml`) — override with `--data-dir` / `--config` if running from another directory.
