# hubspot-sandbox-refresh

A Python CLI that copies deals, companies, and the custom objects **Properties** and **Management Offices** from a production HubSpot portal into a sandbox portal, so the sandbox has useful deal-centric data for testing. Re-runnable and idempotent via HubSpot's upsert-by-external-id.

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
- The sandbox portal must already have:
  - Custom object schemas for **Properties** and **Management Offices** (matching internal names are discovered at runtime; the UI-label match is what connects the two portals).
  - Matching external-ID properties on every object: `n4empire_project_id`, `n4empire_company_id`, `uid_4empire_property_id` (for the Properties custom object), `n4empire_office_id`.
  - Matching property definitions for any fields you expect to load.
  - Association labels used by prod.
- For best results, enum option labels and deal pipeline/stage labels should match between prod and sandbox. The app will translate differing internal values/IDs when it can find an unambiguous label match.

## Setup

```bash
uv sync
cp .env.example .env
# then edit .env and fill in both tokens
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

# show what would happen without touching either portal's writes
uv run hubspot-sandbox-refresh --dry-run
uv run hubspot-sandbox-refresh dump --dry-run
uv run hubspot-sandbox-refresh load --dry-run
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

Everything in `data/` is gitignored.

## Caveats

- **Owners** (`hubspot_owner_id`) are dropped on write — user IDs don't map between portals. Records land un-owned in sandbox.
- **Pipelines and deal stages** are translated by matching labels when possible. If a prod pipeline/stage has no matching sandbox label, HubSpot will reject the upsert; align labels before running load.
- **Enumeration values** are also translated by matching option labels when possible. If a prod option has no unique sandbox label match, the app leaves the original value in place and warns during load; HubSpot may then reject that record.
- **Association labels** (custom ones) must also exist in sandbox. The `schemas` command surfaces the full mapping; missing labels fail during schema discovery with a readable error.
- **Archived records** in prod are not pulled (`archived=false`).
- Records in prod without an external ID are skipped — the log line at end of each dump prints the skipped count.
- First cut is **additive only**: records deleted from prod are not removed from sandbox.

## Troubleshooting

- `Missing required environment variable: HUBSPOT_*_TOKEN` — `.env` wasn't loaded or the token field is blank.
- Load fails on a pipeline / dealstage / enum property — re-run `uv run hubspot-sandbox-refresh schemas` and confirm the labels/options match closely enough to build a mapping; otherwise align the sandbox config or add the property to `GLOBAL_SKIP_PROPERTIES` in `src/hubspot_sandbox_refresh/config.py`.
- Load-only mode requires existing `data/*.json` files from a prior dump.
- Stale schema cache — delete `data/schemas.json` or refresh it with `uv run hubspot-sandbox-refresh schemas` and re-run.
