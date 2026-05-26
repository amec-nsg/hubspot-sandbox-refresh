# HubSpot Sandbox Refresh — Implementation Plan

## Goal

A Python CLI utility that copies CRM data (deals, companies, and the custom objects Property and Management Office) from a production HubSpot portal into a sandbox portal, so the sandbox has useful deal-centric data for testing. Re-runnable; idempotent via HubSpot's upsert-by-external-id.

## Object model

| Object              | Type           | External ID property   |
|---------------------|----------------|------------------------|
| Deal (a.k.a. Project) | Native         | `n4empire_project_id`  |
| Company             | Native         | `n4empire_company_id`  |
| Property            | Custom object  | `uid_4empire_property_id` |
| Management Office   | Custom object  | `n4empire_office_id`   |

Custom object internal names (e.g. `p{portalId}_property`) are not known up front — they will be discovered at runtime via `/crm/v3/schemas` and cached to `data/schemas.json`. The UI names are `Properties` and `Management Offices`.

## Associations to sync

All pairs among {deal, company, property, management_office} that exist in prod will be pulled. We won't hardcode the matrix — we'll read the schemas' `associations` block and follow every label present. Contacts are intentionally excluded (sandbox already syncs those).

## Architecture

Two phases, persisted to disk between them:

1. **Dump** — read from prod, write `data/*.json`. Fully reproducible; safe to inspect.
2. **Load** — read from `data/`, write to sandbox. Idempotent (upsert by external ID). Associations applied after all objects exist.

This split means a failed load doesn't require re-hitting prod, and we can diff JSON across runs.

## Directory layout

```
hubspot-sandbox-refresh/
  pyproject.toml          # uv-managed
  .env.example            # HUBSPOT_PROD_TOKEN, HUBSPOT_SANDBOX_TOKEN
  .gitignore              # .env, data/, .venv
  src/hubspot_sandbox_refresh/
    __init__.py
    __main__.py           # python -m hubspot_sandbox_refresh
    config.py             # object type registry, external ID map, property allowlist
    hubspot_client.py     # auth, pagination, batch ops, retries
    schemas.py            # discover custom object internal names + association labels
    dump.py               # prod -> data/{type}.json + data/associations.json
    load.py               # data/ -> sandbox (objects then associations)
    main.py               # orchestration: dump -> load
  data/                   # gitignored; created at runtime
    schemas.json
    deals.json
    companies.json
    properties.json
    management_offices.json
    associations.json
```

## Module responsibilities

### `config.py`
Single source of truth for the four object types. Each entry: logical name, native-or-custom, external-ID property name, properties-to-skip allowlist (read-only / calculated fields that HubSpot rejects on write — e.g. `hs_object_id`, `createdate`, `hs_lastmodifieddate`, and anything with `hs_calculated_` prefix).

### `hubspot_client.py`
Thin wrapper over `httpx.Client`, one instance per portal. Responsibilities:
- Bearer token auth from env.
- `list_objects(type, properties)` — paginator over `/crm/v3/objects/{type}` with `?properties=` and `?limit=100`, handling `paging.next.after`.
- `batch_upsert(type, records, id_property)` — `POST /crm/v3/objects/{type}/batch/upsert` with `idProperty` set to the external ID field. Chunks of 100.
- `batch_read_associations(from_type, to_type, ids)` — `POST /crm/v4/associations/{fromType}/{toType}/batch/read`.
- `batch_create_associations(from_type, to_type, pairs)` — `POST /crm/v4/associations/{fromType}/{toType}/batch/create` with association-type IDs (labels).
- Retry with exponential backoff on 429 and 5xx, honoring `Retry-After` when present.
- Rate limit awareness: private apps are ~100 req/sec, 10 concurrent. We'll stay sequential in v1 — simpler and fast enough for batch endpoints.

### `schemas.py`
- `GET /crm/v3/schemas` on the prod portal, filter for custom objects named `Properties` and `Management Offices` (UI label match on `labels.plural` or `name`).
- Persist `{object_type: {prod_internal_name, sandbox_internal_name, association_labels: [...]}}` to `data/schemas.json`.
- Sandbox custom objects must already exist with matching schemas — the script will fail fast if they don't, with a clear message telling the user to copy the schema manually. (Schema copy is a separate, rare operation; not in scope for v1.)

