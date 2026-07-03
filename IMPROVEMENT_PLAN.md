# Improvement Plan: hubspot-sandbox-refresh

Implementation plan derived from a code review on 2026-07-03. Intended to be executed
by an agent with no prior context on this repo. Read `CLAUDE.md` first — it describes
the architecture, conventions, and gotchas, and its rules apply throughout.

## Ground rules

- **Never run commands against live HubSpot portals.** `dump`, `load`, and `schemas`
  hit real APIs with real tokens; `load` writes to the sandbox. Verify work with unit
  tests and `--help` / import checks only. Do not create or rely on a `.env`.
- **Keep portal-specific data out of committed files** (object labels, property names,
  IDs). Placeholders only in `hubspot-refresh.config.example.toml`. The real
  `hubspot-refresh.config.toml` is gitignored — do not commit it.
- Line numbers below refer to the state of the code at plan time; re-locate by symbol
  name if they have drifted.
- Work in phase order: Phase 1 unblocks testing, Phase 2 adds the tests that protect
  Phases 3–5. Commit per phase (or per task within Phase 3).
- Update `CLAUDE.md` and `README.md` whenever a task changes documented behavior.
  Several tasks below call this out explicitly.

---

## Phase 1 — Make the package importable and failures friendly

### 1.1 Stop loading config at import time

**Problem.** `config.py:88` executes `OBJECTS = load_objects_config()` when the module
is imported. Any import of the package — including `hubspot-sandbox-refresh --help`
and any future test — crashes with a raw traceback if `hubspot-refresh.config.toml`
is absent. This blocks Phase 2 entirely.

**Change.**
- Remove the module-level `OBJECTS` global. Call `load_objects_config()` once inside
  `main()` (`main.py`), after `parse_args()` so `--help` never touches config, and
  pass the resulting `dict[str, ObjectConfig]` down as a parameter.
- Thread `objects` through the call graph: `run_dump(...)` (`dump.py:72`),
  `run_load(...)` (`load.py:147`), `discover_schemas(...)` and `_resolve_object(...)`
  and `_collect_association_types(...)` (`schemas.py`). Every current reference to the
  imported `OBJECTS` becomes a parameter.
- Keep `GLOBAL_SKIP_PROPERTIES` and `CALCULATED_PREFIXES` as module constants — they
  are static, not file-derived.

**Acceptance.**
- `uv run hubspot-sandbox-refresh --help` succeeds with no config file present.
- `python -c "import hubspot_sandbox_refresh.load"` (and every other module) succeeds
  with no config file present.
- Missing config produces the existing readable `RuntimeError` message, surfaced via
  task 1.2 below rather than a traceback.

### 1.2 Catch known errors at the top level

**Problem.** `main()` (`main.py:50`) tracks `exit_code` but never catches
`HubSpotAPIError`, `SchemaDiscoveryError`, or the `RuntimeError`s raised by config
loading and `_require_env`. Users see stack traces instead of the polished UI used
everywhere else.

**Change.** Wrap the body of `main()`'s `try` so that `HubSpotAPIError`,
`SchemaDiscoveryError`, `RuntimeError`, and `FileNotFoundError` are caught, printed
via a new `ui.error(message)` helper (mirror `ui.warn`, red `✖`), and result in
`exit_code = 1`. Let unexpected exception types propagate — a traceback is correct
for genuine bugs. The `finally` block's logging must still run in all cases.

**Acceptance.** Running with a missing env var or missing config prints a single
red error line plus the log-path line — no traceback — and exits 1.

---

## Phase 2 — Tooling and tests

### 2.1 Add dev tooling

**Change.** In `pyproject.toml` add a `[dependency-groups]` dev group: `pytest`,
`ruff`, `mypy`. Add minimal `[tool.ruff]` (line-length 100, target py314) and
`[tool.mypy]` (`strict = false` to start, `check_untyped_defs = true`) sections.
Fix any findings ruff/mypy raise on the existing code as part of this task, keeping
fixes mechanical (unused imports, obvious annotations) — behavioral fixes belong to
Phase 3. Also fix `readme = "PLAN.md"` → `"README.md"` in `[project]`.

**Acceptance.** `uv run ruff check .`, `uv run mypy src/`, and `uv run pytest` all
pass (pytest may report "no tests" until 2.2). Document the three commands in a new
"Development" section of `CLAUDE.md` (it currently states no tooling exists — update
that sentence).

### 2.2 Unit-test the pure mapping logic

**Problem.** The label-matching code is the highest-risk logic in the repo (a wrong
mapping misroutes writes into a portal) and is entirely untested. It is all pure
functions operating on plain dicts, so tests need no HTTP mocking.

