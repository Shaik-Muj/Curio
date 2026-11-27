"""Claude export importer (SPEC §7, D18-D21). Fixtures are synthetic."""

from __future__ import annotations

import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from backlog_brain.importers import ImportRecord, Skipped, parse_claude_conversations, run_import
from backlog_brain.models import Source
from tests.conftest import scalar

CHAT_A = "https://claude.ai/chat/11111111-1111-4111-8111-111111111111"


@pytest.fixture(scope="module")
def export(fixtures_dir: Path) -> Path:
    return fixtures_dir / "claude" / "conversations.json"


@pytest.fixture(scope="module")
def newer_export(fixtures_dir: Path) -> Path:
    return fixtures_dir / "claude" / "conversations_newer.json"


def parsed(path: Path) -> dict[str, ImportRecord]:
    return {
        r.url.rsplit("/", 1)[-1][:8]: r
        for r in parse_claude_conversations(path)
        if isinstance(r, ImportRecord)
    }


# --------------------------------------------------------------------------- parser


def test_every_conversation_becomes_a_record(export: Path) -> None:
    items = list(parse_claude_conversations(export))
    assert len([r for r in items if isinstance(r, ImportRecord)]) == 5  # including the empty one
    assert [s.reason for s in items if isinstance(s, Skipped)] == ["conversation without uuid"]


def test_conversation_only_transcript(export: Path) -> None:
    record = parsed(export)["11111111"]
    assert record.url == CHAT_A
    assert record.title == "Postgres job queues"
    assert record.raw_content == (
        "User:\n"
        "How do I build a job queue on Postgres?\n"
        "\n"
        "Claude:\n"
        "[Claude used: Bash x1, Read x1, message_compose_v1 x1]\n"
        "Use SELECT ... FOR UPDATE SKIP LOCKED.\n"
        "[Claude used: Bash x1]\n"
        "Done.\n"
        "[image]"
    )
    # tool outputs, thinking and injected system text never reach raw_content
    for hidden in ("SECRET_TOKEN", "must not appear", "locking strategies", "current date"):
        assert hidden not in record.raw_content
    assert record.saved_at == datetime(2026, 11, 1, 10, tzinfo=UTC)
    assert record.source_updated_at == datetime(2026, 11, 1, 10, 5, tzinfo=UTC)
    assert record.meta["tools"] == {"Bash": 2, "Read": 1, "message_compose_v1": 1}
    assert record.meta["messages"] == 2


def test_untitled_chat_uses_first_user_message(export: Path) -> None:
    title = parsed(export)["22222222"].title
    assert title == (
        "I'm comparing pgvector, Qdrant and Weaviate for a small personal knowledge base…"
    )
    assert title is not None
    assert len(title) <= 80


def test_empty_chat_is_kept_with_a_placeholder_title(export: Path) -> None:
    record = parsed(export)["33333333"]
    assert record.title == "Untitled chat (2026-11-03)"
    assert record.raw_content is None


def test_only_the_current_branch_is_rendered(export: Path) -> None:
    record = parsed(export)["44444444"]
    assert record.raw_content == (
        "User:\nQuestion one\n\nClaude:\nAnswer one\n\n"
        "User:\nSecond follow-up (current)\n\nClaude:\nAnswer to the current follow-up"
    )
    assert record.meta["branches"] == 2


def test_current_leaf_field_wins_when_present(export: Path, tmp_path: Path) -> None:
    data = json.loads(export.read_text(encoding="utf-8"))
    branching = next(c for c in data if c.get("name") == "Branching chat")
    branching["current_leaf_message_uuid"] = "d4"
    path = tmp_path / "conversations.json"
    path.write_text(json.dumps([branching]), encoding="utf-8")
    assert "abandoned edit" in (parsed(path)["44444444"].raw_content or "")


def test_legacy_export_without_blocks_or_parents(export: Path) -> None:
    record = parsed(export)["55555555"]
    assert record.raw_content == "User:\nOld question\n[attached: notes.txt]\n\nClaude:\nOld answer"
    assert "private notes" not in record.raw_content  # attachment contents are not imported


def test_zip_input(export: Path, tmp_path: Path) -> None:
    archive = tmp_path / "conversations-000.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.write(export, "conversations.json")
    assert parsed(archive).keys() == parsed(export).keys()


