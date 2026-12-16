"""`kipple` command-line interface."""

from __future__ import annotations

import zipfile
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from backlog_brain import briefs as topic_briefs
from backlog_brain import clustering, jobs, librarian
from backlog_brain.config import Settings, get_settings
from backlog_brain.db import make_engine, make_session_factory
from backlog_brain.enrich import (
    EnrichOutcome,
    build_llm,
    build_services,
    enqueue_all,
    enqueue_blocked,
    enrich_item,
)
from backlog_brain.fetchers import FetchBlockedError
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
from backlog_brain.models import Cluster, Item, ItemStatus, JobStatus, Source
from backlog_brain.stats import collect_stats
from backlog_brain.worker import WorkerStoppedError, run_worker

_AUTH_HELP = (
    "Create an API key at console.anthropic.com and add it to .env as "
    "[bold]ANTHROPIC_API_KEY=sk-ant-...[/bold]"
)

app = typer.Typer(
    help="Kipple: read later, now. Everything you saved to read or watch later, read and sorted.",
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
    if services.fetchers.youtube_pacer is not None:
        services.fetchers.youtube_pacer.on_pause = _print_pause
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
    if report.blocked:
        console.print(
            f"[yellow]Stopped early:[/yellow] {report.blocked}. Nothing was lost: the remaining "
            "items are still waiting. Try again later, e.g. tomorrow."
        )
    if report.requeued_stale:
        console.print(
            f"[dim]re-queued {report.requeued_stale} job(s) left by a stopped worker[/dim]"
        )
    console.print(
        f"[bold]{report.done} done[/bold], {report.retrying} will retry, "
        f"[red]{report.failed} failed[/red]"
        + ("   (retry failed ones with: kipple enrich --retry-failed)" if report.failed else "")
    )


def _print_pause(seconds: float) -> None:
    console.print(
        f"[dim]taking a {seconds / 60:.0f} min break so YouTube doesn't block us "
        "(Ctrl+C stops safely)[/dim]"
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
    redo_blocked: Annotated[
        bool,
        typer.Option(
            "--redo-blocked",
            help="Queue again the items whose card was made from the title while YouTube was "
            "blocking us. Then read them in a small batch: kipple worker --once --max-jobs 20",
        ),
    ] = False,
) -> None:
    """Enrichment controls. Pick one of --item ID, --all, --retry-failed, --redo-blocked."""
    if sum([item is not None, all_items, retry_failed, redo_blocked]) != 1:
        console.print(
            "Choose exactly one of [bold]--item ID[/bold], --all, --retry-failed or --redo-blocked."
        )
        raise typer.Exit(2)
    if redo_blocked:
        with _session() as session:
            count = enqueue_blocked(session)
        console.print(
            f"{count} item(s) read during a block queued again. "
            "Read them a few at a time: kipple worker --once --max-jobs 20"
        )
        return
    if retry_failed:
        with _session() as session:
            count = jobs.retry_failed(session, jobs.ENRICH)
        console.print(f"{count} failed job(s) queued again. Process them: kipple worker --once")
        return
    if all_items:
        with _session() as session:
            count = enqueue_all(session)
        console.print(f"{count} item(s) queued. Process them: kipple worker --once")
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
    except (EnrichmentError, FetchBlockedError) as exc:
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
def cluster(
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Show the groups only: nothing is named, saved or paid."),
    ] = False,
    incremental: Annotated[
        bool,
        typer.Option("--incremental", help="Only place new items into the existing groups."),
    ] = False,
    min_size: Annotated[
        int | None, typer.Option("--min-size", min=2, help="Smallest allowed group.")
    ] = None,
    selection: Annotated[
        Literal["eom", "leaf"] | None,
        typer.Option("--selection", help="eom: few broad groups; leaf: more, finer ones."),
    ] = None,
    umap_dims: Annotated[
        int | None, typer.Option("--umap-dims", min=0, help="0 = don't use UMAP.")
    ] = None,
) -> None:
    """Sort everything into topic groups (full rebuild) and name them with Claude Haiku.

    The options default to the CLUSTER_* settings in .env.
    """
    settings = get_settings()
    model = settings.embedding_model
    if incremental:
        if dry_run or min_size is not None or selection or umap_dims is not None:
            console.print("[bold]--incremental[/bold] can't be combined with other options.")
            raise typer.Exit(2)
        with _session_factory() as factory:
            joined = clustering.join_new(factory, model)
        _print_joined(joined)
        return

    params = clustering.Params.from_settings(
        settings, min_size=min_size, selection=selection, umap_dims=umap_dims
    )
    with _session_factory() as factory:
        if dry_run:
            report = clustering.preview(factory, model, params)
        else:
            try:
                report = clustering.rebuild(
                    factory, build_llm(settings), settings.prompts_dir, model, params
                )
            except (clustering.ClusterError, FileNotFoundError) as exc:
                console.print(f"[red]Nothing was saved:[/red] {exc}")
                raise typer.Exit(1) from exc
    _print_rebuild(report, dry_run)


