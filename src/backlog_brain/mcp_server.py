"""Phase 5: Kipple as an MCP server, so Claude Code can use the library (SPEC §12, D44, D45).

Claude Code starts `kipple mcp` itself and talks to it over stdin/stdout. Six tools, each a thin
layer over code the page and the CLI already use:

    search_backlog   search.search(): by meaning and by words
    list_clusters    the topics, with counts and their briefs' dates
    get_brief        a topic's latest brief, citing item ids
    get_item         one item: its card, the user's note and a slice of its text
    mark_status      library.set_status(): to do, done or archived
    add_to_backlog   capture.capture(): a link, or a note without one

Nothing here calls Claude, Groq or the web: a new save is queued for the worker, which reads it
later. stdout belongs to the protocol, so nothing else may print to it.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import date
from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from backlog_brain import __version__, library
from backlog_brain.capture import API_JOB_PRIORITY, CaptureRequest, InvalidNoteError, capture
from backlog_brain.config import Settings
from backlog_brain.embeddings import Embedder
from backlog_brain.models import Brief, Item, ItemStatus, Source
from backlog_brain.search import clean_query, query_text, search
from backlog_brain.urls import InvalidURLError

ACTOR = "mcp"
DEFAULT_HTTP_PORT = 8765
CONTENT_CHUNK = 8_000  # characters of an item's text per get_item call
MAX_RESULTS = 25
WORKER_COMMAND = "uv run kipple worker --once"

INSTRUCTIONS = """\
Kipple is the user's personal library of things they saved to read or watch later: YouTube
videos, Chrome bookmarks, X posts, their own Claude chats, and links or notes they added. Each
saved thing has a short summary and tags, and similar things are grouped into topics, most with
a written brief.

