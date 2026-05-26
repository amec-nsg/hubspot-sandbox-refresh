# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

Setup and run (Python 3.14 via mise, dependencies via `uv`):

```bash
uv sync                                          # install deps into .venv
cp .env.example .env                             # then fill in HUBSPOT_PROD_TOKEN + HUBSPOT_SANDBOX_TOKEN

uv run hubspot-sandbox-refresh                   # full refresh: dump prod -> load sandbox
uv run hubspot-sandbox-refresh dump              # dump only (prod -> data/*.json)
uv run hubspot-sandbox-refresh load              # load only (data/*.json -> sandbox)
uv run hubspot-sandbox-refresh schemas           # discover + print schema mapping, write data/schemas.json
uv run hubspot-sandbox-refresh --dry-run         # any of the above with no writes to sandbox
```

Equivalent: `uv run python -m hubspot_sandbox_refresh ...`.

There is no test suite, lint config, or type-checker configured in this repo.

## Architecture

Two-phase pipeline orchestrated by `main.py`, with JSON on disk between phases so a failed load doesn't re-hit prod and runs are diffable:

1. **Dump** (`dump.py`): prod portal -> `data/{deals,companies,properties,management_offices}.json` + `data/associations.json`. Records without an external ID are skipped (count logged).
2. **Load** (`load.py`): `data/*.json` -> sandbox via `batch/upsert` with `idProperty=<external_id>`. Idempotent. Associations are created after all objects exist, looking up both sides' sandbox IDs by external ID; rows where either side is missing are skipped with a warning.

Schema discovery (`schemas.py`) runs once at startup unless `data/schemas.json` already exists. It produces a single mapping document that downstream phases read; the doc holds, per object:

- `prod_internal_name` / `sandbox_internal_name` — custom object internal names (e.g. `p{portalId}_property`) differ between portals and are resolved by **UI label match** on `labels.plural`. Failing the match aborts with a readable error.
- `properties` — prod property list driving dump (read-only props are stripped on write).
- `sandbox_properties` — used at load time to drop enum values not allowed in sandbox.
- `value_maps` — translations applied at load: enum values mapped by **option label match** (exact, then a relaxed key that strips trailing digits) when prod and sandbox use different internal values; plus, for deals, `pipeline` and `dealstage` mapped by **pipeline/stage label match**.
- `unmapped_value_options` — enum options with no unique sandbox label match; logged as warnings, prod value left in place (HubSpot may reject).

The doc also contains `association_types`: prod `typeId` -> sandbox `typeId`, matched by `(from_type, to_type, typeId)` and falling back to `(from_type, to_type, category, name)`. Missing labels abort discovery.

### Object model

Four objects, registered in `config.py:OBJECTS`. Each has an external-ID property used as the upsert key:

| logical | kind | external ID |
|---|---|---|
| deal | native (`deals`) | `n4empire_project_id` |
| company | native (`companies`) | `n4empire_company_id` |
| property | custom (label `Properties`) | `uid_4empire_property_id` |
| management_office | custom (label `Management Offices`) | `n4empire_office_id` |

`GLOBAL_SKIP_PROPERTIES` in `config.py` is the always-strip-on-write list (`hs_object_id`, `createdate`, `hs_lastmodifieddate`, `hubspot_owner_id`). Anything with prefix `hs_calculated_` is also stripped. Properties marked `modificationMetadata.readOnlyValue=true` in the schema are stripped per-object.

### HubSpot client (`hubspot_client.py`)

One `HubSpotClient` instance per portal, wrapping `httpx.Client`. Sequential (no concurrency by design — batch endpoints keep volume low). Handles:

- Bearer-token auth, JSON content type.
- Retry loop on 429/5xx and transport errors with exponential backoff capped at 30s, honoring `Retry-After` when numeric. Max 6 retries.
- Pagination for `list_objects` (`paging.next.after`).
- Chunked batch ops (size 100): `batch_upsert`, `batch_read_by_id_property`, `batch_read_associations` (with per-`from` paging continuation), `batch_create_associations`.

### Logging and UI

`logging_utils.py` tees stdout/stderr to `data/logs/run-{UTC-timestamp}.log` for every invocation and logs every HTTP request/response (method, path, status, byte count, attempt). The path is printed at startup.

`ui.py` (Rich) provides phase panels, progress bars (only when `stderr.is_terminal`), and summary tables. Output goes to stdout; live progress goes to stderr so logs stay clean.

## Important conventions and gotchas

- **Schema cache is sticky.** `data/schemas.json` is reused on every run. If sandbox schema/labels/pipelines change, delete the file or run `... schemas` to refresh — stale caches will misroute writes or fail upserts.
- **Label-matching is the cross-portal bridge.** Custom object names, enum option values, deal pipelines, and deal stages are all resolved by UI label match between portals. When labels diverge, the load surfaces it (warning for enums, hard fail for unmapped association labels, HubSpot 4xx for unmapped pipelines/stages).
- **Owners are intentionally dropped on write** — user IDs don't map between portals; records land un-owned in sandbox.
- **Additive only.** Records deleted in prod are not removed from sandbox. Archived prod records (`archived=true`) are not pulled.
- **Custom object schemas, pipelines, stages, and custom association labels must already exist in the sandbox** — this tool does not create schemas.
- **Adding new properties to skip** — drop them into `GLOBAL_SKIP_PROPERTIES` in `config.py`; this is the documented escape hatch when HubSpot rejects a specific field on write.