def _print_rebuild(report: clustering.RebuildReport, dry_run: bool) -> None:
    console.print(f"[dim]{report.method}[/dim]", highlight=False)
    if not report.groups:
        console.print("No groups found: too few items, or nothing similar enough.")
    for n, group in enumerate(report.groups, start=1):
        if dry_run:
            console.print(
                f"\n[bold]Group {n}[/bold] ({len(group.docs)} items)"
                + (f" = saved group #{group.cluster_id} {_text(group.label)}"
                   if group.cluster_id else "")
            )  # fmt: skip
            _print_titles(doc.title for doc in group.docs)
        else:
            console.print(
                f"[bold]#{group.cluster_id} {_text(group.label)}[/bold] "
                f"({len(group.docs)} items)  [dim]{_text(group.description, '')}[/dim]"
            )
    if dry_run and report.ungrouped:
        console.print(f"\n[bold]Ungrouped[/bold] ({len(report.ungrouped)} items)")
        _print_titles(doc.title for doc in report.ungrouped)
    removed = f", {len(report.removed)} gone" if report.removed else ""
    console.print(
        f"\n[bold]{len(report.groups)} groups[/bold] ({report.kept} kept, "
        f"{report.created} new{removed}), {len(report.ungrouped)} ungrouped"
        + ("   [yellow]preview only, nothing saved[/yellow]" if dry_run else "")
    )
    if not dry_run:
        console.print(
            f"[dim]naming: {report.naming_calls} paid call(s), "
            f"{report.input_tokens}+{report.output_tokens} tokens[/dim]"
        )
    if report.naming_error:
        console.print(
            f"[yellow]Some groups could not be named:[/yellow] {_text(report.naming_error)}\n"
            "The groups are saved. Run [bold]kipple cluster[/bold] again to name them."
        )


def _print_joined(report: clustering.JoinReport) -> None:
    if not report.has_clusters:
        console.print("There are no groups yet. Run [bold]kipple cluster[/bold] first.")
        return
    for j in report.joined:
        console.print(
            f"[green]joined[/green] #{j.cluster_id} {_text(j.label)}: "
            f"{_text(j.doc.title, '(no title)')} [dim]({j.similarity:.2f})[/dim]"
        )
    console.print(
        f"[bold]{len(report.joined)} joined[/bold], {len(report.waiting)} not close enough to any "
        "group (they wait for the next full [bold]kipple cluster[/bold])"
    )


def _print_titles(titles: Iterable[str | None]) -> None:
    for title in titles:
        console.print(f"   {_text(title, '(no title)')}", highlight=False)


def _text(value: str | None, missing: str = "(no name)") -> str:
    """Saved text is not rich markup: "[red]" in a title must print as it is."""
    return escape(value or missing)


