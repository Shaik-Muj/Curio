"""`backlog` command-line interface."""

from __future__ import annotations

import zipfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.table import Table
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from backlog_brain.config import get_settings
from backlog_brain.db import make_engine, make_session_factory
from backlog_brain.importers import (
    ImportRecord,
    ImportReport,
    Skipped,
    parse_chrome_bookmarks,
    parse_claude_conversations,
    parse_takeout_playlist,
    parse_url_list,
    run_import,
)
from backlog_brain.importers.chrome import all_folders, read_bookmarks
from backlog_brain.models import ItemStatus, JobStatus, Source
from backlog_brain.stats import collect_stats

app = typer.Typer(
    help="backlog-brain: a knowledge graph over everything you saved to read/watch later.",
    no_args_is_help=True,
)
import_app = typer.Typer(
    help="Import saves from exports. Every importer is idempotent and safe to re-run.",
    no_args_is_help=True,
)
app.add_typer(import_app, name="import")
console = Console()

ExistingFile = Annotated[
    Path, typer.Argument(exists=True, dir_okay=False, readable=True, resolve_path=True)
]


@contextmanager
def _session() -> Iterator[Session]:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    try:
        with make_session_factory(engine).begin() as session:
            yield session
    except OperationalError as exc:
        console.print(
            "[red]Can't reach Postgres.[/red] Is it running? Try [bold]docker compose up -d[/bold]"
            f" (DATABASE_URL={engine.url.render_as_string(hide_password=True)})\n"
            f"[dim]{exc.orig}[/dim]"
        )
        raise typer.Exit(1) from exc
    finally:
        engine.dispose()


def _import(
    importer: str,
    source: Source,
    path: Path,
    parse: Callable[[], Iterable[ImportRecord | Skipped]],
    options: dict[str, Any] | None = None,
    *,
    refresh_from_source: bool = False,
) -> ImportReport:
    try:
        records = list(parse())
    except (ValueError, UnicodeDecodeError, zipfile.BadZipFile) as exc:
        console.print(f"[red]Could not parse {path.name}:[/red] {exc}")
        raise typer.Exit(1) from exc
    with _session() as session:
        report = run_import(
            session,
            importer=importer,
            source=source,
            path=str(path),
            records=records,
            options=options,
            refresh_from_source=refresh_from_source,
        )
    _print_report(report)
    return report


def _print_report(report: ImportReport) -> None:
    console.print(
        f"[bold]{report.importer}[/bold] {Path(report.path).name}: "
        f"[green]{report.created} new[/green], {report.existing} already saved, "
        f"{report.updated} updated, [yellow]{report.skipped} skipped[/yellow] "
        f"({report.seen} rows)"
    )
    for example in report.skipped_examples:
        console.print(f"  [dim]skipped: {example}[/dim]")


@import_app.command("claude")
def import_claude(path: ExistingFile) -> None:
    """Claude data export: conversations.json, or the conversations-*.zip it came in.

    Re-importing a newer export updates chats that gained messages (and re-queues enrichment).
    """
    _import(
        "claude",
        Source.CLAUDE,
        path,
        lambda: parse_claude_conversations(path),
        refresh_from_source=True,
    )


@import_app.command("chrome")
def import_chrome(
    path: ExistingFile,
    folder: Annotated[
        str | None,
        typer.Option(
            "--folder",
            "-f",
            help='Only this folder and its subfolders, e.g. "Read later" or "Bookmarks bar/AI".',
        ),
    ] = None,
) -> None:
    """Chrome bookmarks HTML export (Bookmarks manager > Export bookmarks)."""
    report = _import(
        "chrome",
        Source.CHROME,
        path,
        lambda: parse_chrome_bookmarks(path, folder=folder),
        {"folder": folder},
    )
    if folder and report.seen == 0:
        folders = all_folders(read_bookmarks(path))
        console.print(f"[yellow]No bookmarks under a folder matching {folder!r}.[/yellow]")
        if folders:
            console.print("Folders in this file:\n  " + "\n  ".join(folders[:40]))


@import_app.command("youtube")
def import_youtube(
    paths: Annotated[
        list[Path],
        typer.Argument(exists=True, dir_okay=False, readable=True, resolve_path=True),
    ],
) -> None:
    """Google Takeout YouTube playlist CSV(s), e.g. "Watch later-videos.csv"."""
    for path in paths:
        _import("youtube", Source.YOUTUBE, path, lambda p=path: parse_takeout_playlist(p))


@import_app.command("urls")
def import_urls(
    path: ExistingFile,
    source: Annotated[
        Source, typer.Option("--source", "-s", help="Which source these saves came from.")
    ] = Source.MANUAL,
) -> None:
    """A .txt (one URL per line) or .csv/.tsv of URLs. Use --source x for X bookmarks."""
    _import("urls", source, path, lambda: parse_url_list(path), {"source": str(source)})


@app.command()
def stats() -> None:
    """Counts of saved items by source and status, plus entity and job-queue totals."""
    with _session() as session:
        result = collect_stats(session)

    statuses = [str(s) for s in ItemStatus]
    table = Table(title="Items by source and status")
    table.add_column("source")
    for status in statuses:
        table.add_column(status, justify="right")
    table.add_column("total", justify="right", style="bold")
    for source in (str(s) for s in Source):
        counts = [result.items.get((source, status), 0) for status in statuses]
        table.add_row(source, *map(str, counts), str(sum(counts)))
    column_totals = [
        sum(result.items.get((str(src), status), 0) for src in Source) for status in statuses
    ]
    table.add_section()
    table.add_row("total", *map(str, column_totals), str(result.total_items), style="bold")
    console.print(table)

    jobs = ", ".join(f"{s}: {result.jobs.get(str(s), 0)}" for s in JobStatus)
    console.print(f"entities: [bold]{result.entities}[/bold]   jobs: {jobs}")


@app.command()
def serve(
    host: Annotated[str | None, typer.Option(help="Defaults to API_HOST from .env")] = None,
    port: Annotated[int | None, typer.Option(help="Defaults to API_PORT from .env")] = None,
    reload: Annotated[bool, typer.Option(help="Auto-reload on code changes (dev)")] = False,
) -> None:
    """Run the HTTP API (POST /capture, GET /healthz; docs at /docs)."""
    import uvicorn

    settings = get_settings()
    uvicorn.run(
        "backlog_brain.api:create_app",
        factory=True,
        host=host or settings.api_host,
        port=port or settings.api_port,
        reload=reload,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    app()