**Change.** Create `tests/` with coverage of at least:

- `schemas._build_value_maps`: exact label match; relaxed match (trailing digits
  stripped); ambiguous relaxed match (two sandbox labels collapse to the same relaxed
  key → option lands in `unmapped`); identical prod/sandbox values produce no map
  entry; non-enumeration and sandbox-missing properties are ignored.
- `schemas._relaxed_label_key` / `_normalize_label`: whitespace collapse, case,
  trailing-digit stripping, `None` input.
- `schemas._build_deal_pipeline_maps`: pipeline and stage mapped by label; unmatched
  pipeline produces no entries; same-id pipelines produce no entries.
- `schemas.discover_schemas`' association-mapping block, exercised indirectly or by
  extracting it (see 5.1): direct `(from, to, typeId)` match; fallback
  `(from, to, category, name)` match; missing label raises `SchemaDiscoveryError`
  listing the offending rows.
- `load._translate_row_values`: single value, multi `;` value, unmapped value passed
  through, empty/None left alone, all-parts-empty pops the property.
- `load._drop_invalid_enum_values`: invalid part dropped and reported, valid parts
  kept, property popped when nothing survives.
- `load._drop_overlong_string_values` (renamed in 3.5): truncation counted per
  property; enumeration properties untouched (behavior added in 3.5).
- `dump._sanitize_properties`: global skips, read-only skips, `hs_calculated_`
  prefix skips.
- `config.load_objects_config` via `tmp_path` TOML files: happy path, missing file,
  invalid TOML, missing `kind`, `native` without `native_object_type`, `custom`
  without `custom_label_plural`.
- `hubspot_client.HubSpotClient._chunked`.

Use synthetic labels/properties only (e.g. `"Widget Tier"`, `"region_1"`) — nothing
portal-specific.

**Acceptance.** `uv run pytest` passes; every bullet above has at least one test.

---

## Phase 3 — Correctness fixes

### 3.1 Surface partial batch-upsert failures

**Problem.** HubSpot batch endpoints return **207 Multi-Status** with an `errors`
array (and `numErrors`) when some inputs fail. `HubSpotClient._request` treats 207 as
success and `batch_upsert` (`hubspot_client.py:179-200`) reads only `results`, so
failed records vanish silently — they later surface only as inflated
"skipped missing links" counts in the association phase, with no record IDs or
reasons anywhere.

**Change.**
- In `batch_upsert`, after each chunk, collect `payload.get("errors") or []`. Return
  a structure carrying both results and errors (e.g. change return type to
  `tuple[list[dict], list[dict]]` or a small dataclass) — pick one and update the
  callers.
- Do the same for `batch_create_associations` (`hubspot_client.py:265`), which today
  returns `None` and discards the response entirely.
- In `run_load` (`load.py`): after upserting each object, `warn(...)` with the error
  count and up to 5 error messages (`message` field of each error entry), and add a
  `failed` count to that object's summary row and to `print_load_summary`
  (`ui.py:148`). Same treatment for association creation errors in the association
  summary.
- Log every error entry in full via the verbose logger.

**Acceptance.** Unit test with a fabricated 207-style payload (mock the `_request`
method or feed payloads to the extracted parsing) showing errors propagate to the
summary. Load summary table has a "Failed" column.

### 3.2 Fix `--dry-run` semantics

**Problem.** `--dry-run` is documented ("no writes to sandbox") but implemented
inconsistently: dry-run dump (`dump.py:101-124, 171-193`) skips reading prod and
writes nothing, so the combined `dump+load --dry-run` load phase reads *stale* files
from a previous run — or crashes with `FileNotFoundError` on a fresh checkout while
appearing to be a safe preview.

**Decision (implement this, do not re-litigate).** `--dry-run` means exactly
"no writes to any HubSpot portal". Dump performs no portal writes, so dry-run dump
runs **fully**: reads prod, writes local JSON. All dry-run branches in `run_dump`
are deleted along with its `dry_run` parameter. `run_load` keeps its existing
dry-run behavior (skip upserts and association creates; still allowed to make
read-only sandbox calls such as `list_properties`).

**Change.**
- Remove `dry_run` from `run_dump` and its call sites; delete the dry-run branches.
- In `run_load`, make the missing-file error friendly: if `data/*.json` or
  `data/associations.json` is absent, raise a `RuntimeError` telling the user to run
  `dump` first (caught by 1.2).
- Update the `--dry-run` help text in `parse_args()` (`main.py:42-46`) — it currently
  says "When loading…", which becomes accurate; make it explicit that dump still runs.
