"""Phase 5: the MCP server, called the way Claude Code calls it (docs/SPEC.md §12, D44, D45).

Every test talks to the server through the SDK's in-process client: no network, no LLM, and a
fake embedding model.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Any

import anyio
import pytest
from mcp import Client
from mcp.types import CallToolResult
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker
from typer.testing import CliRunner

from backlog_brain import jobs, mcp_server
from backlog_brain.briefs import write_briefs
from backlog_brain.capture import API_JOB_PRIORITY
from backlog_brain.cli import app
from backlog_brain.config import PROJECT_ROOT, Settings, get_settings
from backlog_brain.db import make_engine, make_session_factory
from backlog_brain.mcp_server import CONTENT_CHUNK, build_server, render_brief
from backlog_brain.models import Source
from tests.conftest import scalar
from tests.fakes import FakeLLM
from tests.test_web import MODEL, Shelf

pytestmark = pytest.mark.db

TOOLS = {
    "search_backlog",
    "list_clusters",
    "get_brief",
    "get_item",
    "mark_status",
    "add_to_backlog",
}


class KeyedEmbedder:
    """Points every text that mentions agents one way and everything else another."""

    model_name = MODEL
    dim = 3

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls = 0

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls += 1
        if self.fail:
            raise OSError("model not in the local cache")
        return [[1.0, 0.0, 0.0] if "agent" in t.lower() else [0.0, 1.0, 0.0] for t in texts]


def settings_for(db_url: str) -> Settings:
    return Settings(database_url=db_url, embedding_model=MODEL)


@pytest.fixture
def server(session_factory: sessionmaker[Session], db_url: str):
    return build_server(session_factory, settings_for(db_url), KeyedEmbedder())


@pytest.fixture
def shelf(session_factory: sessionmaker[Session]) -> Shelf:
    return Shelf(session_factory)


def call(server: Any, tool: str, args: dict[str, Any] | None = None) -> CallToolResult:
    async def go() -> CallToolResult:
        async with Client(server) as client:
            return await client.call_tool(tool, args or {})

    return anyio.run(go)


def data(result: CallToolResult) -> dict[str, Any]:
    assert not result.is_error, text_of(result)
    assert result.structured_content is not None
    return result.structured_content


def text_of(result: CallToolResult) -> str:
    return "\n".join(getattr(block, "text", "") for block in result.content)


# ---------------------------------------------------------------------------- tools


def test_it_offers_six_tools_and_marks_the_read_only_ones(server) -> None:
    async def go():
        async with Client(server) as client:
            return await client.list_tools()

    tools = {tool.name: tool for tool in anyio.run(go).tools}
    assert set(tools) == TOOLS
    for name in ("search_backlog", "list_clusters", "get_brief", "get_item"):
        assert tools[name].annotations.read_only_hint is True
    for name in ("mark_status", "add_to_backlog"):
        assert tools[name].annotations.read_only_hint is False
    assert "save" in tools["add_to_backlog"].description.lower()


def test_search_returns_cards_best_first(server, shelf: Shelf) -> None:
    agents, agents_e = shelf.add(title="Building agents", note="for the talk")
    _, pasta_e = shelf.add(title="Cooking pasta")
    video, _ = shelf.add(source=Source.YOUTUBE, title="Agents explained")
    shelf.topic("Agents", [agents_e])
    with shelf.factory.begin() as s:  # the shelf points every item the agents way
        s.execute(
            text("UPDATE embeddings SET vector = '[0,1,0]' WHERE entity_id = :e"), {"e": pasta_e}
        )

    found = data(call(server, "search_backlog", {"query": "agents"}))
    results = found["results"]
    assert [r["id"] for r in results] == [agents, video]
    first = results[0]
    assert first["kind"] == "Chrome bookmark"
    assert first["status"] == "to do"
    assert first["topic"] == "Agents"
    assert first["your_notes"] == ["for the talk"]
    assert first["saved_from"] == ["Chrome bookmark"]
    assert first["matched"] == "both"
    assert results[1]["kind"] == "YouTube video"
    assert found["note"] is None

    only_videos = data(call(server, "search_backlog", {"query": "agents", "source": "youtube"}))
    assert [r["id"] for r in only_videos["results"]] == [video]


def test_search_falls_back_to_words_when_the_model_cannot_load(
    session_factory, db_url: str, shelf: Shelf
) -> None:
    embedder = KeyedEmbedder(fail=True)
    server = build_server(session_factory, settings_for(db_url), embedder)
    item, _ = shelf.add(title="Building agents")
    for _ in range(2):
        found = data(call(server, "search_backlog", {"query": "agents"}))
        assert [r["id"] for r in found["results"]] == [item]
        assert "words only" in found["note"]
    assert embedder.calls == 1  # it stops trying after the first failure


def test_list_clusters_counts_topics_and_their_briefs(
    server, shelf: Shelf, session_factory
) -> None:
    _, a = shelf.add(title="Agents one")
    _, b = shelf.add(title="Agents two")
    shelf.add(title="Loose one")
    shelf.add(title="Waiting", enriched=False, embedded=False, queued=True)
    topic = shelf.topic("Agents", [a, b], "About agents.")
    before = data(call(server, "list_clusters"))
    assert before["topics"][0]["brief_written_on"] is None

    write_briefs(session_factory, FakeLLM(), PROJECT_ROOT / "prompts", max_items=25, min_new=3)
    after = data(call(server, "list_clusters"))
    assert after["topics"] == [
        {
            "id": topic,
            "name": "Agents",
            "description": "About agents.",
            "items": 2,
            "done": 0,
            "minutes_left": 10,
            "sources": {"chrome": 2},
            "brief_written_on": after["topics"][0]["brief_written_on"],
            "brief_versions": 1,
        }
    ]
    assert after["topics"][0]["brief_written_on"] is not None
    assert (after["total_items"], after["not_in_a_topic"], after["not_read_yet"]) == (4, 1, 1)


def test_get_brief_cites_item_ids(server, shelf: Shelf, session_factory) -> None:
    one, one_e = shelf.add(title="Agents one")
    two, two_e = shelf.add(title="Agents two")
    topic = shelf.topic("Agents", [two_e, one_e])
    assert "no brief yet" in text_of(call(server, "get_brief", {"cluster": topic}))

    write_briefs(session_factory, FakeLLM(), PROJECT_ROOT / "prompts", max_items=25, min_new=3)
    brief = text_of(call(server, "get_brief", {"cluster": topic}))
    assert brief.startswith(f"# Agents (topic {topic})")
    assert "Brief version 1" in brief
    assert "These items explain how to run background jobs on Postgres." in brief
    assert f"(items {two}, {one})" in brief
    assert f"- item {two}, Agents two: It has the full worked example." in brief


def test_get_brief_of_an_unknown_topic_is_an_error(server) -> None:
    result = call(server, "get_brief", {"cluster": 999})
    assert result.is_error
    assert "no topic 999" in text_of(result)


def test_get_item_reads_long_text_in_parts(server, shelf: Shelf) -> None:
    body = "a" * CONTENT_CHUNK + "b" * CONTENT_CHUNK + "c" * 100
    item, _ = shelf.add(title="Long chat", content=body)
    first = data(call(server, "get_item", {"item_id": item}))
    assert first["title"] == "Long chat"
    assert first["content"] == "a" * CONTENT_CHUNK
    assert (first["content_to"], first["content_length"], first["more_content"]) == (
        CONTENT_CHUNK,
        len(body),
        True,
    )
    last = data(call(server, "get_item", {"item_id": item, "content_from": 2 * CONTENT_CHUNK}))
    assert last["content"] == "c" * 100
    assert last["more_content"] is False
    past = data(call(server, "get_item", {"item_id": item, "content_from": 10**6}))
    assert (past["content"], past["more_content"]) == (None, False)
    assert call(server, "get_item", {"item_id": 999}).is_error


def test_mark_status_changes_it_once_and_keeps_the_note(server, shelf: Shelf, db: Engine) -> None:
    item, _ = shelf.add(title="Agents one")
    done = data(call(server, "mark_status", {"item_id": item, "status": "done", "note": "great"}))
    assert (done["status"], done["changed"]) == ("done", True)
    again = data(call(server, "mark_status", {"item_id": item, "status": "done"}))
    assert again["changed"] is False
    assert scalar(db, "SELECT status FROM items WHERE id = :i", i=item) == "consumed"
    payload = scalar(
        db, "SELECT payload FROM events WHERE type = 'status_changed' AND item_id = :i", i=item
    )
    assert payload == {"from": "saved", "to": "consumed", "note": "great"}
    assert scalar(db, "SELECT actor FROM events WHERE type = 'status_changed'") == "mcp"
    assert scalar(db, "SELECT why_saved FROM items WHERE id = :i", i=item) is None
    assert call(server, "mark_status", {"item_id": 999, "status": "done"}).is_error


def test_add_to_backlog_saves_a_link_once(server, db: Engine) -> None:
    args = {"url": "https://example.com/post?utm_source=x", "note": "for the talk"}
    first = data(call(server, "add_to_backlog", args))
    assert (first["created"], first["status"]) == (True, "to do")
    assert "kipple worker" in first["next_step"]
    again = data(call(server, "add_to_backlog", args))
    assert (again["created"], again["item_id"]) == (False, first["item_id"])

    row = (
        scalar(db, "SELECT source FROM items WHERE id = :i", i=first["item_id"]),
        scalar(db, "SELECT why_saved FROM items WHERE id = :i", i=first["item_id"]),
        scalar(db, "SELECT actor FROM events WHERE type = 'captured'"),
        scalar(db, "SELECT priority FROM jobs WHERE kind = :k", k=jobs.ENRICH),
    )
    assert row == ("manual", "for the talk", "mcp", API_JOB_PRIORITY)


def test_add_to_backlog_saves_a_note_without_a_link(server, db: Engine) -> None:
    args = {"title": "RAG chat", "content": "We compared chunk sizes.", "note": "revisit"}
    saved = data(call(server, "add_to_backlog", args))
    assert saved["created"] is True
    item = saved["item_id"]
    assert scalar(db, "SELECT url IS NULL AND canonical_url IS NULL FROM items") is True
    assert scalar(db, "SELECT raw_content FROM items WHERE id = :i", i=item) == (
        "We compared chunk sizes."
    )
    assert data(call(server, "add_to_backlog", args))["created"] is False  # same note again

    card = data(call(server, "get_item", {"item_id": item}))
    assert (card["kind"], card["url"], card["your_notes"]) == ("Note", None, ["revisit"])


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({"url": "https://example.com/a", "content": "x"}, "content is only for a note"),
        ({"title": "No text"}, "needs its text"),
        ({"content": "No title"}, "needs a title"),
        ({"url": "ftp://example.com/a"}, "unsupported scheme"),
    ],
)
def test_add_to_backlog_explains_what_it_cannot_save(server, args, message, db: Engine) -> None:
    result = call(server, "add_to_backlog", args)
    assert result.is_error
    assert message in text_of(result)
    assert scalar(db, "SELECT count(*) FROM items") == 0


def test_tools_say_when_the_database_is_down(db_url: str) -> None:
    engine = make_engine("postgresql+psycopg://nobody:nothing@127.0.0.1:1/none")
    try:
        server = build_server(make_session_factory(engine), settings_for(db_url), KeyedEmbedder())
        result = call(server, "list_clusters")
    finally:
        engine.dispose()
    assert result.is_error
    assert "Docker Desktop" in text_of(result)


def test_render_brief_lists_sections_with_items() -> None:
    from datetime import UTC, datetime

    from backlog_brain import library

    topic = library.Topic(
        id=3, number=1, label="Agents", description=None, count=2, done=0,
        minutes_left=0, sources={}, parts=[],
    )  # fmt: skip
    brief = library.TopicBrief(
        id=1, version=2, written_at=datetime(2026, 12, 13, tzinfo=UTC), model="m", count=2,
        new_since=1, overview="Overview.",
        key_ideas=[library.BriefPoint(text="Idea.", items=[7])],
        agreements=[], disagreements=[],
        read_in_full=[library.BriefPick(item=7, reason="Worked example.")], skip=[],
        refs=[library.BriefRef(item_id=7, title="Seven", url=None, rank=1)],
    )  # fmt: skip
    rendered = render_brief(topic, brief)
    assert "1 items joined the topic since" in rendered
    assert "- Idea. (item 7)" in rendered
    assert "- item 7, Seven: Worked example." in rendered
    assert "Where they agree" not in rendered


# ---------------------------------------------------------------------------- the command


@pytest.fixture
def runner(db: Engine, db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[CliRunner]:
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("EMBEDDING_MODEL", MODEL)
    monkeypatch.setattr(mcp_server, "local_embedder", lambda settings: KeyedEmbedder())
    get_settings.cache_clear()
    yield CliRunner()
    get_settings.cache_clear()


def test_check_lists_tools_and_runs_a_search(runner: CliRunner, shelf: Shelf) -> None:
    shelf.add(title="Building agents")
    result = runner.invoke(app, ["mcp", "--check", "--query", "agents"])
    assert result.exit_code == 0, result.output
    assert "6 tools:" in result.output
    assert "0 topics" in result.output
    assert '"agents": 1 found' in result.output
    assert "Building agents" in result.output


def test_check_says_when_the_database_is_down(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://nobody:nothing@127.0.0.1:1/none")
    get_settings.cache_clear()
    result = runner.invoke(app, ["mcp", "--check"])
    assert result.exit_code == 1
    assert "Docker Desktop" in result.output


def test_a_note_card_has_no_link(db: Engine, session_factory) -> None:
    from backlog_brain import library
    from backlog_brain.capture import CaptureRequest, capture

    with session_factory.begin() as s:
        saved = capture(
            s,
            CaptureRequest(url=None, source=Source.MANUAL, title="A note", raw_content="Text."),
            actor="test",
        )
    with session_factory() as s:
        card = library.cards(s, MODEL, [saved.item_id])[saved.item_id]
    assert (card.url, card.site, card.title) == (None, "", "A note")
    assert scalar(db, "SELECT count(*) FROM entities WHERE canonical_url IS NULL") == 1
    with pytest.raises(Exception, match="ck_items_url_or_note"), session_factory.begin() as s:
        s.execute(text("UPDATE items SET source = 'chrome' WHERE id = :i"), {"i": saved.item_id})
