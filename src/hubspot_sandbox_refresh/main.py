from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

from dotenv import find_dotenv, load_dotenv

from hubspot_sandbox_refresh.config import (
    ACCOUNTS_DIR,
    CONFIG_FILE,
    CUTOFF_FORMAT_HELP,
    DATA_DIR,
    AccountPaths,
    load_objects_config,
    resolve_account,
    parse_cutoff,
    resolve_only,
)
from hubspot_sandbox_refresh.dump import run_dump
from hubspot_sandbox_refresh.hubspot_client import HubSpotClient
from hubspot_sandbox_refresh.load import make_rule_removal_prompt, run_load
from hubspot_sandbox_refresh.logging_utils import get_verbose_logger, setup_run_logging
from hubspot_sandbox_refresh.purge import (
    ALLOW_PRODUCTION_FLAG,
    AccountInfo,
    assert_write_target_allowed,
    confirm_automation_disabled,
    confirm_purge,
    remind_automation_reenable,
    run_purge,
)
from hubspot_sandbox_refresh.schemas import (
    STALE_SCHEMA_CACHE_DAYS,
    discover_schemas,
    load_schemas,
    save_schemas,
    schema_cache_is_stale,
)
from hubspot_sandbox_refresh.ui import (
    error,
    format_duration,
    info,
    print_phase_panel,
    print_schema_summary,
    print_timing_summary,
    success,
    warn,
)


def run_phase(
    phase_timings: list[tuple[str, float]],
    title: str,
    message: str,
    name: str,
    fn: Callable[[], Any],
) -> Any:
    print_phase_panel(title, message, style="green")
    phase_started_at = time.monotonic()
    result = fn()
    phase_timings.append((name, time.monotonic() - phase_started_at))
    return result