@app.command()
def clusters(
    items: Annotated[
        bool, typer.Option("--items", help="Also list the items in each group.")
    ] = False,
) -> None:
    """List the topic groups, largest first."""
    with _session() as session:
        result = clustering.list_clusters(session, get_settings().embedding_model)
    if not result.clusters:
        console.print("There are no groups yet. Run [bold]kipple cluster[/bold] first.")
    table = Table(title="Topic groups")
    table.add_column("#", justify="right")
    table.add_column("topic", style="bold")
    table.add_column("items", justify="right")
    table.add_column("about")
    for row in result.clusters:
        table.add_row(str(row.id), _text(row.label), str(row.size), _text(row.description, ""))
    if result.clusters:
        console.print(table)
    console.print(
        f"ungrouped: [bold]{len(result.ungrouped)}[/bold]   "
        f"not ready yet (no text or no card): {result.not_ready}"
    )
    if items:
        for row in result.clusters:
            console.print(f"\n[bold]#{row.id} {_text(row.label)}[/bold] ({row.size} items)")
            _print_titles(row.titles)
        console.print(f"\n[bold]Ungrouped[/bold] ({len(result.ungrouped)} items)")
        _print_titles(result.ungrouped)


@app.command("merge")
def merge_command(
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Only show what would be merged; change nothing.")
    ] = False,
) -> None:
    """Make saves that lead to the same page one thing (free: no AI, no internet).

    The worker already does this for every link it reads. This checks what was saved before,
    using the addresses the worker found then. A link that only reaches a site's front page or
    a sign-in page is never merged.
    """
    with _session() as session:
        planned = librarian.find_merges(session)
        for plan in planned:
            _print_merge(session, plan, dry_run)
        if planned and not dry_run:
            librarian.apply(session, planned)
        multi, tombstones = librarian.counts(session)
    joined = sum(len(plan.merged) for plan in planned)
    if not planned:
        console.print("Nothing to merge: no two saves lead to the same page.")
    elif dry_run:
        console.print(
            f"\n[bold]{joined}[/bold] would be merged.   "
            "[yellow]preview only, nothing saved[/yellow]"
        )
    else:
        console.print(f"\n[green]{joined} merged.[/green]")
    console.print(
        f"[dim]{multi} thing(s) saved more than once; {tombstones} merged so far[/dim]",
        highlight=False,
    )


def _print_merge(session: Session, plan: librarian.Planned, dry_run: bool) -> None:
    entities = [plan.survivor, *plan.merged]
    saves = session.execute(
        select(Item.entity_id, Item.id, Item.source, func.coalesce(Item.title, Item.url))
        .where(Item.entity_id.in_(entities))
        .order_by(Item.id)
    ).all()
    console.print(f"\n[bold]Same page[/bold] {_text(plan.page, '')}", highlight=False)
    for entity_id in entities:
        verb = "keep " if entity_id == plan.survivor else ("join " if dry_run else "joined")
        for _, item_id, source, title in (s for s in saves if s.entity_id == entity_id):
            console.print(
                f"   {verb} #{item_id} {_text(title, '(no title)')} [dim]({source})[/dim]",
                highlight=False,
            )


_GROQ_HELP = (
    "Create a free key at console.groq.com (API Keys) and add it to .env as "
    "[bold]GROQ_API_KEY=gsk_...[/bold]"
)


@app.command("briefs")
def briefs_command(
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Only show which briefs would be written: nothing is sent."),
    ] = False,
    topic: Annotated[
        int | None,
        typer.Option("--topic", help="Write this topic's brief now (its id in `kipple clusters`)."),
    ] = None,
    every: Annotated[
        bool,
        typer.Option("--all", help="Rewrite every topic's brief (after editing prompts/brief_*)."),
    ] = False,
) -> None:
    """Write topic briefs with Groq's free plan: for topics without one, or that gained items.

    A brief is rewritten once BRIEF_MIN_NEW items (3) joined its topic. --topic rewrites one now,
    --all every one; a brief whose items and prompts did not change is left as it is.
    """
    if every and topic is not None:
        console.print("[bold]--all[/bold] and [bold]--topic[/bold] can't be combined.")
        raise typer.Exit(2)
    settings = get_settings()
    if dry_run:
        with _session() as session:
            states = topic_briefs.topic_states(session)
        _print_brief_plan(states, settings.brief_min_new, topic, every)
        return
    with _session_factory() as factory:
        try:
            report = topic_briefs.write_briefs(
                factory,
                topic_briefs.build_brief_llm(settings),
                settings.prompts_dir,
                max_items=settings.brief_max_items,
                min_new=settings.brief_min_new,
                topic=topic,
                every=every,
                on_wait=_print_brief_wait,
                on_result=_print_brief_result,
            )
        except (topic_briefs.BriefError, FileNotFoundError) as exc:
            console.print(f"[red]Nothing was written:[/red] {exc}")
            raise typer.Exit(1) from exc
    _print_briefs_summary(report)
    if report.stopped or any(r.outcome == "failed" for r in report.results):
        raise typer.Exit(1)