### `dump.py`
For each object type in config:
1. Resolve the internal name (native or via `schemas.json`).
2. List all records, requesting the full property set (pass `properties=` built from schema's `properties[]`). Write to `data/{type}.json`.
3. For each (fromType, toType) pair present in the schema's associations, batch-read associations in chunks of 100, collecting `(from_ext_id, to_ext_id, association_type_id)` tuples — translated via the in-memory HubSpot-id → external-id map built from step 2. Write everything to `data/associations.json`.

Output format for objects:
```json
[
  {"external_id": "...", "properties": {...prod properties minus skip list...}}
]
```

Output format for associations:
```json
[
  {"from_type": "deal", "from_ext_id": "...", "to_type": "company", "to_ext_id": "...", "type_id": 1}
]
```

### `load.py`
Phase A — objects (any order; associations handled after):
1. Resolve sandbox internal names from `schemas.json` (discovered on sandbox too, since `p{portalId}_*` differs between portals).
2. For each object type, batch-upsert in chunks of 100 using `idProperty=<external_id>`. Collect sandbox object IDs by external ID.

Phase B — associations:
1. Look up both sides' sandbox IDs by external ID.
2. Skip any rows where either side is missing (log as warning).
3. Batch-create associations in chunks of 100. HubSpot is idempotent on association create when the same `typeId` already links the pair, so re-runs are safe.

### `main.py`
```
python -m hubspot_sandbox_refresh              # dump + load
python -m hubspot_sandbox_refresh dump         # dump only
python -m hubspot_sandbox_refresh load         # load only (from existing data/)
python -m hubspot_sandbox_refresh schemas      # print discovered schemas and exit
```

Uses `argparse`. Reads `.env` via `python-dotenv` if present, else plain env vars.

## Auth

Two private-app tokens:
- `HUBSPOT_PROD_TOKEN` — scopes: `crm.objects.{deals,companies,custom}.read`, `crm.schemas.{deals,companies,custom}.read`.
- `HUBSPOT_SANDBOX_TOKEN` — same scopes plus the `.write` equivalents.

`.env.example` committed; `.env` gitignored. Loaded via `python-dotenv` with env-var fallback so CI/automation can skip the file.

## Edge cases + known gotchas

1. **Read-only properties** — anything in the schema with `modificationMetadata.readOnlyValue = true` is stripped before write. Computed/enum-score properties fall here.
2. **Pipelines and deal stages** — referenced by internal ID in `properties.pipeline` and `properties.dealstage`. Must match between portals. If sandbox has different pipeline IDs, upsert will fail with a clear error; we surface it and suggest aligning pipelines as a prerequisite.
3. **Owner IDs** (`hubspot_owner_id`) — user IDs differ between portals. Strategy for v1: drop the owner property on write (add it to the skip list). Can be revisited later with an email-based owner mapping.
4. **Association labels** — custom association labels must exist in the sandbox. We read label IDs from prod schemas and verify they exist in sandbox schemas on load start; fail fast with a readable list if not.
5. **Rate limits** — retry on 429 with `Retry-After`. Batch endpoints keep volume low.
6. **External ID collisions / missing** — records without an external ID in prod are skipped with a warning (we can't upsert them without the key). Log count at end.
7. **Data volume** — for very large portals we may want streaming JSON. v1 assumes the dataset fits in memory; if it doesn't, we switch to JSON lines per file.
8. **Archived records** — list endpoint by default excludes archived; we leave it that way (`archived=false`). Prevents resurrecting deleted data in sandbox.

## Dependencies

- `httpx` — HTTP client, sync.
- `python-dotenv` — `.env` loader.

Retry/backoff is implemented directly in `hubspot_client.py` (manual `Retry-After`-aware loop), so no `tenacity` dependency is needed.

Python 3.14 (from mise). Managed with `uv`.

## Out of scope (v1)

- Copying schemas themselves (assume sandbox already has matching custom objects + pipelines).
- Owner mapping.
- Incremental / `hs_lastmodifieddate`-filtered sync.
- Contacts, tickets, notes, tasks, quotes, line items.
- Parallelism. Keep it sequential until it's measurably too slow.
- Deleting sandbox records that no longer exist in prod. First cut is additive only.

## Open questions to revisit after first run

- Do we need to scrub any PII before landing in sandbox? (email addresses on deals, for instance.)
- Do owners need mapping, or is "no owner" good enough for test data?
- How large is the dataset — is streaming needed?
