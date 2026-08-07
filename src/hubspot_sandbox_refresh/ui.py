from __future__ import annotations

import sys
from contextlib import AbstractContextManager, nullcontext
from typing import Any

from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
)
from rich.table import Table

from hubspot_sandbox_refresh.logging_utils import get_console_stderr


def _stdout_console() -> Console:
    return Console(file=sys.stdout, highlight=False, soft_wrap=True)


def _live_console() -> Console:
    return Console(file=get_console_stderr(), highlight=False, soft_wrap=True)


def format_duration(seconds: float) -> str:
    if seconds < 1:
        return f"{seconds * 1000:.0f}ms"
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, remainder = divmod(seconds, 60)
    return f"{int(minutes)}m {remainder:.1f}s"


def format_clock_duration(seconds: float) -> str:
    total_seconds = max(0, int(seconds))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}"


def info(message: str) -> None:
    _stdout_console().print(f"[bold cyan]›[/bold cyan] {message}")


def success(message: str) -> None:
    _stdout_console().print(f"[bold green]✔[/bold green] {message}")


def warn(message: str) -> None:
    _stdout_console().print(f"[bold yellow]⚠[/bold yellow] {message}")


def error(message: str) -> None:
    _stdout_console().print(f"[bold red]✖[/bold red] {message}")


def print_phase_panel(title: str, message: str, *, style: str = "cyan") -> None:
    _stdout_console().print(
        Panel.fit(message, title=f"[bold]{title}[/bold]", border_style=style, padding=(0, 1))
    )


def print_summary_table(
    title: str,
    columns: list[str],
    rows: list[list[Any]],
    *,
    style: str = "cyan",
) -> None:
    table = Table(title=title, box=box.SIMPLE_HEAVY, header_style=f"bold {style}")
    for column in columns:
        table.add_column(column)
    for row in rows:
        table.add_row(*[str(value) for value in row])
    _stdout_console().print(table)


def make_progress(*, total: int) -> Progress | AbstractContextManager[None]:
    live_console = _live_console()
    if not live_console.is_terminal:
        return nullcontext()
    return Progress(
        SpinnerColumn(style="cyan"),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(bar_width=28),
        TaskProgressColumn(),
        console=live_console,
        transient=True,
    )


def progress_success(
    progress: Progress | None,
    *,
    completed: int,
    total: int,
    elapsed_seconds: float,
    message: str,
) -> None:
    prefix = f"[dim]{completed}/{total} {format_clock_duration(elapsed_seconds)}[/dim]"
    line = f"{prefix} [bold green]✔[/bold green] {message}"
    if progress is not None:
        progress.console.print(line)
        return
    _live_console().print(line)


def progress_info(progress: Progress | None, message: str) -> None:
    line = f"[dim cyan]›[/dim cyan] [dim]{message}[/dim]"
    if progress is not None:
        progress.console.print(line)
        return
    _live_console().print(line)


def print_dump_summary(summary: dict[str, Any]) -> None:
    _stdout_console().print()
    object_rows = [
        [
            row["object"],
            row["source"],
            row["rows"],
            row["skipped_missing_external_id"],
            row["file"],
            format_duration(row["elapsed_seconds"]),
        ]
        for row in summary["objects"]
    ]
    object_rows.append(
        [
            "associations",
            f"{summary['associations']['pairs']} pair(s)",
            summary["associations"]["rows"],
            "-",
            summary["associations"]["file"],
            format_duration(summary["associations"]["elapsed_seconds"]),
        ]
    )
    print_summary_table(
        "Dump summary",
        ["Object", "Source", "Rows", "Skipped", "Output", "Time"],
        object_rows,
        style="green",
    )


def print_load_summary(summary: dict[str, Any]) -> None:
    _stdout_console().print()
    object_rows = [
        [
            row["object"],
            row["target"],
            row["rows"],
            row["resolved_ids"],
            row["translated_rows"],
            row.get("created_options", 0),
            row.get("skipped_cutoff", 0),
            row.get("skipped_unmapped_pipeline", 0),
            row.get("failed", 0),
            format_duration(row["elapsed_seconds"]),
        ]
        for row in summary["objects"]
    ]
    object_rows.append(
        [
            "associations",
            f"{summary['associations']['groups']} group(s)",
            summary["associations"]["rows"],
            f"skipped={summary['associations']['skipped']}",
            "-",
            "-",
            "-",
            "-",
            summary["associations"].get("failed", 0),
            format_duration(summary["associations"]["elapsed_seconds"]),
        ]
    )
    print_summary_table(
        "Load summary",
        [
            "Object",
            "Target",
            "Rows",
            "Resolved IDs",
            "Translated",
            "New Options",
            "Skipped Cutoff",
            "Skipped Pipeline",
            "Failed",
            "Time",
        ],
        object_rows,
        style="green",
    )


def print_purge_summary(summary: dict[str, Any]) -> None:
    _stdout_console().print()
    rows = [
        [
            row["object"],
            row["target"],
            row["found"],
            row["archived"],
            format_duration(row["elapsed_seconds"]),
        ]
        for row in summary["objects"]
    ]
    title = "Purge summary (dry run — nothing archived)" if summary.get("dry_run") else "Purge summary"
    print_summary_table(
        title,
        ["Object", "Target", "Found", "Archived", "Time"],
        rows,
        style="yellow",
    )


def print_schema_summary(doc: dict[str, Any], *, source: str, elapsed_seconds: float) -> None:
    _stdout_console().print()
    rows = []
    for logical, row in doc["objects"].items():
        rows.append(
            [
                logical,
                row["prod_internal_name"],
                row["sandbox_internal_name"],
                len(row.get("properties", [])),
                len(row.get("value_maps", {})),
            ]
        )
    print_summary_table(
        f"Schema summary ({source}, {format_duration(elapsed_seconds)})",
        ["Object", "Prod", "Sandbox", "Props", "Value maps"],
        rows,
    )
    print_summary_table(
        "Association mappings",
        ["Mapped association types"],
        [[len(doc.get("association_types", []))]],
    )


def print_timing_summary(phases: list[tuple[str, float]], total_seconds: float) -> None:
    _stdout_console().print()
    rows = [[name, format_duration(seconds)] for name, seconds in phases]
    rows.append(["total", format_duration(total_seconds)])
    print_summary_table("Run timings", ["Phase", "Elapsed"], rows, style="magenta")
