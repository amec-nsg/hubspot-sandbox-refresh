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
uv run hubspot-sandbox-refresh schemas           # discover + print schema summary, write data/schemas.json
uv run hubspot-sandbox-refresh schemas --print-json  # also print the full schema mapping JSON
uv run hubspot-sandbox-refresh --dry-run         # no writes to any portal; dump still runs fully, load skips upserts/associations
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

Objects are loaded from gitignored `hubspot-refresh.config.toml` via `config.load_objects_config()`, called once in `main()` and threaded as an `objects` parameter through `run_dump`, `run_load`, and `discover_schemas` (no module-level global — importing the package doesn't require a config file). `load_objects_config` returns an `AppConfig(objects, max_lengths)`; the optional `[max_lengths]` TOML table covers properties whose max length isn't exposed by the HubSpot schemas API but is still enforced on write. Each configured object has an external-ID property used as the upsert key. Keep real portal-specific object labels/property names out of committed files; update `hubspot-refresh.config.example.toml` only with placeholders.

`GLOBAL_SKIP_PROPERTIES` in `config.py` is the always-strip-on-write list (`hs_object_id`, `createdate`, `hs_lastmodifieddate`, `hubspot_owner_id`). Anything with prefix `hs_calculated_` is also stripped. Properties marked `modificationMetadata.readOnlyValue=true` in the schema are stripped per-object.

### HubSpot client (`hubspot_client.py`)

One `HubSpotClient` instance per portal, wrapping `httpx.Client`. Sequential (no concurrency by design — batch endpoints keep volume low). Handles:

- Bearer-token auth (kept out of `repr()`), JSON content type.
- Retry loop on 429/5xx and transport errors with exponential backoff capped at 30s, honoring `Retry-After` (integer or fractional seconds, via `_parse_retry_after`). Max 6 retries.
- Pagination for `list_objects` (`paging.next.after`). If the joined `properties` list would exceed `MAX_PROPERTIES_QUERY_CHARS` (3000), it switches to an ID-scan (`GET` with no `properties`) followed by `POST .../batch/read` in chunks of 100, to avoid oversized/truncated query strings.
- Chunked batch ops (size 100): `batch_upsert` returns `(results, errors)` and `batch_create_associations` returns `errors`, so 207 multi-status partial failures surface to the caller (and the load summary) instead of vanishing; also `batch_read_by_id_property`, `batch_read_associations` (with per-`from` paging continuation).

### Logging and UI

`logging_utils.py` tees stdout/stderr to `data/logs/run-{UTC-timestamp}.log` for every invocation and logs every HTTP request/response (method, path, status, byte count, attempt). The path is printed at startup.

`ui.py` (Rich) provides phase panels, progress bars (only when `stderr.is_terminal`), and summary tables. Output goes to stdout; live progress goes to stderr so logs stay clean.

## Important conventions and gotchas

- **Schema cache is sticky.** `data/schemas.json` is reused on every run. If sandbox schema/labels/pipelines change, delete the file or run `... schemas` to refresh — stale caches will misroute writes or fail upserts. Every write stamps a `generated_at` timestamp; on load, a warning is printed if the cache is missing that stamp or older than `STALE_SCHEMA_CACHE_DAYS` (7 days) — it's only a warning, not a block.
- **Label-matching is the cross-portal bridge.** Custom object names, enum option values, deal pipelines, and deal stages are all resolved by UI label match between portals. When labels diverge, the load surfaces it: a warning for ordinary enums (prod value dropped, record still loads), a hard fail for unmapped association labels, and for `pipeline`/`dealstage` specifically — a **skip**: any row whose pipeline or stage value isn't valid in the sandbox is excluded from the upsert entirely (rather than silently landing in HubSpot's default pipeline), counted as `skipped_unmapped_pipeline` in the load summary.
- **Owners are intentionally dropped on write** — user IDs don't map between portals; records land un-owned in sandbox.
- **Additive only.** Records deleted in prod are not removed from sandbox. Archived prod records (`archived=true`) are not pulled.
- **Custom object schemas, pipelines, stages, and custom association labels must already exist in the sandbox** — this tool does not create schemas.
- **Adding new properties to skip** — drop them into `GLOBAL_SKIP_PROPERTIES` in `config.py`; this is the documented escape hatch when HubSpot rejects a specific field on write.
- **Paths are CWD-relative by default** (`data/`, `hubspot-refresh.config.toml`) — override with `--data-dir` / `--config` if running from another directory.
