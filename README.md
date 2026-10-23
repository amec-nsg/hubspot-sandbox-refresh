# hubspot-sandbox-refresh

A Python CLI that copies configured HubSpot CRM objects from a production portal into a sandbox portal, so the sandbox has useful deal-centric data for testing. Re-runnable and idempotent: records are matched to their sandbox counterpart by external ID on every run.

During schema discovery it also builds mapping data for:
- custom object internal names between portals
- association type IDs between portals
- enumeration property values with matching labels
- pipelines and pipeline stages with matching labels, for any object that has them

See [`PLAN.md`](./PLAN.md) for design rationale.

## How it works

Two phases, with JSON on disk between them:

1. **Dump** — reads from prod, writes `data/*.json`. Safe to inspect or diff.
2. **Load** — reads `data/`, upserts into sandbox by external ID, then creates associations.

An optional third phase sits between them: **purge** (`--purge`) archives every existing
sandbox record of the configured object types, so the load produces an exact mirror of the
dump rather than a superset. It is never implicit — see [Full refresh](#full-refresh---purge).

## Prerequisites

- **Python 3.14** (managed via `mise` in this repo) and [`uv`](https://docs.astral.sh/uv/).
- Two HubSpot **private-app** tokens:
  - `HUBSPOT_PROD_TOKEN` — scopes: `crm.objects.{deals,companies,tickets,custom}.read`, `crm.schemas.{deals,companies,tickets,custom}.read` (cover every configured object type)
  - `HUBSPOT_SANDBOX_TOKEN` — same as prod, plus the `.write` equivalents, plus `oauth`
    (used to read the target portal's id and account type for the production-target guard)
- Per account, a local `hubspot-refresh.config.toml` defining which objects to copy and their external-ID properties (see [Accounts](#accounts)).
- The sandbox portal must already have:
  - Any configured custom object schemas. Matching internal names are discovered at runtime; the configured UI plural label is what connects the two portals.
  - Matching external-ID properties on every configured object (for
    `external_id_source = "record_id"` objects, the ID-carrier property exists in the
    sandbox only — see below).
  - Matching property definitions for any fields you expect to load.
  - Association labels used by prod.
- For best results, enum option labels and pipeline/stage labels should match between prod and sandbox. The app will translate differing internal values/IDs when it can find an unambiguous label match.

## Setup

```bash
uv sync
mkdir -p accounts/<name>/data
cp .env.example accounts/<name>/.env
cp hubspot-refresh.config.example.toml accounts/<name>/hubspot-refresh.config.toml
# then edit accounts/<name>/.env and fill in both tokens
# and edit accounts/<name>/hubspot-refresh.config.toml for your HubSpot objects/properties
```

### Accounts

Each account — one prod portal and the sandbox it refreshes — lives in its own directory
under `accounts/`, so tokens, config, and the schema cache never cross between them:

```
accounts/
  empire/
    .env                          # HUBSPOT_PROD_TOKEN / HUBSPOT_SANDBOX_TOKEN for this account
    hubspot-refresh.config.toml   # this account's objects and external-ID properties
    data/                         # this account's schema cache, dumps, and logs
  genius/
    ...
```

Pick an account in one of two ways:

```bash
# from the repo root
uv run hubspot-sandbox-refresh --account empire load

# or from inside the account directory, with no flags (uv finds the project from here)
cd accounts/empire
uv run hubspot-sandbox-refresh load
```

`--account` requires `accounts/<name>/.env` to exist, and its tokens **override** any
`HUBSPOT_*_TOKEN` already exported in your shell, so a token left over from another
account can't leak into the run. When you `cd` in instead, the `.env` is found by
searching up from the current directory, and exported variables still win over it —
unset them before switching accounts that way. `--account` can't be combined with
`--data-dir` or `--config`: mixing one account's config with another's data directory
would reuse the wrong schema cache.

There is no config or `.env` at the repo root, so a run from the root without
`--account` stops with "Missing local config file" rather than guessing an account.

Everything under `accounts/*/` (`.env`, config, `data/`) is gitignored.

## Object config

Each `[objects.<logical_name>]` table in `hubspot-refresh.config.toml` takes:

| Key | Meaning |
| --- | --- |
| `file_name` | Where dump writes the object's rows under `data/`. |
| `kind` | `native` or `custom`. Native needs `native_object_type`; custom needs `custom_label_plural` (the UI plural label, which is how the two portals' internal names are matched). |
| `external_id_property` | The external-system ID property used to match a prod record to its sandbox counterpart. |
| `external_id_properties` | The same thing, as an ordered list, for objects whose records carry one of several IDs. Mutually exclusive with the singular key. |
| `pipeline_properties` | `[pipeline_property, stage_property]`. Defaults to `["pipeline", "dealstage"]` for deals and to none for everything else; custom objects with a pipeline use `["hs_pipeline", "hs_pipeline_stage"]`. |
| `match_strategy` | `upsert` (default) or `index`. See below. |
| `external_id_source` | `properties` (default) or `record_id`. See below. |

### Objects with no external ID (`external_id_source = "record_id"`)

Some objects (tickets here) have no ID in the external system at all. Setting
`external_id_source = "record_id"` keys each record on the **prod record's own HubSpot
ID** instead of a property value: dump takes it from the record envelope (so no records
are skipped), and load writes it into the property named by `external_id_property` —
a **sandbox-only** property you create once in the sandbox portal (single-line text,
"unique value" enabled; it does not need to exist in prod, and schema discovery only
checks the sandbox for it).

Everything downstream behaves exactly like a normal object: upsert matching, re-run
idempotency, associations, `--created-before`, and purge all work unchanged. The one
semantic difference: prod record IDs identify the *HubSpot record*, not the external
entity, so a ticket deleted and re-created in prod becomes a new sandbox record (the
old one lingers until a `--purge`, same as any prod-deleted record).

### Multiple external-ID properties

One HubSpot object can stand for more than one entity in the external system. In this
repo's portal, a Change Order record in the *Estimate Pending* stage is a Change Order
**Request** externally; it is promoted to a Change Order when it reaches *Estimate
Submitted*, and records can also be created directly as Change Orders — so some records
carry a request ID, some a change-order ID, and promoted ones carry both.

`external_id_properties` handles this. **Order is preference order, and it matters:**
the first property that is set on a record supplies its key, so list the property that
is set at creation and never cleared first. Getting this backwards makes the key flip
when a record is promoted, and the next run creates a second sandbox record instead of
updating the first.

Each dumped row records which property supplied its key (`id_property`), and
`associations.json` carries `from_id_property` / `to_id_property`. Everything is matched
on the pair, never the bare value, so a request `500` and a change order `500` stay two
distinct records.

### Match strategies

- **`upsert`** (default) — `POST batch/upsert` with `idProperty=<external id property>`,
  one call per property in use. HubSpot only matches on **unique-value** properties here
  and gives no error when the property isn't unique: the lookup simply finds nothing and
  every run creates a fresh duplicate. Schema discovery therefore aborts if any
  external-ID property is missing or non-unique in either portal.
- **`index`** — reads every sandbox record's external-ID properties once, builds an
  in-memory `{(id_property, value) -> sandbox id}` index, then `batch/update`s the
  matches and `batch/create`s the rest. Internal IDs carry no uniqueness requirement,
  so this works with non-unique ID properties, at the cost of one extra paginated read
  of the object. It scales the same way as `upsert` (~1 call per 100 records).

## Usage

The examples below omit the account; add `--account <name>` from the repo root, or run
them from inside `accounts/<name>/`. Paths like `data/` are relative to the account.

```bash
# full refresh: dump prod -> data/, then load data/ -> sandbox
uv run hubspot-sandbox-refresh

# dump only (no writes to sandbox)
uv run hubspot-sandbox-refresh dump

# load only, reusing a prior data/ directory
uv run hubspot-sandbox-refresh load

# full refresh: dump, then wipe the sandbox, then load (asks for confirmation)
uv run hubspot-sandbox-refresh --purge
uv run hubspot-sandbox-refresh --purge --yes          # unattended: skip both prompts

# purge only — archive every sandbox record of the configured object types
uv run hubspot-sandbox-refresh purge
uv run hubspot-sandbox-refresh purge --dry-run        # count what would go, archive nothing

# discover and print custom-object schema mapping between the two portals
uv run hubspot-sandbox-refresh schemas
uv run hubspot-sandbox-refresh schemas --print-json   # also print the full mapping JSON

# --dry-run means no writes to any HubSpot portal. Dump never writes to a portal anyway
# (it only reads prod and writes local JSON), so it always runs fully regardless of this
# flag. Load skips upserts and association creates and prints what would change instead.
uv run hubspot-sandbox-refresh --dry-run
uv run hubspot-sandbox-refresh load --dry-run

# load only the records that existed at a cut-off (see below)
uv run hubspot-sandbox-refresh --created-before 2026-06-01
uv run hubspot-sandbox-refresh load --created-before 2026-06-01 --dry-run

# limit purge/load to specific objects (repeat the flag or comma-separate). The dump of
# a full run stays complete, so associations to objects outside --only still resolve
# against the sandbox records that already exist there. Not valid with dump/schemas.
uv run hubspot-sandbox-refresh load --only ticket
uv run hubspot-sandbox-refresh --only ticket,deal --dry-run
uv run hubspot-sandbox-refresh purge --only ticket

# run against one account's directory (see Accounts above)
uv run hubspot-sandbox-refresh --account genius schemas

# or point at an arbitrary data directory and config file instead (not with --account)
uv run hubspot-sandbox-refresh --data-dir /path/to/data --config /path/to/config.toml
```

### Partial runs (`--only`)

`--only <logical_name>` limits **purge and load** to the named objects; dumps always
cover every configured object (a partial dump would rewrite `associations.json` with
only the selected objects' pairs, silently losing the cross-type rows a later load
needs — hence `--only` is rejected on the `dump` and `schemas` commands).

Associations still work across the boundary: rows linking a loaded object to one
outside `--only` are resolved by reading (never writing) the excluded object's
sandbox records by external ID, so a `load --only ticket` wires ticket→deal
associations to the deals already in the sandbox from an earlier run. Rows whose other
side isn't in the sandbox yet are skipped with a warning as usual, and rows touching
no selected object at all are excluded (counted as `skipped_unselected`). Unknown
names abort rather than being ignored.

You can also invoke the module directly: `uv run python -m hubspot_sandbox_refresh ...`.

### Before you run: turn off the sync automation workflows

Creating a record in HubSpot fires the workflows that sync it to 4empire. A refresh creates
them by the thousand, which exhausts the HubSpot rate limit and floods the 4empire API with
calls it was never meant to take in one burst. **Turn off the sync automation workflows in
the HubSpot UI before any run that writes, and turn them back on afterwards.**

This tool cannot switch them off or check whether they are off, so instead every command
that writes to the portal (`load`, `purge`, the full run) asks you to confirm it:

```
Are the sync automation workflows turned off? [y/N]:
```

Anything other than `y`/`yes` aborts before the first write. `--yes` skips the prompt (you
still have to have done it) and is required to run unattended — without a TTY and without
`--yes` the run aborts. `--dry-run` never asks, because it creates no records and so fires
no workflows. The `dump` and `schemas` commands never ask either: neither writes.

Any run that asked the question closes with the other half of it:

```
╭─ Reminder ─────────────────────────────────────────────────╮
│ Turn the sync automation workflows back on in portal 12345 │
╰────────────────────────────────────────────────────────────╯
```

It is the last thing printed, and it prints whether the run succeeded or failed — a run
that died half way through still left the workflows off. A sandbox left with its sync
automation dead fails silently: nothing errors, records just stop reaching 4empire until
somebody notices.

### Full refresh (`--purge`)

Without a purge the sandbox only ever grows: records deleted in prod stay behind, so over
time the sandbox becomes a superset of prod rather than a mirror of it. `--purge` archives
every existing sandbox record of the configured object types first, so the load leaves
exactly the dumped record set behind.

- **Scope is the configured object types only.** Unconfigured types (contacts, notes,
  engagements, ...) are never listed, let alone archived. Within those types **every** record goes, not just
  ones carrying an external ID — the sandbox is synced from a dev database, so there is
  nothing hand-made worth keeping.
- **Soft delete.** HubSpot's `batch/archive` moves records to the recycle bin (~90 days),
  it does not destroy them. Archived records do not reserve their unique external-ID
  values, so the reload right afterwards matches nothing and creates everything fresh
  (verified against the sandbox portal, 2026-07-29). If a refresh ever starts failing
  wholesale with conflict errors on upsert, suspect that behaviour having changed.
- **Phase order is dump → purge → load.** Purging after the dump means a dump that fails
  leaves the sandbox holding the previous run's data instead of nothing.
- **Associations need no ordering.** Archiving a record removes its associations.
- **Idempotent.** A run that dies mid-purge can simply be re-run; the per-object
  completion lines show how far it got.
- Sizing: roughly one list call and one archive call per 100 records per object type,
  sequential — a couple of minutes for ~8k deals.

Safety guards, since a swapped `HUBSPOT_SANDBOX_TOKEN` would otherwise let this loose on a
production portal:

1. **Never implicit.** A bare `hubspot-sandbox-refresh` run never purges. You need
   `--purge`, or the standalone `purge` command.
2. **Account-type guard.** Every command that can write to the sandbox (`load`, `purge`,
   the full run) first reads the target portal's `accountType` and aborts if it is
   `STANDARD` — a real production account. `--allow-production-target` overrides it;
   `--dry-run` passes with a warning, since it writes nothing.
3. **Typed confirmation.** The purge prints the resolved portal id, account type, and
   per-object record counts, then requires you to type the portal id exactly. `--yes`
   skips the prompt; without a TTY and without `--yes` the run aborts before archiving.
4. **`--dry-run` archives nothing** but still lists and counts, so the summary shows
   exactly what would go.

Counts show up in a purge summary table (`Object | Target | Found | Archived | Time`).

### Creation cut-off (`--created-before`)

Loads only records created **strictly before** the given instant. The use case is a dev
database that refreshes from prod on its own schedule: without a cut-off the sandbox ends
up holding records the dev database has never seen.

- Accepted values: a bare date (`2026-06-01`), or an ISO 8601 datetime with an offset
  (`2026-06-01T12:00:00+02:00`, `...Z`) or without one (assumed UTC). The resolved UTC
  instant is echoed in the startup panel and the run log.
- **Strictly less-than**, so `--created-before 2026-06-01` excludes everything created on
  June 1 — off-by-one-day is the easy mistake here.
- **Filtered at load, not at dump.** `data/*.json` stays a complete prod snapshot, so you
  can re-load at several cut-offs from one dump without re-reading prod.
- You get the records that **existed** at the cut-off, with their **current** field
  values. A deal created in March and edited last week loads with last week's values —
  HubSpot's API exposes current property values, not historical state. For the purpose
  above (don't load records the dev database doesn't know about) that is the right
  semantic; it is not a point-in-time restore.
- Requires a dump taken after this feature existed — the filter reads the `created_at`
  field the dump now writes on each row. A cut-off against an older data file aborts with
  a re-dump message rather than filtering out everything or nothing.
- Association rows whose other side was excluded are skipped, so a high
  `skipped=` count on the associations line is expected with a cut-off active.

Per-object exclusion counts show up as "Skipped Cutoff" in the load summary.

Every run also writes a timestamped verbose log to `data/logs/` and prints the exact path at startup.
Interactive terminal runs also show richer output: colored phase panels, progress bars/spinners, compact summary tables, schema summaries, and per-phase timing summaries.

## What lands on disk

After a successful dump, the account's `data/` (e.g. `accounts/empire/data/`) contains:

```
data/
  schemas.json               # internal-name, association-type, enum-value, and pipeline/stage mappings
  deals.json                 # [{external_id, id_property, created_at, updated_at, properties}, ...]
  companies.json
  properties.json
  management_offices.json
  change_orders.json
  associations.json          # cross-object links, keyed by (id_property, external_id) on both sides
  logs/
    run-*.log                # verbose per-run logs
```

Everything in `data/` is gitignored. The real `hubspot-refresh.config.toml` and `.env` are also gitignored because they hold tokens and portal-specific object and property names.

## Development

```bash
uv sync --group dev   # install pytest, ruff, mypy
uv run ruff check .
uv run mypy src/
uv run pytest
```

## Caveats

- **Owners** (`hubspot_owner_id`) are dropped on write — user IDs don't map between portals. Records land un-owned in sandbox.
- **Pipelines and stages** are translated by matching labels when possible. If a prod pipeline/stage has no matching sandbox label, that row is skipped entirely rather than loaded into HubSpot's default pipeline — align labels before running load if you don't want rows skipped. Skipped counts show up as "Skipped Pipeline" in the load summary.
- **Enumeration values** are also translated by matching option labels when possible. When a value used in the data has no matching option in the sandbox at all, the load creates the missing option on the sandbox property before upserting (same internal value as prod, prod option label when one exists). Created counts show up as "New Options" in the load summary. Exceptions: the object's own pipeline/stage properties (see above) and properties whose options are read-only in HubSpot — those values are dropped with a warning as before. Requires the sandbox token to have the property **write** scopes (e.g. `crm.schemas.deals.write`, `crm.schemas.companies.write`, and the custom-object schema scope).
- **Association labels** (custom ones) must also exist in sandbox. The `schemas` command surfaces the full mapping; missing labels fail during schema discovery with a readable error.
- **`--created-before` filters by creation date only** — records that existed at the
  cut-off load with their current field values, not their values as of the cut-off. See
  [Creation cut-off](#creation-cut-off---created-before).
- **Archived records** in prod are not pulled (`archived=false`).
- Records in prod without an external ID are skipped — the log line at end of each dump prints the skipped count.
- **Additive unless you purge.** A plain run never deletes anything: records deleted from
  prod stay in the sandbox. `--purge` is the way to get an exact mirror — see
  [Full refresh](#full-refresh---purge).

## Troubleshooting

- `Missing required environment variable: HUBSPOT_*_TOKEN` — no `.env` was loaded or the token field is blank.
- `unknown account '<name>' ...; available: ...` — no `accounts/<name>/` directory; the error lists the ones that exist.
- `account '<name>' has no accounts/<name>/.env` — create it from `.env.example`.
- `Missing local config file: hubspot-refresh.config.toml` — you ran from the repo root without `--account` (use `--account <name>` or `cd accounts/<name>`), or the account directory has no config yet: copy `hubspot-refresh.config.example.toml` into it and fill it in.
- `External-ID property problems: ... is not a unique-value property` — HubSpot's `batch/upsert` only matches on unique-value properties and fails silently otherwise, creating a duplicate of every record on each run. Either recreate the property with `hasUniqueValue` set (it can only be set at creation time), or give that object `match_strategy = "index"`.
- `schema cache has no mapping for <object>` — you added an object to the config; the cache is rediscovered automatically, no action needed.
- Load fails on a pipeline / stage / enum property — re-run `uv run hubspot-sandbox-refresh schemas` and confirm the labels/options match closely enough to build a mapping; otherwise align the sandbox config or add the property to `GLOBAL_SKIP_PROPERTIES` in `src/hubspot_sandbox_refresh/config.py`.
- Load-only mode requires existing `data/*.json` files from a prior dump.
- `Refusing to write: target portal ... is a production account` — the sandbox token points
  at a `STANDARD` portal. Check `HUBSPOT_SANDBOX_TOKEN`; override with
  `--allow-production-target` only if that really is intended.
- `Could not read portalId/accountType from /account-info/v3/details` — the sandbox token
  is missing the `oauth` scope, so the production-target guard can't run.
- `Purge needs an interactive confirmation but stdin is not a TTY` — add `--yes` for
  unattended runs.
- `Aborted: turn off the sync automation workflows in HubSpot, then re-run` — you answered
  anything other than `y`/`yes` at the reminder prompt. See
  [Before you run](#before-you-run-turn-off-the-sync-automation-workflows). Nothing was
  written.
- `This run needs an interactive confirmation that the sync automation workflows are turned
  off, but stdin is not a TTY` — same prompt, unattended run; add `--yes` once the
  workflows are actually off.
- `--purge cannot be combined with the 'dump' command` — dump and schemas never write to the
  sandbox; use the `purge` command or put `--purge` on a load or full run.
- `<file>.json has no created_at field — it predates cut-off support` — the data file was
  dumped before row timestamps were written. Re-run `dump`, or drop `--created-before`.
- `Could not parse cut-off '...'` — see the accepted formats under
  [Creation cut-off](#creation-cut-off---created-before).
- Stale schema cache — delete `data/schemas.json` or refresh it with `uv run hubspot-sandbox-refresh schemas` and re-run. A warning is printed automatically if the cached file is missing its timestamp or is more than 7 days old (this is a warning, not a hard stop).
- Upsert rejects a value on a property length limit not reported by HubSpot's schema API — add it to the optional `[max_lengths]` table in `hubspot-refresh.config.toml`.