- Update `CLAUDE.md` (the `--dry-run` line in Commands) and `README.md` accordingly.

**Acceptance.** Unit test: `run_dump` signature has no `dry_run`. Docs updated.
Behavior against live portals is **not** to be tested by the agent.

### 3.3 Keep the token out of reprs

**Problem.** `HubSpotClient` is a `@dataclass` whose generated `__repr__` includes
`token` (`hubspot_client.py:16-19`). Any stray `repr()` — a traceback formatter, a
debug log — leaks the bearer token.

**Change.** `token: str = field(repr=False)`. Import `field` from `dataclasses`.

**Acceptance.** Unit test: `repr(HubSpotClient(token="secret", portal_label="x"))`
does not contain `"secret"`. (Constructing the client opens no connection —
`httpx.Client` is lazy — but `close()` it in the test anyway.)

### 3.4 Avoid unbounded GET URLs in `list_objects`

**Problem.** `list_objects` (`hubspot_client.py:157-172`) joins every property name
into a single `properties=` query param. Portals with hundreds of properties can
exceed URL length limits (HTTP 414 or silent upstream truncation).

**Change.** In `list_objects`, when the joined property string exceeds a
`MAX_PROPERTIES_QUERY_CHARS = 3000` module constant, switch strategy for that object:

1. Page through `GET /crm/v3/objects/{type}` with **no** `properties` param to
   collect all internal IDs (cheap, unchanged pagination logic).
2. Fetch full records via `POST /crm/v3/objects/{type}/batch/read` in chunks of 100,
   with `{"properties": [...], "inputs": [{"id": ...}, ...]}` in the body (no URL
   limit). Note this is read-by-internal-id — no `idProperty` key, unlike the
   existing `batch_read_by_id_property`.
3. Return the merged record list in the same shape as the GET path.

Log (verbose logger) which strategy was chosen and why. Below the threshold, keep the
current single-pass GET.

**Acceptance.** Unit test with a mocked `_request` proving: short property lists use
the GET path; a long list (e.g. 500 synthetic names) uses the ID-scan + batch-read
path and returns merged records identical in shape.

### 3.5 Make string truncation safe for enumerations, and rename it

**Problem.** `_drop_overlong_string_values` (`load.py:85-109`) (a) truncates rather
than drops — misleading name; (b) applies `max_length` to any property that has one,
so a `;`-joined multi-select enumeration could be sliced mid-value, producing a
corrupt fragment.

**Change.** Rename to `_truncate_overlong_string_values`; update the caller and the
warning text. Skip properties whose sandbox type is `"enumeration"` when building
`max_length_by_prop` — enum validity is `_drop_invalid_enum_values`' job.

**Acceptance.** Unit tests: enumeration property with `max_length` is untouched;
string property is truncated and counted.

### 3.6 Skip deals with unmappable pipeline/dealstage instead of silently defaulting

**Problem.** `CLAUDE.md` claims unmapped pipelines/stages surface as "HubSpot 4xx",
but `pipeline`/`dealstage` are enumeration properties, so after value translation,
`_drop_invalid_enum_values` strips untranslated values and the deal is upserted
**without** a pipeline/stage — HubSpot silently places it in the default pipeline.
That is worse than failing: sandbox data quietly misrepresents prod.

**Decision (implement this).** For the `deal` object only: after value translation
and before enum-dropping, any row whose `pipeline` or `dealstage` value is not valid
in the sandbox (per `sandbox_properties` options) is **skipped entirely** — removed
from the upsert list — with one warning per distinct invalid value and a
`skipped_unmapped_pipeline` count in the object summary row and load summary table.
Skipped deals then naturally show up as skipped association links.

**Change.** Implement in `run_load` (`load.py`), keyed on
`cfg.logical_name == "deal"` is wrong — key on the presence of `pipeline`/`dealstage`
in `sandbox_properties` instead, so it works regardless of the logical name chosen in
config. Update the `CLAUDE.md` bullet ("HubSpot 4xx for unmapped pipelines/stages")
to describe the new skip behavior.

**Acceptance.** Unit test: rows with an untranslatable `dealstage` are excluded from
the upsert payload and counted; rows with valid values pass through.

### 3.7 Honor fractional `Retry-After`

**Problem.** `retry_after.isdigit()` (`hubspot_client.py:90`) rejects values like
`"1.5"`, which HubSpot sends on burst limits, falling back to exponential backoff.

**Change.** Parse with `float()` in a `try/except ValueError`; on success use
`min(value, 30.0)`; on failure keep the exponential fallback. HTTP-date form remains
unsupported (fine).

