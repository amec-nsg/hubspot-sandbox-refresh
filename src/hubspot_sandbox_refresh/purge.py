"""Wipe the configured object types from the sandbox portal before a load.

Without this the sandbox only ever grows: records deleted in prod stay behind, so the
sandbox drifts from being a mirror of prod into a superset of it. A purge run makes the
next load produce exactly the dumped record set.

The safety guards live here too (`assert_write_target_allowed`, `confirm_purge`) rather
than in `main.py`, so they are testable and so the load path can share the account-type
check: the guard's whole point is catching a swapped `HUBSPOT_SANDBOX_TOKEN` before
anything is written, and load can do just as much damage as purge.
"""

from __future__ import annotations

import sys
import time
from dataclasses import dataclass
from typing import Any, Callable

from hubspot_sandbox_refresh.config import ObjectConfig
from hubspot_sandbox_refresh.hubspot_client import HubSpotClient
from hubspot_sandbox_refresh.ui import (
    info,
    make_progress,
    print_phase_panel,
    print_purge_summary,
    progress_success,
    warn,
)

# `accountType` value for a real production portal. Sandboxes report `SANDBOX` and
# developer-test accounts `DEVELOPER_TEST`.
PRODUCTION_ACCOUNT_TYPE = "STANDARD"

ALLOW_PRODUCTION_FLAG = "--allow-production-target"


@dataclass(frozen=True)
class AccountInfo:
    portal_id: str
    account_type: str


def fetch_account_info(client: HubSpotClient) -> AccountInfo:
    payload = client.get_account_info()
    portal_id = payload.get("portalId")
    account_type = payload.get("accountType")
    if portal_id is None or not account_type:
        raise RuntimeError(
            "Could not read portalId/accountType from /account-info/v3/details "
            f"(got keys: {', '.join(sorted(payload)) or 'none'}). The token needs the "
            "`oauth` scope for this endpoint; without it the target-portal safety "
            "check cannot run."
        )
    return AccountInfo(portal_id=str(portal_id), account_type=str(account_type))


def assert_write_target_allowed(
    client: HubSpotClient,
    *,
    allow_production_target: bool = False,
    dry_run: bool = False,
) -> AccountInfo:
    """Resolve the target portal and refuse to write to a production account.

    A swapped `.env` value otherwise lets every write in this tool land in prod without
    a word of complaint. `--dry-run` passes with a warning: it writes nothing, so
    aborting would only get in the way of inspecting a mis-pointed config.
    """
    account = fetch_account_info(client)
    if account.account_type != PRODUCTION_ACCOUNT_TYPE:
        return account

    detail = (
        f"target portal {account.portal_id} is a production account "
        f"(accountType={account.account_type})"
    )
    if dry_run:
        warn(f"{detail}; --dry-run means nothing will be written")
        return account
    if allow_production_target:
        warn(f"{detail}; proceeding because {ALLOW_PRODUCTION_FLAG} was given")
        return account
    raise RuntimeError(
        f"Refusing to write: {detail}. Check HUBSPOT_SANDBOX_TOKEN. If this really is "
        f"intended, re-run with {ALLOW_PRODUCTION_FLAG}."
    )


AUTOMATION_AFFIRMATIVES = {"y", "yes"}


def confirm_automation_disabled(
    account: AccountInfo,
    *,
    assume_yes: bool,
    reader: Callable[[str], str] | None = None,
) -> None:
    """Make the operator confirm the sync automation workflows are switched off.

    Creating a record in the portal fires the workflows that sync it to 4empire. A
    refresh creates them by the thousand, which would flood 4empire's API and burn
    through the HubSpot rate limit. Turning the workflows off is a manual step in the
    HubSpot UI that this tool cannot do or verify, so all it can do is refuse to write
    until the operator says they have done it.

    Raises `RuntimeError` to abort — the caller lets that propagate, so the run ends
    before the first write.
    """
    warn(
        f"Writes to portal {account.portal_id} will create records, and record creation "
        f"fires the sync automation workflows — thousands of them for a refresh, enough "
        f"to exhaust the HubSpot rate limit and overload the 4empire API."
    )

    if assume_yes:
        warn("--yes given; skipping the automation-workflow confirmation prompt")
        return

    if reader is None:
        if not sys.stdin.isatty():
            raise RuntimeError(
                "This run needs an interactive confirmation that the sync automation "
                "workflows are turned off, but stdin is not a TTY. Turn them off, then "
                "re-run with --yes. Nothing was written."
            )
        reader = input

    answer = reader("Are the sync automation workflows turned off? [y/N]: ")
    if answer.strip().lower() not in AUTOMATION_AFFIRMATIVES:
        raise RuntimeError(
            "Aborted: turn off the sync automation workflows in HubSpot, then re-run. "
            "Nothing was written."
        )


def remind_automation_reenable(account: AccountInfo) -> None:
    """Close the loop opened by `confirm_automation_disabled`.

    Whoever turned the workflows off has to turn them back on, and a sandbox left with
    its sync automation dead is a silent failure: nothing errors, records simply stop
    reaching 4empire until someone notices. Printed on the way out of any run that asked
    the question — including one that failed part-way, since the workflows are off either
    way.
    """
    print_phase_panel(
        "Reminder",
        f"Turn the sync automation workflows back on in portal {account.portal_id}.",
        style="yellow",
    )