def _print_brief_plan(
    states: list[topic_briefs.TopicState], min_new: int, topic: int | None, every: bool
) -> None:
    if not states:
        console.print("There are no topics yet. Run [bold]kipple cluster[/bold] first.")
        return
    table = Table(title="Topic briefs")
    table.add_column("#", justify="right")
    table.add_column("topic", style="bold")
    table.add_column("items", justify="right")
    table.add_column("brief")
    table.add_column("next run")
    for s in states:
        if s.brief_at is None:
            now = "none yet"
        else:
            now = f"version {s.versions}, {s.brief_at:%Y-%m-%d}"
            if s.new_since:
                now += f", {s.new_since} new item(s) since"
        if topic is not None:
            writes = s.cluster_id == topic
        else:
            writes = every or s.reason(min_new) is not None
        table.add_row(
            str(s.cluster_id),
            _text(s.label),
            str(len(s.members)),
            now,
            "[green]writes it[/green]" if writes else "[dim]up to date[/dim]",
        )
    console.print(table)
    console.print("[yellow]preview only: nothing was sent or saved[/yellow]")


def _print_brief_wait(seconds: float) -> None:
    console.print(f"[dim]Groq's per-minute limit: waiting {seconds:.0f} s...[/dim]")


def _print_brief_result(r: topic_briefs.BriefResult) -> None:
    name = f"#{r.cluster_id} {_text(r.label)} ({r.size} items)"
    if r.outcome == "written":
        tokens = "from cache" if r.cache_hit else f"{r.input_tokens}+{r.output_tokens} tokens"
        console.print(f"[green]written[/green]   {name}  [dim]{tokens}[/dim]")
        if r.dropped:
            console.print(f"          [yellow]{r.dropped} point(s) left out: no item behind them")
    elif r.outcome == "unchanged":
        console.print(f"[dim]unchanged[/dim] {name}  [dim]same items and prompts as before[/dim]")
    elif r.outcome == "changed":
        console.print(f"[yellow]skipped[/yellow]   {name}: the topic changed meanwhile; run again")
    else:
        console.print(f"[red]failed[/red]    {name}: {_text(r.error, 'unknown error')}")


def _print_briefs_summary(report: topic_briefs.BriefsReport) -> None:
    outcomes = Counter(r.outcome for r in report.results)
    tokens_in, tokens_out = report.tokens
    console.print(
        f"\n[bold]{outcomes['written']} written[/bold], {outcomes['unchanged']} unchanged, "
        f"{outcomes['failed'] + outcomes['changed']} not written, "
        f"{report.up_to_date} already up to date   "
        f"[dim]{report.model}, {tokens_in}+{tokens_out} tokens (free plan)[/dim]"
    )
    if not report.results and not report.up_to_date:
        console.print("There are no topics yet. Run [bold]kipple cluster[/bold] first.")
    if report.stopped:
        console.print(f"[red]Stopped:[/red] {_text(report.stopped)}")
        if "API key" in report.stopped:
            console.print(_GROQ_HELP)
        else:
            console.print("Briefs written so far are saved. Run it again later for the rest.")


@app.command("brief")
def brief_command(
    topic: Annotated[int, typer.Argument(help="The topic's id, as `kipple clusters` shows it.")],
) -> None:
    """Print a topic's latest brief as markdown."""
    with _session() as session:
        found = topic_briefs.latest_content(session, topic)
        exists = found is not None or session.get(Cluster, topic) is not None
    if found is None:
        console.print(
            f"Topic #{topic} has no brief yet. Run [bold]kipple briefs[/bold] to write it."
            if exists
            else f"There is no topic #{topic}. [bold]kipple clusters[/bold] lists them."
        )
        raise typer.Exit(1)
    content, versions = found
    typer.echo(content, nl=False)
    if versions > 1:
        typer.echo(f"\n(version {versions}; the {versions - 1} older one(s) are kept)", err=True)