def _require_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="HubSpot sandbox refresh utility")
    parser.add_argument(
        "command",
        nargs="?",
        choices=["dump", "load", "purge", "schemas"],
        help="Action to run (default: dump+load)",
    )
    parser.add_argument(
        "--purge",
        action="store_true",
        help=(
            "Archive every sandbox record of the configured object types before "
            "loading, so the sandbox mirrors the dump instead of accumulating records "
            "that no longer exist in prod. Never implicit; requires confirmation "
            "(or --yes)."
        ),
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help=(
            "Skip the interactive confirmations (the automation-workflow reminder and "
            "the typed portal id for --purge). Required to run unattended."
        ),
    )
    parser.add_argument(
        ALLOW_PRODUCTION_FLAG,
        action="store_true",
        help=(
            "Permit writes when the target portal reports accountType=STANDARD "
            "(a production account). Off by default: this is the guard against a "
            "swapped HUBSPOT_SANDBOX_TOKEN."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Do not write to any HubSpot portal. Dump still runs fully (it never writes "
            "to a portal); load skips upserts and association creates and prints what "
            "would change."
        ),
    )
    parser.add_argument(
        "--account",
        metavar="NAME",
        help=(
            f"Run against {ACCOUNTS_DIR}/NAME/: its {CONFIG_FILE}, {DATA_DIR}/ and .env "
            "(whose tokens override any already in the environment). Cannot be "
            "combined with --data-dir or --config."
        ),
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        help=f"Directory for schema cache, dumped JSON, and logs (default: {DATA_DIR})",
    )
    parser.add_argument(
        "--config",
        type=Path,
        help=f"Path to the object config TOML file (default: {CONFIG_FILE})",
    )
    parser.add_argument(
        "--created-before",
        metavar="DATE",
        help=(
            "Load only records created strictly before this instant, so the sandbox "
            "matches a dev database refreshed from prod at that point. "
            + CUTOFF_FORMAT_HELP
            + ". A bare date therefore excludes the whole of that date. Affects load "
            "only; dump always writes a complete prod snapshot, and requires a dump "
            "taken after cut-off support was added (rows need created_at)."
        ),
    )
    parser.add_argument(
        "--only",
        action="append",
        metavar="OBJECT",
        help=(
            "Limit purge and load to these configured objects (logical names; repeat "
            "the flag or comma-separate). The dump of a full run still covers every "
            "object — associations to objects outside --only are resolved by reading "
            "the sandbox records that already exist there. Not valid with the `dump` "
            "or `schemas` commands."
        ),
    )
    parser.add_argument(
        "--print-json",
        action="store_true",
        help="With the `schemas` command, also print the full schema mapping JSON to stdout",
    )
    args = parser.parse_args(argv)
    args.account_paths = None
    if args.account is not None:
        if args.data_dir is not None or args.config is not None:
            # Merging would let one account's config run against another's data dir
            # (and its schema cache) — refuse rather than pick a winner.
            parser.error("--account cannot be combined with --data-dir or --config")
        try:
            args.account_paths = resolve_account(args.account)
        except ValueError as exc:
            parser.error(str(exc))
        args.data_dir = args.account_paths.data_dir
        args.config = args.account_paths.config
    else:
        args.data_dir = args.data_dir if args.data_dir is not None else DATA_DIR
        args.config = args.config if args.config is not None else CONFIG_FILE
    if args.purge and args.command in {"dump", "schemas"}:
        # Neither command writes to the sandbox, so --purge here can only be a mistake
        # — and it is not the kind of mistake to resolve by guessing.
        parser.error(
            f"--purge cannot be combined with the `{args.command}` command; use the "
            f"`purge` command, or `--purge` on a load or full run"
        )
    if args.only and args.command in {"dump", "schemas"}:
        # A partial dump would overwrite associations.json with only the selected
        # objects' pairs, silently losing the cross-type rows a later load needs;
        # schema discovery always needs every object. Dumps stay complete.
        parser.error(
            f"--only cannot be combined with the `{args.command}` command; it applies "
            f"to purge and load (the dump always covers every configured object)"
        )
    return args


def main() -> int:
    started_at = time.monotonic()
    args = parse_args()
    data_dir: Path = args.data_dir
    logs_dir = data_dir / "logs"
    schemas_file = data_dir / "schemas.json"

    log_path = setup_run_logging(logs_dir, sys.argv)
    logger = get_verbose_logger()

    account_paths: AccountPaths | None = args.account_paths
    if account_paths is not None:
        # override=True: a token exported earlier for another account must not win
        # over the account that was explicitly asked for.
        load_dotenv(account_paths.env_file, override=True)
    else:
        # Search from the CWD, not this file, so running inside accounts/<name>/ picks
        # up that account's .env.
        load_dotenv(find_dotenv(usecwd=True))

    prod: HubSpotClient | None = None
    sandbox: HubSpotClient | None = None
    exit_code = 1
    phase_timings: list[tuple[str, float]] = []
    # Set once the operator has told us the sync automation workflows are off; drives the
    # turn-them-back-on reminder on the way out, however the run ends.
    automation_account: AccountInfo | None = None

    try:
        # Before anything else, so a typo'd cut-off fails on its own message rather
        # than behind a missing-config or missing-token error.
        created_before = (
            parse_cutoff(args.created_before) if args.created_before else None
        )
        app_config = load_objects_config(args.config)
        objects = app_config.objects
        only = resolve_only(objects, args.only)
        cutoff_note = (
            "" if created_before is None else f" created_before={created_before.isoformat()}"
        )
        purge_requested = args.purge or args.command == "purge"
        purge_note = " purge=True" if purge_requested else ""
        only_note = "" if only is None else f" only={','.join(sorted(only))}"
        account_note = "" if account_paths is None else f"account={account_paths.name} "
        print_phase_panel(
            "HubSpot sandbox refresh",
            f"{account_note}command={args.command or 'dump+load'} dry_run={args.dry_run}{purge_note}"
            f"{only_note}{cutoff_note} log={log_path}",
        )
        if only is not None and args.command is None:
            info(
                "--only limits the purge and load phases; the dump still covers every "
                "configured object so associations.json stays complete"
            )
        if created_before is not None and args.command in {"dump", "schemas", "purge"}:
            warn(
                f"--created-before applies to load only; it has no effect on the "
                f"`{args.command}` command"
            )

        prod = HubSpotClient(token=_require_env("HUBSPOT_PROD_TOKEN"), portal_label="prod")
        sandbox = HubSpotClient(
            token=_require_env("HUBSPOT_SANDBOX_TOKEN"),
            portal_label="sandbox",
        )

        if args.command == "schemas":
            phase_started_at = time.monotonic()
            info("Discovering schema mappings")
            doc = discover_schemas(prod, sandbox, objects)
            save_schemas(doc, schemas_file)
            elapsed = time.monotonic() - phase_started_at
            phase_timings.append(("schemas", elapsed))
            success(f"Wrote schema cache to {schemas_file} in {format_duration(elapsed)}")
            print_schema_summary(doc, source="live", elapsed_seconds=elapsed)
            if args.print_json:
                print(json.dumps(doc, indent=2, sort_keys=True))
            print_timing_summary(phase_timings, time.monotonic() - started_at)
            exit_code = 0
            return exit_code

        # Every remaining command can write to the sandbox portal, so resolve the target
        # and refuse a production account before spending time on schema discovery.
        # `dump` reads prod and writes local JSON only, so it is exempt.
        account: AccountInfo | None = None
        if args.command != "dump":
            account = assert_write_target_allowed(
                sandbox,
                allow_production_target=args.allow_production_target,
                dry_run=args.dry_run,
            )
            info(
                f"Sandbox target: portal {account.portal_id} "
                f"(accountType={account.account_type})"
            )
            # Asked once up front, before schema discovery and (on a full run) before
            # the dump, so the reminder lands while the operator is still at the
            # keyboard rather than minutes later when the first write is due. A dry run
            # creates no records, so it fires no workflows and needs no confirmation.
            if not args.dry_run:
                confirm_automation_disabled(account, assume_yes=args.yes)
                automation_account = account

        cached_doc: dict[str, Any] | None = None
        if schemas_file.exists():
            cached_doc = load_schemas(schemas_file)
            uncached = [
                logical for logical in objects if logical not in cached_doc.get("objects", {})
            ]
            if uncached:
                # The cache predates these objects being configured; every downstream
                # phase indexes into it by logical name, so rediscover rather than
                # failing on a missing key.
                warn(
                    f"schema cache has no mapping for {', '.join(uncached)}; "
                    f"rediscovering schemas"
                )
                cached_doc = None

        if cached_doc is not None:
            phase_started_at = time.monotonic()
            schemas_doc = cached_doc
            elapsed = time.monotonic() - phase_started_at
            phase_timings.append(("load schema cache", elapsed))
            info(f"Using schema cache from {schemas_file}")
            if schema_cache_is_stale(schemas_doc, now=datetime.now(UTC)):
                warn(
                    f"schema cache is missing a timestamp or older than "
                    f"{STALE_SCHEMA_CACHE_DAYS} days; run `hubspot-sandbox-refresh schemas` "
                    f"to refresh."
                )
            print_schema_summary(schemas_doc, source="cache", elapsed_seconds=elapsed)
        else:
            phase_started_at = time.monotonic()
            info("Discovering schema mappings")
            schemas_doc = discover_schemas(prod, sandbox, objects)
            save_schemas(schemas_doc, schemas_file)
            elapsed = time.monotonic() - phase_started_at
            phase_timings.append(("discover schemas", elapsed))
            success(f"Wrote schema cache to {schemas_file} in {format_duration(elapsed)}")
            print_schema_summary(schemas_doc, source="live", elapsed_seconds=elapsed)

        if args.command == "dump":
            run_phase(
                phase_timings,
                "Phase 1",
                "Dumping prod data to local JSON",
                "dump",
                lambda: run_dump(prod, schemas_doc, objects, data_dir),
            )
            print_timing_summary(phase_timings, time.monotonic() - started_at)
            exit_code = 0
            return exit_code

        assert account is not None  # set for every command except `dump`

        # Purge takes a plain objects dict, so --only is just a filtered dict; load
        # needs the full dict plus the filter, to resolve associations against
        # objects that already exist in the sandbox but aren't loaded this run.
        purge_objects = (
            objects if only is None else {k: v for k, v in objects.items() if k in only}
        )

        def purge_phase(label: str) -> None:
            run_phase(
                phase_timings,
                label,
                "Archiving existing sandbox records",
                "purge",
                lambda: run_purge(
                    sandbox,
                    schemas_doc,
                    purge_objects,
                    dry_run=args.dry_run,
                    # A dry run archives nothing, so there is nothing to confirm.
                    confirm=(
                        None
                        if args.dry_run
                        else lambda counts: confirm_purge(
                            account, counts, assume_yes=args.yes
                        )
                    ),
                ),
            )

        def load_phase(label: str) -> None:
            run_phase(
                phase_timings,
                label,
                "Loading local JSON into sandbox",
                "load",
                lambda: run_load(
                    sandbox,
                    schemas_doc,
                    objects,
                    app_config.max_lengths,
                    data_dir,
                    dry_run=args.dry_run,
                    created_before=created_before,
                    only=only,
                    rule_removal_prompt=make_rule_removal_prompt(assume_yes=args.yes),
                ),
            )

        if args.command == "purge":
            purge_phase("Phase 1")
            print_timing_summary(phase_timings, time.monotonic() - started_at)
            exit_code = 0
            return exit_code

        if args.command == "load":
            if purge_requested:
                purge_phase("Phase 1")
                load_phase("Phase 2")
            else:
                load_phase("Phase 1")
            print_timing_summary(phase_timings, time.monotonic() - started_at)
            exit_code = 0
            return exit_code

        run_phase(
            phase_timings,
            "Phase 1",
            "Dumping prod data to local JSON",
            "dump",
            lambda: run_dump(prod, schemas_doc, objects, data_dir),
        )

        # Purge after the dump, never before: a dump that fails then leaves the sandbox
        # populated with the previous run's data rather than empty.
        if purge_requested:
            purge_phase("Phase 2")
            load_phase("Phase 3")
        else:
            load_phase("Phase 2")

        print_timing_summary(phase_timings, time.monotonic() - started_at)
        exit_code = 0
        return exit_code
    except (RuntimeError, FileNotFoundError) as exc:
        error(str(exc))
        exit_code = 1
        return exit_code
    finally:
        # Last thing on stdout, and deliberately not conditional on success: a run that
        # died half way through still left the workflows switched off.
        if automation_account is not None:
            remind_automation_reenable(automation_account)
        if prod is not None:
            prod.close()
        if sandbox is not None:
            sandbox.close()
        elapsed = time.monotonic() - started_at
        logger.info(
            "finished run exit_code=%s elapsed_seconds=%.3f log_path=%s",
            exit_code,
            elapsed,
            log_path,
        )