@pytest.mark.parametrize("content", ['{"not": "a list"}', "not json"])
def test_rejects_files_that_are_not_exports(tmp_path: Path, content: str) -> None:
    path = tmp_path / "conversations.json"
    path.write_text(content, encoding="utf-8")
    # json.JSONDecodeError is a ValueError too
    with pytest.raises(ValueError, match=r"expected a JSON list|Expecting value"):
        list(parse_claude_conversations(path))


# --------------------------------------------------------------------------- database


def run(factory: sessionmaker[Session], path: Path):
    with factory.begin() as s:
        report = run_import(
            s,
            importer="claude",
            source=Source.CLAUDE,
            path=str(path),
            records=parse_claude_conversations(path),
            refresh_from_source=True,
        )
    return (report.seen, report.created, report.existing, report.updated, report.skipped)


@pytest.mark.db
def test_import_is_idempotent(session_factory, db: Engine, export: Path) -> None:
    assert run(session_factory, export) == (6, 5, 0, 0, 1)
    assert run(session_factory, export) == (6, 0, 5, 0, 1)
    assert scalar(db, "SELECT count(*) FROM items WHERE source = 'claude'") == 5
    assert scalar(db, "SELECT count(*) FROM jobs") == 5
    assert scalar(db, "SELECT count(*) FROM events WHERE type = 'source_updated'") == 0


@pytest.mark.db
def test_newer_export_updates_chat_and_requeues_enrichment(
    session_factory, db: Engine, export: Path, newer_export: Path
) -> None:
    run(session_factory, export)
    with db.begin() as conn:  # pretend the worker already enriched everything
        conn.execute(text("UPDATE jobs SET status = 'done'"))
        conn.execute(
            text("UPDATE items SET why_saved = 'my note', status = 'consumed' WHERE url = :u"),
            {"u": CHAT_A},
        )

    # A gained messages and a new name; B is unchanged; F is new
    assert run(session_factory, newer_export) == (3, 1, 1, 1, 0)
    row = scalar(db, "SELECT title FROM items WHERE url = :u", u=CHAT_A)
    assert row == "Postgres job queues (SKIP LOCKED)"
    content = scalar(db, "SELECT raw_content FROM items WHERE url = :u", u=CHAT_A)
    assert isinstance(content, str)
    assert content.endswith("User:\nWhat about retries?\n\nClaude:\nExponential backoff.")
    # user-owned fields are untouched
    assert scalar(db, "SELECT why_saved FROM items WHERE url = :u", u=CHAT_A) == "my note"
    assert scalar(db, "SELECT status FROM items WHERE url = :u", u=CHAT_A) == "consumed"
    # entity title follows, event logged, enrichment re-queued for A (and queued for new F)
    assert (
        scalar(
            db,
            "SELECT e.title FROM entities e JOIN items i ON i.entity_id = e.id WHERE i.url = :u",
            u=CHAT_A,
        )
        == "Postgres job queues (SKIP LOCKED)"
    )
    assert scalar(db, "SELECT payload->'changed' FROM events WHERE type = 'source_updated'") == [
        "title",
        "raw_content",
    ]
    assert scalar(db, "SELECT count(*) FROM jobs WHERE status = 'queued'") == 2


@pytest.mark.db
def test_older_export_never_overwrites_newer_content(
    session_factory, db: Engine, export: Path, newer_export: Path
) -> None:
    run(session_factory, newer_export)
    assert run(session_factory, export) == (6, 3, 2, 0, 1)  # C, D, E new; A, B older/unchanged
    assert scalar(db, "SELECT title FROM items WHERE url = :u", u=CHAT_A) == (
        "Postgres job queues (SKIP LOCKED)"
    )
    assert scalar(db, "SELECT count(*) FROM events WHERE type = 'source_updated'") == 0


@pytest.mark.db
def test_without_refresh_flag_nothing_is_overwritten(
    session_factory, db: Engine, export: Path, newer_export: Path
) -> None:
    """Other importers keep the never-overwrite rule (refresh_from_source defaults to False)."""
    with session_factory.begin() as s:
        run_import(s, importer="claude", source=Source.CLAUDE, path="x",
                   records=parse_claude_conversations(export))  # fmt: skip
    with session_factory.begin() as s:
        report = run_import(s, importer="claude", source=Source.CLAUDE, path="x",
                            records=parse_claude_conversations(newer_export))  # fmt: skip
    assert report.updated == 0
    assert scalar(db, "SELECT title FROM items WHERE url = :u", u=CHAT_A) == "Postgres job queues"
