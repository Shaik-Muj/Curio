"""capture(): the single write path (docs/SPEC.md §5)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from backlog_brain.capture import CaptureRequest, capture
from backlog_brain.models import Entity, Event, Item, Job, Source
from backlog_brain.urls import InvalidURLError
from tests.conftest import scalar

pytestmark = pytest.mark.db

VIDEO = "https://youtube.com/watch?v=dQw4w9WgXcQ"


def save(factory: sessionmaker[Session], url: str, source: Source = Source.MANUAL, **kw):
    with factory.begin() as session:
        return capture(session, CaptureRequest(url=url, source=source, **kw), actor="test")


def test_new_save_creates_item_entity_event_and_job(session_factory, db: Engine) -> None:
    result = save(session_factory, "https://youtu.be/dQw4w9WgXcQ?si=x", title="A video", note="why")
    assert result.created
    assert result.canonical_url == VIDEO

    with session_factory() as s:
        item = s.get_one(Item, result.item_id)
        assert (item.source, item.url, item.canonical_url) == (
            "manual",
            "https://youtu.be/dQw4w9WgXcQ?si=x",
            VIDEO,
        )
        assert (item.title, item.why_saved, item.status, item.tags) == (
            "A video",
            "why",
            "saved",
            [],
        )
        assert s.get_one(Entity, result.entity_id).canonical_url == VIDEO
        event = s.scalars(select(Event)).one()
        assert (event.type, event.actor, event.item_id, event.entity_id) == (
            "captured",
            "test",
            result.item_id,
            result.entity_id,
        )
        assert event.payload["canonical_url"] == VIDEO
        job = s.scalars(select(Job)).one()
        assert (job.kind, job.payload, job.status, job.dedupe_key) == (
            "enrich",
            {"item_id": result.item_id},
            "queued",
            f"enrich:item:{result.item_id}",
        )


def test_resaving_is_idempotent(session_factory, db: Engine) -> None:
    first = save(session_factory, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    again = save(session_factory, "https://youtu.be/dQw4w9WgXcQ?t=10")
    assert not again.created
    assert (again.item_id, again.entity_id) == (first.item_id, first.entity_id)
    assert scalar(db, "SELECT count(*) FROM items") == 1
    assert scalar(db, "SELECT count(*) FROM jobs") == 1
    assert scalar(db, "SELECT count(*) FROM events") == 1  # importer-style: no repeat event


def test_same_url_from_another_source_is_a_new_item_on_the_same_entity(
    session_factory, db: Engine
) -> None:
    manual = save(session_factory, "https://twitter.com/a/status/42", Source.MANUAL)
    from_x = save(session_factory, "https://x.com/A/status/42?s=20", Source.X)
    assert from_x.created
    assert from_x.item_id != manual.item_id
    assert from_x.entity_id == manual.entity_id
    assert scalar(db, "SELECT count(*) FROM entities") == 1
    assert scalar(db, "SELECT count(*) FROM jobs") == 2  # enrichment is per item


def test_resave_fills_blanks_but_never_overwrites(session_factory, db: Engine) -> None:
    first = save(session_factory, "https://example.com/a")
    filled = save(session_factory, "https://example.com/a/", title="Title", note="note 1")
    assert filled.changed == ("title", "why_saved")
    kept = save(session_factory, "https://example.com/a", title="Other", note="note 2")
    assert kept.changed == ()

    with session_factory() as s:
        item = s.get_one(Item, first.item_id)
        assert (item.title, item.why_saved) == ("Title", "note 1")
        recaptured = s.scalars(select(Event).where(Event.type == "recaptured")).all()
    # only the save that changed something is logged (log_repeat=False)
    assert [e.payload["changed"] for e in recaptured] == [["title", "why_saved"]]


def test_log_repeat_records_every_resave_and_keeps_differing_notes(
    session_factory, db: Engine
) -> None:
    save(session_factory, "https://example.com/a", note="first reason")
    with session_factory.begin() as s:
        capture(
            s,
            CaptureRequest(url="https://example.com/a", source=Source.MANUAL, note="new reason"),
            actor="api",
            log_repeat=True,
        )
    with session_factory() as s:
        event = s.scalars(select(Event).where(Event.type == "recaptured")).one()
    assert event.payload == {"url": "https://example.com/a", "changed": [], "note": "new reason"}


def test_earlier_saved_at_wins(session_factory, db: Engine) -> None:
    late = datetime(2024, 6, 1, tzinfo=UTC)
    early = datetime(2020, 1, 1, tzinfo=UTC)
    first = save(session_factory, "https://example.com/a", saved_at=late)
    result = save(session_factory, "https://example.com/a", saved_at=early)
    assert result.changed == ("saved_at",)
    with session_factory() as s:
        assert s.get_one(Item, first.item_id).saved_at == early


def test_invalid_url_writes_nothing(session_factory, db: Engine) -> None:
    with pytest.raises(InvalidURLError):
        save(session_factory, "javascript:alert(1)")
    assert scalar(db, "SELECT count(*) FROM items") == 0
    assert scalar(db, "SELECT count(*) FROM entities") == 0


def test_naive_saved_at_is_rejected(session_factory, db: Engine) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        save(session_factory, "https://example.com/a", saved_at=datetime(2024, 1, 1))  # noqa: DTZ001


def test_nul_bytes_are_stripped(session_factory, db: Engine) -> None:
    result = save(
        session_factory, "https://example.com/a", title="bad\x00title", raw_content="x\x00y"
    )
    with session_factory() as s:
        item = s.get_one(Item, result.item_id)
        assert (item.title, item.raw_content) == ("badtitle", "xy")


def test_merged_entities_are_followed(session_factory, db: Engine) -> None:
    old = save(session_factory, "https://example.com/paper", Source.CHROME)
    with session_factory.begin() as s:
        survivor = s.scalar(
            text("INSERT INTO entities (canonical_url) VALUES ('https://arxiv.org/abs/2401.00001')"
                 " RETURNING id")
        )  # fmt: skip
        s.execute(
            text("UPDATE entities SET merged_into_id = :to WHERE id = :id"),
            {"to": survivor, "id": old.entity_id},
        )
    new = save(session_factory, "https://example.com/paper", Source.X)
    assert new.entity_id == survivor