Use these tools when the user asks what they saved about something, wants to pick what to read
or watch next, asks about one of their topics, or asks to save something for later ("save this
to Kipple"). Search before answering from memory, and only describe items the tools returned.
Item ids and topic ids come from the tools; mention titles to the user, not ids.

To save the current chat, call add_to_backlog without a url: a short title, and content that
records what the chat covered in enough detail to be useful later. Only pass `note` when the user
said in their own words why they want it."""

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
WRITES = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)

KINDS = {
    "youtube": "YouTube video",
    "chrome": "Chrome bookmark",
    "x": "X post",
    "claude": "Claude chat",
    "manual": "Saved link",
}
STATUS_NAMES = {"saved": "to do", "triaged": "to do", "consumed": "done", "archived": "archived"}
STATUS_IN = {
    "to_do": ItemStatus.SAVED,
    "done": ItemStatus.CONSUMED,
    "archived": ItemStatus.ARCHIVED,
}

SourceName = Literal["youtube", "chrome", "x", "claude", "manual"]


# ---------------------------------------------------------------------------- answers


class ItemCard(BaseModel):
    id: int
    title: str
    kind: str = Field(description="YouTube video, Chrome bookmark, X post, Claude chat, ...")
    url: str | None = Field(description="None for a note saved without a link")
    status: str = Field(description="'to do', 'done' (read or watched) or 'archived'")
    summary: str | None = Field(description="Written by AI from the item itself")
    tags: list[str]
    minutes: int | None = Field(description="Estimated minutes to read or watch")
    topic_id: int | None
    topic: str | None
    saved_on: date = Field(description="When it was first saved")
    saved_from: list[str] = Field(
        description="Every place it was saved from; one card even when saved more than once"
    )
    your_notes: list[str] = Field(
        description="The user's own words on why they saved it, one per save that had a note"
    )


class SearchHit(ItemCard):
    matched: Literal["meaning", "words", "both"]


class SearchResults(BaseModel):
    query: str
    results: list[SearchHit]
    note: str | None = None


class TopicInfo(BaseModel):
    id: int
    name: str
    description: str | None
    items: int
    done: int
    minutes_left: int = Field(description="Estimated minutes of the items not done yet")
    sources: dict[str, int] = Field(description="Items per source: youtube, chrome, x, ...")
    brief_written_on: date | None = Field(description="None: the topic has no brief yet")
    brief_versions: int


class Topics(BaseModel):
    topics: list[TopicInfo] = Field(description="Largest first")
    total_items: int
    done_items: int
    not_in_a_topic: int = Field(description="Read items that fit no topic")
    not_read_yet: int = Field(description="Items the worker has not read yet")


class ItemDetails(ItemCard):
    why_saved_guess: str | None = Field(description="AI's guess, not the user's words")
    content: str | None = Field(description="A slice of the item's text (transcript, article...)")
    content_from: int
    content_to: int
    content_length: int
    more_content: bool = Field(description="True: call again with content_from=content_to")


class StatusChange(BaseModel):
    item_id: int
    title: str
    status: str
    changed: bool


class Saved(BaseModel):
    item_id: int
    created: bool = Field(description="False: it was already in the library")
    status: str
    next_step: str


# ---------------------------------------------------------------------------- helpers


class QueryEmbedder:
    """Embeds search queries with the local model; after one failure, words only."""

    def __init__(self, embedder: Embedder | None, model: str) -> None:
        self.embedder = embedder
        self.model = model
        self.error: str | None = None if embedder else "no embedding model"

    def __call__(self, query: str) -> list[float] | None:
        if self.embedder is None or self.error is not None:
            return None
        try:
            return self.embedder.embed([query_text(self.model, query)])[0]
        except Exception as exc:  # the model could not be loaded: fall back to words
            self.error = f"{type(exc).__name__}: {exc}"[:200]
            return None


@contextmanager
def _database() -> Iterator[None]:
    try:
        yield
    except OperationalError as exc:
        raise ToolError(
            "Kipple's database is not reachable. It runs in Docker: start Docker Desktop, wait a "
            "few seconds, then try again."
        ) from exc


def _status(value: str) -> str:
    return STATUS_NAMES.get(value, value)


def _card_fields(card: library.Card) -> dict[str, Any]:
    return {
        "id": card.id,
        "title": card.title,
        "kind": KINDS.get(card.source, "Saved link") if card.url else "Note",
        "url": card.url,
        "status": _status(card.status),
        "summary": card.summary,
        "tags": card.tags,
        "minutes": card.minutes,
        "topic_id": card.topic_id,
        "topic": card.topic_label,
        "saved_on": card.saved_at.date(),
        "saved_from": [KINDS.get(source, source) for source in card.sources],
        "your_notes": card.notes,
    }


def _cited(items: Sequence[int]) -> str:
    return f" (item{'s' if len(items) > 1 else ''} {', '.join(map(str, items))})" if items else ""


def render_brief(topic: library.Topic, brief: library.TopicBrief) -> str:
    """A topic's brief as markdown for Claude, citing item ids (the page shows card numbers)."""
    titles = {ref.item_id: ref.title for ref in brief.refs}
    joined = f"; {brief.new_since} items joined the topic since" if brief.new_since else ""
    lines = [
        f"# {topic.label} (topic {topic.id})",
        "",
        f"Brief version {brief.version}, written {brief.written_at.date().isoformat()} from the "
        f"summaries of {brief.count} items{joined}.",
        "",
        brief.overview,
    ]
    for heading, points in (
        ("Key ideas", brief.key_ideas),
        ("Where they agree", brief.agreements),
        ("Where they differ", brief.disagreements),
    ):
        if points:
            lines += ["", f"## {heading}", *(f"- {p.text}{_cited(p.items)}" for p in points)]
    for heading, picks in (
        ("Worth reading in full", brief.read_in_full),
        ("Fine to skip: the summary is enough", brief.skip),
    ):
        if picks:
            lines += [
                "",
                f"## {heading}",
                *(f"- item {p.item}, {titles.get(p.item, '?')}: {p.reason}" for p in picks),
            ]
    lines += ["", "Call get_item with an item id to read one."]
    return "\n".join(lines)


# ---------------------------------------------------------------------------- the server


def build_server(
    session_factory: sessionmaker[Session], settings: Settings, embedder: Embedder | None
) -> MCPServer:
    model = settings.embedding_model
    embed_query = QueryEmbedder(embedder, model)
    server = MCPServer(
        name="kipple",
        title="Kipple",
        instructions=INSTRUCTIONS,
        version=__version__,
        log_level="WARNING",
    )

    @server.tool(annotations=READ_ONLY)
    def search_backlog(
        query: Annotated[str, Field(description="What to look for, in plain words")],
        source: Annotated[
            SourceName | None,
            Field(description="Only this source: youtube, chrome, x, claude (chats) or manual"),
        ] = None,
        status: Annotated[
            Literal["open", "done", "all"],
            Field(description="open: not done yet; done: already read or watched; all"),
        ] = "all",
        limit: Annotated[int, Field(ge=1, le=MAX_RESULTS)] = 10,
    ) -> SearchResults:
        """Search the user's saved library by meaning and by words, best match first.

        Each result is an item's card: title, kind, link, summary, tags, minutes, topic and the
        user's own note. Use get_item for more about one result.
        """
        vector = embed_query(clean_query(query))
        with _database(), session_factory() as session:
            hits = search(
                session,
                query,
                model=model,
                vector=vector,
                source=source,
                status=status,
                limit=limit,
            )
            found = library.cards(session, model, [hit.item_id for hit in hits])
        note = None
        if vector is None and clean_query(query):
            note = (
                "Searched by words only: the meaning model could not be used "
                f"({embed_query.error})."
            )
        return SearchResults(
            query=query,
            results=[
                SearchHit(**_card_fields(found[hit.item_id]), matched=hit.matched)
                for hit in hits
                if hit.item_id in found
            ],
            note=note,
        )

    @server.tool(annotations=READ_ONLY)
    def list_clusters() -> Topics:
        """List the user's topics (groups of similar saved items), largest first.

        For each: its id and name, how many items it has and how many are done, the minutes
        left, and when its brief was written. Use get_brief to read a topic's brief.
        """
        with _database(), session_factory() as session:
            overview = library.overview(session, model)
            briefs = {
                cluster_id: (count, written)
                for cluster_id, count, written in session.execute(
                    select(Brief.cluster_id, func.count(), func.max(Brief.created_at))
                    .where(Brief.cluster_id.is_not(None))
                    .group_by(Brief.cluster_id)
                )
            }
        return Topics(
            topics=[
                TopicInfo(
                    id=t.id,
                    name=t.label,
                    description=t.description,
                    items=t.count,
                    done=t.done,
                    minutes_left=t.minutes_left,
                    sources=t.sources,
                    brief_written_on=briefs[t.id][1].date() if t.id in briefs else None,
                    brief_versions=briefs[t.id][0] if t.id in briefs else 0,
                )
                for t in overview.topics
            ],
            total_items=overview.total,
            done_items=overview.done,
            not_in_a_topic=overview.loose.count,
            not_read_yet=overview.waiting.count,
        )

    @server.tool(annotations=READ_ONLY)
    def get_brief(
        cluster: Annotated[int, Field(description="The topic's id, from list_clusters")],
    ) -> str:
        """Read a topic's latest brief: what its items say together, key ideas, where they agree
        and differ, what is worth reading in full and what is fine to skip. Cites item ids."""
        with _database(), session_factory() as session:
            topic = next((t for t in library.topics(session) if t.id == cluster), None)
            if topic is None:
                raise ToolError(f"There is no topic {cluster}. Call list_clusters to see them.")
            brief = library.topic_brief(session, cluster)
        if brief is None:
            return (
                f"# {topic.label} (topic {topic.id})\n\nThis topic has no brief yet. The user can "
                "write one with `uv run kipple briefs`."
            )
        return render_brief(topic, brief)

    @server.tool(annotations=READ_ONLY)
    def get_item(
        item_id: Annotated[int, Field(description="The item's id, from another tool")],
        content_from: Annotated[
            int, Field(ge=0, description="Where to start reading its text (for long items)")
        ] = 0,
    ) -> ItemDetails:
        """Open one saved item: its card, the user's note, and up to 8,000 characters of its
        text (a transcript, article or chat). Long texts come in parts: see more_content."""
        with _database(), session_factory() as session:
            card = library.cards(session, model, [item_id]).get(item_id)
            if card is None:
                raise ToolError(f"There is no item {item_id}.")
            guess, length, content = session.execute(
                select(
                    Item.why_saved_guess,
                    func.coalesce(func.length(Item.raw_content), 0),
                    func.substr(Item.raw_content, content_from + 1, CONTENT_CHUNK),
                ).where(Item.id == item_id)
            ).one()
        end = min(content_from + CONTENT_CHUNK, length)
        return ItemDetails(
            **_card_fields(card),
            why_saved_guess=guess,
            content=content or None,
            content_from=content_from,
            content_to=max(end, content_from),
            content_length=length,
            more_content=end < length,
        )

    @server.tool(annotations=WRITES)
    def mark_status(
        item_id: Annotated[int, Field(description="The item's id")],
        status: Annotated[
            Literal["to_do", "done", "archived"],
            Field(description="done: read or watched; to_do: not yet; archived: no longer wanted"),
        ],
        note: Annotated[
            str | None, Field(description="Optional: the user's words about it, kept in history")
        ] = None,
    ) -> StatusChange:
        """Mark a saved item as done, to do again, or archived. Only when the user asks.

        If the same thing was saved more than once, every save of it is marked."""
        with _database(), session_factory.begin() as session:
            before = library.cards(session, model, [item_id]).get(item_id)
            card = library.set_status(
                session, model, item_id, STATUS_IN[status], actor=ACTOR, note=note
            )
        if card is None or before is None:
            raise ToolError(f"There is no item {item_id}.")
        return StatusChange(
            item_id=card.id,
            title=card.title,
            status=_status(card.status),
            changed=before.status != card.status,
        )

    @server.tool(annotations=WRITES)
    def add_to_backlog(
        url: Annotated[
            str | None, Field(description="The link to save. Leave out to save a note instead")
        ] = None,
        title: Annotated[
            str | None, Field(description="A short title; required for a note without a link")
        ] = None,
        note: Annotated[
            str | None,
            Field(description="Only the user's own words on why they want it, if they said"),
        ] = None,
        content: Annotated[
            str | None,
            Field(
                description="Only for a note without a link: what to keep, e.g. what this chat "
                "covered, in enough detail to be useful later"
            ),
        ] = None,
    ) -> Saved:
        """Save a link to the user's library, or a note without a link (such as "save this chat
        to Kipple"). Saving the same thing twice is safe. Kipple reads it and writes its summary
        later, when the user runs the worker."""
        url = url.strip() if url and url.strip() else None
        if url and content:
            raise ToolError(
                "content is only for a note without a link. To save a link, leave content out: "
                "Kipple reads the page itself."
            )
        request = CaptureRequest(
            url=url, source=Source.MANUAL, title=title, note=note, raw_content=content
        )
        try:
            with _database(), session_factory.begin() as session:
                result = capture(
                    session, request, actor=ACTOR, job_priority=API_JOB_PRIORITY, log_repeat=True
                )
        except (InvalidURLError, InvalidNoteError) as exc:
            raise ToolError(f"Not saved: {exc}.") from exc
        next_step = (
            f"Saved. Kipple will read it and write its summary the next time the user runs "
            f"`{WORKER_COMMAND}`."
            if result.created
            else "It was already in the library, so nothing new was saved."
        )
        return Saved(
            item_id=result.item_id,
            created=result.created,
            status=_status(result.status),
            next_step=next_step,
        )

    return server


def local_embedder(settings: Settings) -> Embedder:
    """The enrichment model, from the local cache only.

    Never download it here: network I/O belongs to the worker. A model that is not cached yet
    means searching by words only.
    """
    from backlog_brain.embeddings import SentenceTransformerEmbedder

    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
    return SentenceTransformerEmbedder(settings.embedding_model)


def serve(settings: Settings, *, http: bool = False, port: int = DEFAULT_HTTP_PORT) -> None:
    """Run the server: stdio for Claude Code, or streamable HTTP on 127.0.0.1 for testing."""
    from backlog_brain.db import make_engine, make_session_factory

    engine = make_engine(settings.database_url)
    server = build_server(make_session_factory(engine), settings, local_embedder(settings))
    try:
        if http:
            server.run(
                "streamable-http",
                host="127.0.0.1",
                port=port,
                transport_security=TransportSecuritySettings(
                    allowed_hosts=[f"127.0.0.1:{port}", f"localhost:{port}"],
                    allowed_origins=[f"http://127.0.0.1:{port}", f"http://localhost:{port}"],
                ),
            )
        else:
            server.run("stdio")
    finally:
        engine.dispose()