@app.command()
def serve(
    host: Annotated[str | None, typer.Option(help="Defaults to API_HOST from .env")] = None,
    port: Annotated[int | None, typer.Option(help="Defaults to API_PORT from .env")] = None,
    reload: Annotated[bool, typer.Option(help="Auto-reload on code changes (dev)")] = False,
) -> None:
    """Run Kipple's local page and the HTTP API (POST /capture; docs at /docs)."""
    import uvicorn

    settings = get_settings()
    host = host or settings.api_host
    port = port or settings.api_port
    shown = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    console.print(
        f"Open [bold]http://{shown}:{port}[/bold] in your browser. Ctrl+C stops it.",
        highlight=False,
    )
    uvicorn.run(
        "backlog_brain.api:create_app",
        factory=True,
        host=host,
        port=port,
        reload=reload,
        log_level=settings.log_level.lower(),
    )


@app.command("mcp")
def mcp_command(
    http: Annotated[
        bool, typer.Option("--http", help="Serve over HTTP on 127.0.0.1 (for testing), not stdio")
    ] = False,
    port: Annotated[int, typer.Option(help="The port for --http")] = 8765,
    check: Annotated[
        bool,
        typer.Option("--check", help="Don't serve: list the tools, show the topics, run a search"),
    ] = False,
    query: Annotated[
        str, typer.Option(help="What --check searches for")
    ] = "running language models on a laptop",
) -> None:
    """Kipple's MCP server for Claude Code. Claude Code starts it by itself (see docs/SPEC.md)."""
    from backlog_brain import mcp_server

    settings = get_settings()
    if check:
        _mcp_check(settings, query)
        return
    if http:
        console.print(
            f"MCP over HTTP at [bold]http://127.0.0.1:{port}/mcp[/bold], reachable from this "
            "computer only. Ctrl+C stops it.",
            highlight=False,
        )
    # In stdio mode stdout belongs to the protocol: print nothing before or while serving.
    mcp_server.serve(settings, http=http, port=port)


def _mcp_check(settings: Settings, query: str) -> None:
    """Talk to the server in-process, the way Claude Code would, and show what it answers."""
    import anyio
    from mcp import Client

    from backlog_brain import mcp_server

    with _session_factory() as factory:
        server = mcp_server.build_server(factory, settings, mcp_server.local_embedder(settings))

        async def run() -> tuple[Any, Any, Any]:
            async with Client(server) as client:
                tools = await client.list_tools()
                topics = await client.call_tool("list_clusters", {})
                found = await client.call_tool("search_backlog", {"query": query, "limit": 8})
                return tools, topics, found

        tools, topics, found = anyio.run(run)

    console.print(
        f"[bold]{len(tools.tools)} tools:[/bold] " + ", ".join(t.name for t in tools.tools)
    )
    if topics.is_error or found.is_error:
        for result in (topics, found):
            for block in result.content:
                console.print(f"[red]{getattr(block, 'text', block)}[/red]", highlight=False)
        raise typer.Exit(1)
    data = topics.structured_content or {}
    console.print(
        f"[bold]{len(data.get('topics', []))} topics[/bold], {data.get('total_items')} items "
        f"({data.get('done_items')} done, {data.get('not_read_yet')} not read yet)"
    )
    results = (found.structured_content or {}).get("results", [])
    console.print(f'[bold]Search[/bold] "{query}": {len(results)} found', highlight=False)
    for hit in results:
        console.print(
            f"  {hit['id']:>4}  {escape(f'[{hit["matched"]:>7}]')}  {escape(hit['title'][:80])}"
            f"  [dim]{escape(hit.get('topic') or '')}[/dim]",
            highlight=False,
        )
    note = (found.structured_content or {}).get("note")
    if note:
        console.print(f"[yellow]{note}[/yellow]", highlight=False)


if __name__ == "__main__":
    app()