**Acceptance.** Covered implicitly by 3.1's `_request`-level tests or a small direct
test of the parsing (extract a `_parse_retry_after` helper to make it testable).

---

## Phase 4 — Dead code, duplication, consistency

One commit; all mechanical.

- **4.1** Delete `_validate_association_types` (`schemas.py:231-250`) — never called;
  `discover_schemas` has its own inline validation.
- **4.2** Remove the unused `unknown` parameter from `_translate_row_values`
  (`load.py:25-29`) and the `{}` argument at its call site (`load.py:189`).
- **4.3** Deduplicate property parsing: `load._props_from_live_properties`
  (`load.py:54-75`) is a near-copy of `schemas._props_from_list` (`schemas.py:46-70`).
  Keep the `schemas.py` version (it also captures `read_only`), import it in
  `load.py`, delete the copy.
- **4.4** Move `KNOWN_MAX_LENGTH_BY_PROPERTY` (`load.py:80-82`) into config: it
  hard-codes a property name (`"property_name"`, apparently a placeholder that leaked
  into committed code) in violation of the no-portal-specifics convention. Add an
  optional `[max_lengths]` table to the TOML (`property_name = 50` style), parse it in
  `config.load_objects_config` (return it alongside objects — adjust the return type,
  e.g. a small `AppConfig` dataclass holding both), thread it into `run_load`, and
  document it with a placeholder entry in `hubspot-refresh.config.example.toml`.
  Delete the constant.
- **4.5** Replace the bare `print(f"[schemas] warn: ...")` in
  `_collect_association_types` (`schemas.py:204-206`) with `ui.warn(...)` plus a
  verbose-logger entry, matching the rest of the codebase. Narrow the bare
  `except Exception` to `HubSpotAPIError` while there.
- **4.6** Collapse the four repeated phase blocks in `main()` (`main.py:106-136`)
  with a small helper, e.g.
  `def run_phase(name, title, fn) -> None` that prints the panel, times the call, and
  appends to `phase_timings`. Behavior and output must remain identical.

**Acceptance.** ruff/mypy/pytest still pass; `main --help` unchanged; no references
to deleted symbols remain (grep).

---

## Phase 5 — Operational polish

- **5.1 Schema-cache staleness warning.** `save_schemas` (`schemas.py:342`) stamps
  the doc with `"generated_at": <UTC ISO-8601>` before writing. In `main()`, when
  loading from cache, `warn(...)` if `generated_at` is missing or older than 7 days:
  "schema cache is N days old; run `hubspot-sandbox-refresh schemas` to refresh."
  This directly addresses the top gotcha in `CLAUDE.md` ("Schema cache is sticky") —
  add a sentence there noting the warning. Downstream code must ignore the new key
  (it reads specific keys already, so this is likely free — verify).
- **5.2 Data-dir override.** Add `--data-dir PATH` (default `data`) and
  `--config PATH` (default `hubspot-refresh.config.toml`) options in `parse_args()`,
  threaded through instead of the module-level `DATA_DIR` / `CONFIG_FILE` constants
  (which remain as defaults). Rationale: all paths are CWD-relative today, so running
  from another directory silently creates a fresh `data/` tree. Derive
  `LOGS_DIR`/`SCHEMAS_FILE` from the chosen data dir. Document in README.
- **5.3 `schemas` command output.** `main.py:84` dumps the entire schema JSON to
  stdout after already writing it to disk — noisy for large portals. Print the
  summary tables only, plus the file path; add `--print-json` to opt back in.

**Acceptance.** Unit tests for staleness computation (inject the timestamp — note
tests can freeze time; the tool itself may use `datetime.now(UTC)` freely).
`--help` shows the new flags. Docs updated.

---

## Out of scope (deliberately)

- Concurrency in the HTTP client — sequential is a documented design choice.
- Deleting sandbox records absent from prod — "additive only" is documented behavior.
- Creating schemas/pipelines in the sandbox — documented prerequisite.
- Streaming/memory optimization of `list_objects` — dataset is small by design.

## Definition of done

1. All phases implemented in order; one commit per phase (Phase 3: one per task is
   acceptable).
2. `uv run ruff check .`, `uv run mypy src/`, `uv run pytest` all pass.
3. `uv run hubspot-sandbox-refresh --help` works with no config file and no `.env`.
4. `CLAUDE.md` and `README.md` reflect every behavior change (3.2, 3.6, 5.1–5.3,
   dev tooling from 2.1).
5. No live-portal command was executed at any point.
