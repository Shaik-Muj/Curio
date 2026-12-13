"""The single write path for a save (docs/SPEC.md §5, §6). Used by the API, the MCP server and
every importer.

`capture()` runs inside the caller's transaction and does no network I/O:
canonicalize -> entity upsert -> item insert (or merge into the existing item)
-> `captured` / `recaptured` / `source_updated` event -> `enrich` job.

A manual save may also be a note without a link (`url=None`, Phase 5, D44): it needs a title and
its text, gets an entity of its own, and saving the same title and text again is a re-save.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from backlog_brain import jobs
from backlog_brain.events import EventType, record_event
from backlog_brain.models import Item, ItemStatus, Source
from backlog_brain.urls import canonicalize

API_JOB_PRIORITY = 10
IMPORT_JOB_PRIORITY = 0
_MAX_MERGE_HOPS = 20


class InvalidNoteError(ValueError):
    """A save without a link that can't be a note (not manual, or no title or text)."""


@dataclass(frozen=True, slots=True)
class CaptureRequest:
    url: str | None  # None: a note without a link (manual saves only)
    source: Source
    title: str | None = None
    note: str | None = None
    saved_at: datetime | None = None
    raw_content: str | None = None
    meta: Mapping[str, Any] = field(default_factory=dict)
    # When the source itself last changed this thing (e.g. a Claude chat's updated_at).
    # Only used with capture(refresh_from_source=True).
    source_updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class CaptureResult:
    item_id: int
    entity_id: int
    canonical_url: str | None  # None for a note without a link
    created: bool
    status: str
    changed: tuple[str, ...] = ()


def capture(
    session: Session,
    request: CaptureRequest,
    *,
    actor: str,
    job_priority: int = IMPORT_JOB_PRIORITY,
    log_repeat: bool = False,
    refresh_from_source: bool = False,
) -> CaptureResult:
    """Create the item for this save, or merge into the existing one. Idempotent.

    Raises InvalidURLError (from canonicalize), or InvalidNoteError for a note without a link,
    before touching the database.

    Merging into an existing item normally only fills NULL fields. `refresh_from_source=True`
    (Claude chats, SPEC D19) additionally replaces the source-owned `title` and `raw_content`
    when `request.source_updated_at` is newer than the version stored earlier, logs a
    `source_updated` event and queues a fresh enrich job. User-owned fields (why_saved, status)
    are never overwritten.

    `log_repeat=True` records a `recaptured` event even when nothing changed (API saves),
    because a repeated save is an interest signal; importers leave it False so that
    re-running an import on the same file is a no-op.
    """
    source = Source(request.source)
    title = _clean(request.title)
    note = _clean(request.note)
    raw_content = _clean(request.raw_content, strip=False)
    saved_at = _aware(request.saved_at) if request.saved_at else None
    source_updated_at = _aware(request.source_updated_at) if request.source_updated_at else None

    if request.url is None:
        if source != Source.MANUAL:
            raise InvalidNoteError("only a manual save can be a note without a link")
        if title is None:
            raise InvalidNoteError("a note without a link needs a title")
        if raw_content is None:
            raise InvalidNoteError("a note without a link needs its text")
        canonical: str | None = None
        url: str | None = None
        existing = _find_note(session, title, raw_content)
        if existing is None:
            entity_id = session.scalar(
                text("INSERT INTO entities (canonical_url, title) VALUES (NULL, :t) RETURNING id"),
                {"t": title},
            )
            created = _insert(
                session,
                source=source,
                url=None,
                canonical=None,
                title=title,
                note=note,
                raw_content=raw_content,
                saved_at=saved_at,
                entity_id=entity_id,
                meta=request.meta,
                source_updated_at=None,
                actor=actor,
                job_priority=job_priority,
            )
            assert created is not None  # empty links never clash with the unique key
            return created
    else:
        canonical = canonicalize(request.url)
        url = _clean(request.url) or canonical
        existing = _find_item(session, source, canonical)
    if existing is None:
        assert canonical is not None
        created = _insert(
            session,
            source=source,
            url=url,
            canonical=canonical,
            title=title,
            note=note,
            raw_content=raw_content,
            saved_at=saved_at,
            entity_id=_resolve_entity(session, canonical, title),
            meta=request.meta,
            source_updated_at=source_updated_at,
            actor=actor,
            job_priority=job_priority,
        )
        if created is not None:
            return created
        # Lost a race with a concurrent capture of the same save: merge into the winner.
        existing = _find_item(session, source, canonical)
        assert existing is not None

    refreshed: list[str] = []
    if refresh_from_source and source_updated_at is not None:
        stored_version = _stored_source_version(session, existing.id)
        if stored_version is None or source_updated_at > stored_version:
            refreshed = _replace_source_fields(session, existing, title, raw_content)
            if refreshed:
                record_event(
                    session,
                    EventType.SOURCE_UPDATED,
                    actor=actor,
                    item_id=existing.id,
                    entity_id=existing.entity_id,
                    payload={
                        "source_updated_at": source_updated_at,
                        "previous_source_updated_at": stored_version,
                        "changed": refreshed,
                        "meta": dict(request.meta),
                    },
                )
                _enqueue_enrich(session, existing.id, job_priority)

    filled: list[str] = []
    if title and existing.title is None:
        existing.title = title
        filled.append("title")
    if note and existing.why_saved is None:
        existing.why_saved = note
        filled.append("why_saved")
    if raw_content and existing.raw_content is None:
        existing.raw_content = raw_content
        filled.append("raw_content")
    if saved_at and saved_at < existing.saved_at:
        existing.saved_at = saved_at
        filled.append("saved_at")
    session.flush()

    if filled or log_repeat:
        event_payload: dict[str, Any] = {"url": url, "changed": filled}
        if note and note != existing.why_saved:
            event_payload["note"] = note  # keep a differing note in history, don't overwrite
        record_event(
            session,
            EventType.RECAPTURED,
            actor=actor,
            item_id=existing.id,
            entity_id=existing.entity_id,
            payload=event_payload,
        )
    return CaptureResult(
        existing.id,
        existing.entity_id,
        canonical,
        False,
        existing.status,
        tuple(refreshed + filled),
    )


