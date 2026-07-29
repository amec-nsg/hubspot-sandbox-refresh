# hubspot-sandbox-refresh

A Python CLI that copies configured HubSpot CRM objects from a production portal into a sandbox portal, so the sandbox has useful deal-centric data for testing. Re-runnable and idempotent via HubSpot's upsert-by-external-id.

During schema discovery it also builds mapping data for:
- custom object internal names between portals
- association type IDs between portals
- enumeration property values with matching labels
- deal pipelines and deal stages with matching labels

See [`PLAN.md`](./PLAN.md) for design rationale.

## How it works

Two phases, with JSON on disk between them:

1. **Dump** — reads from prod, writes `data/*.json`. Safe to inspect or diff.
2. **Load** — reads `data/`, upserts into sandbox by external ID, then creates associations.

## Prerequisites

- **Python 3.14** (managed via `mise` in this repo) and [`uv`](https://docs.astral.sh/uv/).
- Two HubSpot **private-app** tokens:
  - `HUBSPOT_PROD_TOKEN` — scopes: `crm.objects.{deals,companies,custom}.read`, `crm.schemas.{deals,companies,custom}.read`
  - `HUBSPOT_SANDBOX_TOKEN` — same as prod, plus the `.write` equivalents
- A local `hubspot-refresh.config.toml` defining which objects to copy and their external-ID properties.
- The sandbox portal must already have:
  - Any configured custom object schemas. Matching internal names are discovered at runtime; the configured UI plural label is what connects the two portals.
  - Matching external-ID properties on every configured object.
  - Matching property definitions for any fields you expect to load.
  - Association labels used by prod.
- For best results, enum option labels and deal pipeline/stage labels should match between prod and sandbox. The app will translate differing internal values/IDs when it can find an unambiguous label match.

## Setup

```bash
uv sync
cp .env.example .env
cp hubspot-refresh.config.example.toml hubspot-refresh.config.toml
# then edit .env and fill in both tokens
# and edit hubspot-refresh.config.toml for your HubSpot objects/properties
```

## Usage

```bash
# full refresh: dump prod -> data/, then load data/ -> sandbox
uv run hubspot-sandbox-refresh

# dump only (no writes to sandbox)
uv run hubspot-sandbox-refresh dump

# load only, reusing a prior data/ directory
uv run hubspot-sandbox-refresh load

# discover and print custom-object schema mapping between the two portals
uv run hubspot-sandbox-refresh schemas
uv run hubspot-sandbox-refresh schemas --print-json   # also print the full mapping JSON

# --dry-run means no writes to any HubSpot portal. Dump never writes to a portal anyway
# (it only reads prod and writes local JSON), so it always runs fully regardless of this
# flag. Load skips upserts and association creates and prints what would change instead.
uv run hubspot-sandbox-refresh --dry-run
uv run hubspot-sandbox-refresh load --dry-run

# override the default data/ directory and config file path (useful if not running from
# the repo root, or to keep multiple portal configs side by side)
uv run hubspot-sandbox-refresh --data-dir /path/to/data --config /path/to/config.toml
```

You can also invoke the module directly: `uv run python -m hubspot_sandbox_refresh ...`.

Every run also writes a timestamped verbose log to `data/logs/` and prints the exact path at startup.
Interactive terminal runs also show richer output: colored phase panels, progress bars/spinners, compact summary tables, schema summaries, and per-phase timing summaries.

## What lands on disk

After a successful dump, `data/` contains:

```
data/
  schemas.json               # internal-name, association-type, enum-value, and pipeline/stage mappings
  deals.json
  companies.json
  properties.json
  management_offices.json
  associations.json          # cross-object links, keyed by external ID
  logs/
    run-*.log                # verbose per-run logs
```

Everything in `data/` is gitignored. The real `hubspot-refresh.config.toml` is also gitignored because it may contain portal-specific object and property names.

## Development

```bash
uv sync --group dev   # install pytest, ruff, mypy
uv run ruff check .
uv run mypy src/
uv run pytest
```

## Caveats

- **Owners** (`hubspot_owner_id`) are dropped on write — user IDs don't map between portals. Records land un-owned in sandbox.
- **Pipelines and deal stages** are translated by matching labels when possible. If a prod pipeline/stage has no matching sandbox label, that row is skipped entirely rather than loaded into HubSpot's default pipeline — align labels before running load if you don't want rows skipped. Skipped counts show up as "Skipped Pipeline" in the load summary.
- **Enumeration values** are also translated by matching option labels when possible. When a value used in the data has no matching option in the sandbox at all, the load creates the missing option on the sandbox property before upserting (same internal value as prod, prod option label when one exists). Created counts show up as "New Options" in the load summary. Exceptions: `pipeline`/`dealstage` (see above) and properties whose options are read-only in HubSpot — those values are dropped with a warning as before. Requires the sandbox token to have the property **write** scopes (e.g. `crm.schemas.deals.write`, `crm.schemas.companies.write`, and the custom-object schema scope).
- **Association labels** (custom ones) must also exist in sandbox. The `schemas` command surfaces the full mapping; missing labels fail during schema discovery with a readable error.
- **Archived records** in prod are not pulled (`archived=false`).
- Records in prod without an external ID are skipped — the log line at end of each dump prints the skipped count.
- First cut is **additive only**: records deleted from prod are not removed from sandbox.

## Troubleshooting

- `Missing required environment variable: HUBSPOT_*_TOKEN` — `.env` wasn't loaded or the token field is blank.
- `Missing local config file: hubspot-refresh.config.toml` — copy `hubspot-refresh.config.example.toml` and fill it in.
- Load fails on a pipeline / dealstage / enum property — re-run `uv run hubspot-sandbox-refresh schemas` and confirm the labels/options match closely enough to build a mapping; otherwise align the sandbox config or add the property to `GLOBAL_SKIP_PROPERTIES` in `src/hubspot_sandbox_refresh/config.py`.
- Load-only mode requires existing `data/*.json` files from a prior dump.
- Stale schema cache — delete `data/schemas.json` or refresh it with `uv run hubspot-sandbox-refresh schemas` and re-run. A warning is printed automatically if the cached file is missing its timestamp or is more than 7 days old (this is a warning, not a hard stop).
- Upsert rejects a value on a property length limit not reported by HubSpot's schema API — add it to the optional `[max_lengths]` table in `hubspot-refresh.config.toml`.
