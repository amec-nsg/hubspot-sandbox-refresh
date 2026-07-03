from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

from dotenv import load_dotenv

from hubspot_sandbox_refresh.config import CONFIG_FILE, DATA_DIR, load_objects_config
from hubspot_sandbox_refresh.dump import run_dump
from hubspot_sandbox_refresh.hubspot_client import HubSpotClient
from hubspot_sandbox_refresh.load import run_load
from hubspot_sandbox_refresh.logging_utils import get_verbose_logger, setup_run_logging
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
        help=(
            "Do not write to any HubSpot portal. Dump still runs fully (it never writes "
            "to a portal); load skips upserts and association creates and prints what "
            "would change."
        ),
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=DATA_DIR,
        help=f"Directory for schema cache, dumped JSON, and logs (default: {DATA_DIR})",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=CONFIG_FILE,
        help=f"Path to the object config TOML file (default: {CONFIG_FILE})",
    )
    parser.add_argument(
        "--print-json",
        action="store_true",
        help="With the `schemas` command, also print the full schema mapping JSON to stdout",
    )
    return parser.parse_args()


def main() -> int:
    started_at = time.monotonic()
    args = parse_args()
    data_dir: Path = args.data_dir
    logs_dir = data_dir / "logs"
    schemas_file = data_dir / "schemas.json"

    log_path = setup_run_logging(logs_dir, sys.argv)
    logger = get_verbose_logger()

    load_dotenv()

    prod: HubSpotClient | None = None
    sandbox: HubSpotClient | None = None
    exit_code = 1
    phase_timings: list[tuple[str, float]] = []

    try:
        app_config = load_objects_config(args.config)
        objects = app_config.objects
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

        if schemas_file.exists():
            phase_started_at = time.monotonic()
            schemas_doc = load_schemas(schemas_file)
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
            info("Schema cache missing; discovering schema mappings")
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

        if args.command == "load":
            run_phase(
                phase_timings,
                "Phase 1",
                "Loading local JSON into sandbox",
                "load",
                lambda: run_load(
                    sandbox,
                    schemas_doc,
                    objects,
                    app_config.max_lengths,
                    data_dir,
                    dry_run=args.dry_run,
                ),
            )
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

        run_phase(
            phase_timings,
            "Phase 2",
            "Loading local JSON into sandbox",
            "load",
            lambda: run_load(
                sandbox,
                schemas_doc,
                objects,
                app_config.max_lengths,
                data_dir,
                dry_run=args.dry_run,
            ),
        )

        print_timing_summary(phase_timings, time.monotonic() - started_at)
        exit_code = 0
        return exit_code
    except (RuntimeError, FileNotFoundError) as exc:
        error(str(exc))
        exit_code = 1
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