def _insert(
    session: Session,
    *,
    source: Source,
    url: str | None,
    canonical: str | None,
    title: str | None,
    note: str | None,
    raw_content: str | None,
    saved_at: datetime | None,
    entity_id: int,
    meta: Mapping[str, Any],
    source_updated_at: datetime | None,
    actor: str,
    job_priority: int,
) -> CaptureResult | None:
    """Insert a new item with its `captured` event and enrich job; None if it already exists."""
    item_id = session.scalar(
        pg_insert(Item)
        .values(
            source=str(source),
            url=url,
            canonical_url=canonical,
            title=title,
            saved_at=saved_at or datetime.now(UTC),
            raw_content=raw_content,
            why_saved=note,
            entity_id=entity_id,
        )
        .on_conflict_do_nothing(constraint="uq_items_source_canonical_url")
        .returning(Item.id)
    )
    if item_id is None:
        return None
    payload: dict[str, Any] = {
        "source": str(source),
        "url": url,
        "canonical_url": canonical,
        "title": title,
        "note": note,
        "saved_at": saved_at,
        "meta": dict(meta),
    }
    if source_updated_at is not None:
        payload["source_updated_at"] = source_updated_at
    record_event(
        session,
        EventType.CAPTURED,
        actor=actor,
        item_id=item_id,
        entity_id=entity_id,
        payload=payload,
    )
    _enqueue_enrich(session, item_id, job_priority)
    return CaptureResult(item_id, entity_id, canonical, True, str(ItemStatus.SAVED))


def _enqueue_enrich(session: Session, item_id: int, priority: int) -> None:
    # The dedupe key means at most one active enrich job per item; a queued job will read the
    # latest content when it runs, so re-enqueueing while one is pending is unnecessary.
    jobs.enqueue(
        session,
        jobs.ENRICH,
        {"item_id": item_id},
        dedupe_key=f"{jobs.ENRICH}:item:{item_id}",
        priority=priority,
    )


def _find_item(session: Session, source: Source, canonical: str) -> Item | None:
    return session.scalars(
        select(Item).where(Item.source == str(source), Item.canonical_url == canonical)
    ).one_or_none()


def _find_note(session: Session, title: str, raw_content: str) -> Item | None:
    """The same note saved before: a manual item without a link, with this title and text."""
    return session.scalars(
        select(Item)
        .where(
            Item.source == str(Source.MANUAL),
            Item.url.is_(None),
            Item.title == title,
            Item.raw_content == raw_content,
        )
        .order_by(Item.id)
        .limit(1)
    ).first()


def _stored_source_version(session: Session, item_id: int) -> datetime | None:
    value = session.scalar(
        text(
            """
            SELECT payload->>'source_updated_at' FROM events
            WHERE item_id = :id AND type IN ('captured', 'source_updated')
              AND payload->>'source_updated_at' IS NOT NULL
            ORDER BY id DESC LIMIT 1
            """
        ),
        {"id": item_id},
    )
    return datetime.fromisoformat(value) if value else None


def _replace_source_fields(
    session: Session, item: Item, title: str | None, raw_content: str | None
) -> list[str]:
    """Overwrite source-owned fields that differ. Returns the names of changed fields."""
    changed: list[str] = []
    if title is not None and title != item.title:
        # keep the entity's title in step unless something else (e.g. a merge) renamed it
        session.execute(
            text(
                "UPDATE entities SET title = :new, updated_at = now() "
                "WHERE id = :id AND (title IS NULL OR title = :old)"
            ),
            {"new": title, "old": item.title, "id": item.entity_id},
        )
        item.title = title
        changed.append("title")
    if raw_content is not None and raw_content != item.raw_content:
        item.raw_content = raw_content
        changed.append("raw_content")
    return changed


def _resolve_entity(session: Session, canonical: str, title: str | None) -> int:
    """Upsert the entity for `canonical` and follow merge tombstones to the survivor."""
    row = session.execute(
        text(
            """
            INSERT INTO entities (canonical_url, title) VALUES (:url, :title)
            ON CONFLICT (canonical_url)
            DO UPDATE SET title = COALESCE(entities.title, EXCLUDED.title)
            RETURNING id, merged_into_id
            """
        ),
        {"url": canonical, "title": title},
    ).one()
    entity_id, merged_into = row.id, row.merged_into_id
    for _ in range(_MAX_MERGE_HOPS):
        if merged_into is None:
            return entity_id
        entity_id = merged_into
        merged_into = session.scalar(
            text("SELECT merged_into_id FROM entities WHERE id = :id"), {"id": entity_id}
        )
    raise RuntimeError(f"entity merge chain too long (cycle?) starting at {canonical}")


def _clean(value: str | None, *, strip: bool = True) -> str | None:
    """Drop NUL bytes (Postgres text can't store them); empty strings become None."""
    if value is None:
        return None
    value = value.replace("\x00", "")
    if strip:
        value = value.strip()
    return value if value.strip() else None


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("datetimes passed to capture() must be timezone-aware")
    return value.astimezone(UTC)
