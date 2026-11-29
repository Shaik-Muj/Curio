"""`backlog` command-line interface."""

from __future__ import annotations

import zipfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from backlog_brain import jobs
from backlog_brain.config import get_settings
from backlog_brain.db import make_engine, make_session_factory
from backlog_brain.enrich import EnrichOutcome, build_services, enqueue_all, enrich_item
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
from backlog_brain.llm import EnrichmentError, LLMAuthError
from backlog_brain.models import ItemStatus, JobStatus, Source
from backlog_brain.stats import collect_stats
from backlog_brain.worker import WorkerStoppedError, run_worker

_AUTH_HELP = (
    "Create an API key at console.anthropic.com and add it to .env as "
    "[bold]ANTHROPIC_API_KEY=sk-ant-...[/bold]"
)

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
    with _session_factory() as factory, factory.begin() as session:
        yield session


@contextmanager
def _session_factory() -> Iterator[sessionmaker[Session]]:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    try:
        yield make_session_factory(engine)
    except OperationalError as exc:
        console.print(
            "[red]Can't reach Postgres.[/red] Is Docker Desktop running? Then try "
            "[bold]docker compose up -d[/bold]"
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

    job_counts = ", ".join(f"{s}: {result.jobs.get(str(s), 0)}" for s in JobStatus)
    console.print(f"entities: [bold]{result.entities}[/bold]   jobs: {job_counts}")
    console.print(
        f"enriched: [bold]{result.enriched}[/bold] of {result.total_items} items   "
        f"embeddings: {result.embeddings}"
    )


@app.command()
def worker(
    once: Annotated[
        bool, typer.Option("--once", help="Stop when the queue is empty instead of waiting.")
    ] = False,
    max_jobs: Annotated[
        int | None, typer.Option("--max-jobs", help="Stop after this many jobs.")
    ] = None,
) -> None:
    """Process enrichment jobs: fetch content, ask Claude Haiku for a card, embed it."""
    settings = get_settings()
    services = build_services(settings)
    console.print(
        f"worker: model [bold]{settings.enrich_model}[/bold] (effort {settings.enrich_effort}), "
        f"embeddings {settings.embedding_model}" + ("" if once else "; Ctrl+C to stop")
    )
    try:
        with _session_factory() as factory:
            report = run_worker(
                factory,
                services,
                once=once,
                max_jobs=max_jobs,
                poll_seconds=settings.worker_poll_seconds,
                on_result=_print_job_result,
            )
    except WorkerStoppedError as exc:
        console.print(f"[red]Worker stopped:[/red] {exc}\n{_AUTH_HELP}")
        raise typer.Exit(1) from exc
    except KeyboardInterrupt:
        console.print("stopped.")
        return
    finally:
        services.close()
    if report.requeued_stale:
        console.print(
            f"[dim]re-queued {report.requeued_stale} job(s) left by a stopped worker[/dim]"
        )
    console.print(
        f"[bold]{report.done} done[/bold], {report.retrying} will retry, "
        f"[red]{report.failed} failed[/red]"
        + ("   (retry failed ones with: backlog enrich --retry-failed)" if report.failed else "")
    )


def _print_job_result(
    item_id: int, status: str, outcome: EnrichOutcome | None, error: str | None
) -> None:
    if outcome is not None:
        cost = (
            "cached" if outcome.cache_hit else f"{outcome.input_tokens}+{outcome.output_tokens} tok"
        )
        console.print(
            f"[green]done[/green] #{item_id} {(outcome.title or '')[:60]!r} "
            f"({outcome.est_minutes} min, {', '.join(outcome.tags)}; {cost})"
        )
    else:
        colour = "yellow" if status == "queued" else "red"
        label = "retry later" if status == "queued" else "failed"
        console.print(f"[{colour}]{label}[/{colour}] #{item_id}: {error}")


@app.command()
def enrich(
    item: Annotated[
        int | None,
        typer.Option("--item", help="Enrich this item id right now and print its card."),
    ] = None,
    all_items: Annotated[
        bool, typer.Option("--all", help="Queue every item again (e.g. after editing prompts/).")
    ] = False,
    retry_failed: Annotated[
        bool, typer.Option("--retry-failed", help="Queue failed enrichment jobs again.")
    ] = False,
) -> None:
    """Enrichment controls. Pick one of --item ID, --all, --retry-failed."""
    if sum([item is not None, all_items, retry_failed]) != 1:
        console.print("Choose exactly one of [bold]--item ID[/bold], --all or --retry-failed.")
        raise typer.Exit(2)
    if retry_failed:
        with _session() as session:
            count = jobs.retry_failed(session, jobs.ENRICH)
        console.print(f"{count} failed job(s) queued again. Process them: backlog worker --once")
        return
    if all_items:
        with _session() as session:
            count = enqueue_all(session)
        console.print(f"{count} item(s) queued. Process them: backlog worker --once")
        return

    assert item is not None
    settings = get_settings()
    services = build_services(settings)
    try:
        with _session_factory() as factory:
            outcome = enrich_item(factory, services, item, actor="cli")
    except LLMAuthError as exc:
        console.print(f"[red]{exc}[/red]\n{_AUTH_HELP}")
        raise typer.Exit(1) from exc
    except EnrichmentError as exc:
        console.print(f"[red]Could not enrich item {item}:[/red] {exc}")
        raise typer.Exit(1) from exc
    finally:
        services.close()
    _print_card(outcome)


def _print_card(o: EnrichOutcome) -> None:
    usage = (
        "cache hit (no cost)"
        if o.cache_hit
        else f"{o.input_tokens} input + {o.output_tokens} output tokens"
    )
    body = "\n".join(
        [
            o.summary,
            "",
            f"[bold]tags[/bold]        {', '.join(o.tags) or '-'}",
            f"[bold]minutes[/bold]     {o.est_minutes}",
            f"[bold]why saved?[/bold]  {o.why_saved_guess}",
            "",
            f"[dim]fetch: {o.fetch} | claude: {usage} | embedding: {o.embedded}[/dim]",
        ]
    )
    console.print(Panel(body, title=f"#{o.item_id} {o.title or '(no title)'}", expand=False))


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
