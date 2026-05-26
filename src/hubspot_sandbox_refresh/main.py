from __future__ import annotations

import argparse
import json
import os
import sys
import time

from dotenv import load_dotenv

from hubspot_sandbox_refresh.config import DATA_DIR, LOGS_DIR, SCHEMAS_FILE
from hubspot_sandbox_refresh.dump import run_dump
from hubspot_sandbox_refresh.hubspot_client import HubSpotClient
from hubspot_sandbox_refresh.load import run_load
from hubspot_sandbox_refresh.logging_utils import get_verbose_logger, setup_run_logging
from hubspot_sandbox_refresh.schemas import discover_schemas, load_schemas, save_schemas
from hubspot_sandbox_refresh.ui import (
    format_duration,
    info,
    print_phase_panel,
    print_schema_summary,
    print_timing_summary,
    success,
)


def _require_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="HubSpot sandbox refresh utility")
    parser.add_argument(
        "command",
        nargs="?",
        choices=["dump", "load", "schemas"],
        help="Action to run (default: dump+load)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="When loading, do not write to sandbox; print what would be changed",
    )
    return parser.parse_args()


def main() -> int:
    started_at = time.monotonic()
    log_path = setup_run_logging(LOGS_DIR, sys.argv)
    logger = get_verbose_logger()

    load_dotenv()
    args = parse_args()

    prod: HubSpotClient | None = None
    sandbox: HubSpotClient | None = None
    exit_code = 1
    phase_timings: list[tuple[str, float]] = []

    try:
        print_phase_panel(
            "HubSpot sandbox refresh",
            f"command={args.command or 'dump+load'} dry_run={args.dry_run} log={log_path}",
        )

        prod = HubSpotClient(token=_require_env("HUBSPOT_PROD_TOKEN"), portal_label="prod")
        sandbox = HubSpotClient(
            token=_require_env("HUBSPOT_SANDBOX_TOKEN"),
            portal_label="sandbox",
        )

        if args.command == "schemas":
            phase_started_at = time.monotonic()
            info("Discovering schema mappings")
            doc = discover_schemas(prod, sandbox)
            save_schemas(doc, SCHEMAS_FILE)
            elapsed = time.monotonic() - phase_started_at
            phase_timings.append(("schemas", elapsed))
            success(f"Wrote schema cache to {SCHEMAS_FILE} in {format_duration(elapsed)}")
            print_schema_summary(doc, source="live", elapsed_seconds=elapsed)
            print(json.dumps(doc, indent=2, sort_keys=True))
            print_timing_summary(phase_timings, time.monotonic() - started_at)
            exit_code = 0
            return exit_code

        if SCHEMAS_FILE.exists():
            phase_started_at = time.monotonic()
            schemas_doc = load_schemas(SCHEMAS_FILE)
            elapsed = time.monotonic() - phase_started_at
            phase_timings.append(("load schema cache", elapsed))
            info(f"Using schema cache from {SCHEMAS_FILE}")
            print_schema_summary(schemas_doc, source="cache", elapsed_seconds=elapsed)
        else:
            phase_started_at = time.monotonic()
            info("Schema cache missing; discovering schema mappings")
            schemas_doc = discover_schemas(prod, sandbox)
            save_schemas(schemas_doc, SCHEMAS_FILE)
            elapsed = time.monotonic() - phase_started_at
            phase_timings.append(("discover schemas", elapsed))
            success(f"Wrote schema cache to {SCHEMAS_FILE} in {format_duration(elapsed)}")
            print_schema_summary(schemas_doc, source="live", elapsed_seconds=elapsed)

        if args.command == "dump":
            print_phase_panel("Phase 1", "Dumping prod data to local JSON", style="green")
            phase_started_at = time.monotonic()
            run_dump(prod, schemas_doc, DATA_DIR, dry_run=args.dry_run)
            phase_timings.append(("dump", time.monotonic() - phase_started_at))
            print_timing_summary(phase_timings, time.monotonic() - started_at)
            exit_code = 0
            return exit_code

        if args.command == "load":
            print_phase_panel("Phase 1", "Loading local JSON into sandbox", style="green")
            phase_started_at = time.monotonic()
            run_load(sandbox, schemas_doc, DATA_DIR, dry_run=args.dry_run)
            phase_timings.append(("load", time.monotonic() - phase_started_at))
            print_timing_summary(phase_timings, time.monotonic() - started_at)
            exit_code = 0
            return exit_code

        print_phase_panel("Phase 1", "Dumping prod data to local JSON", style="green")
        phase_started_at = time.monotonic()
        run_dump(prod, schemas_doc, DATA_DIR, dry_run=args.dry_run)
        phase_timings.append(("dump", time.monotonic() - phase_started_at))

        print_phase_panel("Phase 2", "Loading local JSON into sandbox", style="green")
        phase_started_at = time.monotonic()
        run_load(sandbox, schemas_doc, DATA_DIR, dry_run=args.dry_run)
        phase_timings.append(("load", time.monotonic() - phase_started_at))

        print_timing_summary(phase_timings, time.monotonic() - started_at)
        exit_code = 0
        return exit_code
    finally:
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