def confirm_purge(
    account: AccountInfo,
    counts: dict[str, int],
    *,
    assume_yes: bool,
    reader: Callable[[str], str] | None = None,
) -> None:
    """Require the operator to type the target portal id before anything is archived.

    Raises `RuntimeError` to abort — the caller is expected to let that propagate, so
    the run ends before the first archive call.
    """
    total = sum(counts.values())
    info(
        f"About to archive {total} record(s) from portal {account.portal_id} "
        f"({account.account_type}):"
    )
    for logical, count in counts.items():
        info(f"    {logical}: {count} record(s)")

    if assume_yes:
        warn("--yes given; skipping the purge confirmation prompt")
        return

    if reader is None:
        if not sys.stdin.isatty():
            raise RuntimeError(
                "Purge needs an interactive confirmation but stdin is not a TTY. "
                "Re-run with --yes to purge unattended. Nothing was archived."
            )
        reader = input

    answer = reader(f"Type the portal id ({account.portal_id}) to confirm: ")
    if answer.strip() != account.portal_id:
        raise RuntimeError(
            f"Purge aborted: expected portal id {account.portal_id}, got "
            f"{answer.strip()!r}. Nothing was archived."
        )


def run_purge(
    sandbox: HubSpotClient,
    schemas_doc: dict[str, Any],
    objects: dict[str, ObjectConfig],
    *,
    dry_run: bool = False,
    confirm: Callable[[dict[str, int]], None] | None = None,
) -> dict[str, Any]:
    """Archive every sandbox record of each configured object type.

    Only the configured types are touched — unconfigured types (contacts, notes,
    engagements, ...) are never listed, let alone archived. Within those types *every* record goes, not
    just the ones carrying an external ID: the sandbox is a mirror of a dev database,
    so there is nothing hand-made worth preserving.

    All object types are listed first so `confirm` can show real counts, and so a
    listing failure aborts before anything has been archived. Archiving a record
    removes its associations, so object order carries no constraint.
    """
    started_at = time.monotonic()

    # (logical, sandbox internal name, ids, seconds spent listing) — the listing pass
    # dominates the run, so its time is folded into each object's summary row.
    targets: list[tuple[str, str, list[str], float]] = []
    object_total = len(objects)
    with make_progress(total=object_total) as progress:
        task_id = (
            None
            if progress is None
            else progress.add_task("Listing sandbox records", total=object_total)
        )
        for index, logical in enumerate(objects, start=1):
            list_started_at = time.monotonic()
            internal_name = schemas_doc["objects"][logical]["sandbox_internal_name"]
            if progress is not None and task_id is not None:
                progress.update(task_id, description=f"Listing {logical} in {internal_name}")
            ids = sandbox.list_object_ids(internal_name)
            targets.append((logical, internal_name, ids, time.monotonic() - list_started_at))
            if progress is not None and task_id is not None:
                progress.advance(task_id)
            progress_success(
                progress,
                completed=index,
                total=object_total,
                elapsed_seconds=time.monotonic() - started_at,
                message=f"Found {len(ids)} sandbox record(s) for {logical} ({internal_name})",
            )

    if confirm is not None:
        confirm({logical: len(ids) for logical, _, ids, _ in targets})

    archive_started_at = time.monotonic()
    object_summaries: list[dict[str, Any]] = []
    with make_progress(total=object_total) as progress:
        task_id = (
            None
            if progress is None
            else progress.add_task("Archiving sandbox records", total=object_total)
        )
        for index, (logical, internal_name, ids, list_elapsed) in enumerate(targets, start=1):
            object_started_at = time.monotonic()
            if progress is not None and task_id is not None:
                progress.update(task_id, description=f"Archiving {logical} in {internal_name}")
            archived = 0
            if ids and not dry_run:
                sandbox.batch_archive(internal_name, ids)
                archived = len(ids)
            if progress is not None and task_id is not None:
                progress.advance(task_id)
            # Per-object completion lines are the record of how far a run that dies
            # mid-purge got. Re-running is safe (idempotent) from any point.
            progress_success(
                progress,
                completed=index,
                total=object_total,
                elapsed_seconds=time.monotonic() - started_at,
                message=(
                    f"Would archive {len(ids)} record(s) for {logical} ({internal_name})"
                    if dry_run
                    else f"Archived {archived} record(s) for {logical} ({internal_name})"
                ),
            )
            object_summaries.append(
                {
                    "object": logical,
                    "target": internal_name,
                    "found": len(ids),
                    "archived": archived,
                    "list_elapsed_seconds": list_elapsed,
                    "elapsed_seconds": list_elapsed + (time.monotonic() - object_started_at),
                }
            )

    summary = {
        "objects": object_summaries,
        "found": sum(row["found"] for row in object_summaries),
        "archived": sum(row["archived"] for row in object_summaries),
        "dry_run": dry_run,
        "archive_elapsed_seconds": time.monotonic() - archive_started_at,
        "elapsed_seconds": time.monotonic() - started_at,
    }
    print_purge_summary(summary)
    return summary
