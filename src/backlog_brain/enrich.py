"""The enrichment pipeline for one item (SPEC §12): fetch -> Haiku card -> embedding.

No network call happens inside a database transaction: each step reads in a short transaction,
does its I/O, then writes its result and its event in another short transaction.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from backlog_brain import jobs, librarian
from backlog_brain.capture import IMPORT_JOB_PRIORITY
from backlog_brain.config import Settings
from backlog_brain.embeddings import Embedder, SentenceTransformerEmbedder
from backlog_brain.events import EventType, record_event
from backlog_brain.fetchers import FetchBlockedError, Fetchers, FetchResult, Pacer
from backlog_brain.llm import (
    LLM,
    AnthropicLLM,
    Enrichment,
    LLMResult,
    PermanentLLMError,
    complete_cached,
)
from backlog_brain.models import Embedding, Item
from backlog_brain.prompts import PromptTemplates

MAX_TAGS = 6
_TAG_CLEAN_RE = re.compile(r"[^a-z0-9+#.\-]+")
_CONTENT_DESCRIPTIONS = {
    "article": "article text extracted from the page",
    "video": "video transcript",
    "post": "the post's text",
    "chat": "transcript of my chat with Claude",
    "note": "a note saved without a link, written in a chat with Claude",
}


class ItemNotFoundError(PermanentLLMError):
    pass


@dataclass
class Services:
    """Everything the pipeline talks to; tests swap in fakes."""

    settings: Settings
    fetchers: Fetchers
    llm: LLM
    embedder: Embedder
    prompts: PromptTemplates | None = None  # None: read prompts/ fresh for every item

    def prompt_templates(self) -> PromptTemplates:
        return self.prompts or PromptTemplates.load(self.settings.prompts_dir)

    def close(self) -> None:
        self.fetchers.close()


def build_llm(settings: Settings) -> LLM:
    key = settings.anthropic_api_key.get_secret_value() if settings.anthropic_api_key else None
    return AnthropicLLM(
        model=settings.enrich_model,
        effort=settings.enrich_effort,
        max_tokens=settings.enrich_max_tokens,
        api_key=key,
    )


def build_services(settings: Settings) -> Services:
    return Services(
        settings=settings,
        fetchers=Fetchers.create(
            settings.fetch_timeout_seconds,
            settings.fetch_max_bytes,
            Pacer(
                settings.youtube_gap_seconds,
                settings.youtube_pause_every,
                settings.youtube_pause_seconds,
            ),
        ),
        llm=build_llm(settings),
        embedder=SentenceTransformerEmbedder(settings.embedding_model),
    )


@dataclass
class EnrichOutcome:
    item_id: int
    title: str | None
    summary: str
    tags: list[str]
    est_minutes: int
    why_saved_guess: str
    fetch: str  # "fetched", "degraded: <reason>", "not needed"
    cache_hit: bool
    input_tokens: int | None
    output_tokens: int | None
    embedded: str  # "created", "updated", "unchanged"
    events: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _Snapshot:
    id: int
    entity_id: int
    source: str
    url: str | None  # None for a note without a link (D44)
    canonical_url: str | None
    title: str | None
    saved_at: datetime
    raw_content: str | None
    why_saved: str | None
    content_meta: dict[str, Any]


def enrich_item(
    session_factory: sessionmaker[Session],
    services: Services,
    item_id: int,
    *,
    actor: str = "worker",
) -> EnrichOutcome:
    snap = _load(session_factory, item_id)
    events: list[str] = []

    # 1. fetch, when there is no content yet (Claude chats already carry their transcript)
    fetch_note = "not needed"
    if snap.url is not None and snap.source != "claude" and snap.raw_content is None:
        try:
            result = services.fetchers.fetch(snap.url, snap.canonical_url, snap.source)
        except FetchBlockedError as exc:  # no card from a title alone: keep the item waiting
            _log_blocked(session_factory, snap, str(exc), actor)
            raise
        snap = _save_fetch(session_factory, snap, result, actor)
        fetch_note = "fetched" if result.ok else f"degraded: {result.error or 'no content'}"
        events.append(EventType.CONTENT_FETCHED if result.ok else EventType.FETCH_FAILED)

    # 2. the Haiku card
    templates = services.prompt_templates()
    content, truncated = _content_for_prompt(snap.raw_content, services.settings.enrich_max_chars)
    user_prompt = templates.render_user(**_placeholders(snap, content, truncated))
    llm_result = complete_cached(
        session_factory, services.llm, templates.system, user_prompt, Enrichment
    )
    card = _save_card(session_factory, snap, llm_result, templates.version, truncated, actor)
    events.append(EventType.ENRICHED)

    # 3. the embedding (per entity), skipped when the embedded text is unchanged
    embed_text = "\n\n".join(
        part
        for part in (
            card["title"],
            card["summary"],
            (snap.raw_content or "")[: services.settings.embed_content_chars],
        )
        if part
    )
    embedded = _save_embedding(session_factory, services.embedder, snap, embed_text, actor)
    events.append(EventType.EMBEDDED)

    return EnrichOutcome(
        item_id=snap.id,
        title=card["title"],
        summary=card["summary"],
        tags=card["tags"],
        est_minutes=card["est_minutes"],
        why_saved_guess=card["why_saved_guess"],
        fetch=fetch_note,
        cache_hit=llm_result.cache_hit,
        input_tokens=llm_result.input_tokens,
        output_tokens=llm_result.output_tokens,
        embedded=embedded,
        events=[str(e) for e in events],
    )


# Errors a fetcher recorded when the site refused us. Before the worker learned to stop on a
# block (D33), such items got a card made from the title alone (SPEC §14 Q9).
_BLOCKED_ERRORS = ("IpBlocked", "RequestBlocked")


def enqueue_all(session: Session) -> int:
    """Queue an enrich job for every item (skipping items that already have one waiting)."""
    return _enqueue(session, session.scalars(select(Item.id).order_by(Item.id)))


def enqueue_blocked(session: Session) -> int:
    """Queue again the items whose card was made from the title while a site was blocking us.

    Only items that still have no text: once one is read properly it is never picked again, and
    items that simply have no captions are left alone. Returns how many were queued.
    """
    error = Item.content_meta["error"].astext
    ids = session.scalars(
        select(Item.id)
        .where(
            Item.enriched_at.is_not(None),
            func.btrim(func.coalesce(Item.raw_content, "")) == "",
            or_(*(error.contains(name, autoescape=True) for name in _BLOCKED_ERRORS)),
        )
        .order_by(Item.id)
    )
    return _enqueue(session, ids)


def _enqueue(session: Session, item_ids: Iterable[int]) -> int:
    queued = 0
    for item_id in item_ids:
        job_id = jobs.enqueue(
            session,
            jobs.ENRICH,
            {"item_id": item_id},
            dedupe_key=f"{jobs.ENRICH}:item:{item_id}",
            priority=IMPORT_JOB_PRIORITY,
        )
        queued += job_id is not None
    return queued


# ---------------------------------------------------------------------------- steps


def _load(session_factory: sessionmaker[Session], item_id: int) -> _Snapshot:
    with session_factory() as session:
        item = session.get(Item, item_id)
        if item is None:
            raise ItemNotFoundError(f"item {item_id} no longer exists")
        return _snapshot(item)


def _snapshot(item: Item) -> _Snapshot:
    return _Snapshot(
        id=item.id,
        entity_id=item.entity_id,
        source=item.source,
        url=item.url,
        canonical_url=item.canonical_url,
        title=item.title,
        saved_at=item.saved_at,
        raw_content=item.raw_content,
        why_saved=item.why_saved,
        content_meta=dict(item.content_meta or {}),
    )


def _log_blocked(
    session_factory: sessionmaker[Session], snap: _Snapshot, error: str, actor: str
) -> None:
    with session_factory.begin() as session:
        record_event(
            session,
            EventType.FETCH_FAILED,
            actor=actor,
            item_id=snap.id,
            entity_id=snap.entity_id,
            payload={"error": error, "blocked": True, "will_retry": True},
        )


def _save_fetch(
    session_factory: sessionmaker[Session], snap: _Snapshot, result: FetchResult, actor: str
) -> _Snapshot:
    meta = result.meta()
    with session_factory.begin() as session:
        item = session.get_one(Item, snap.id)
        filled = []
        text_value = _clean(result.text)
        if text_value and item.raw_content is None:
            item.raw_content = text_value
            filled.append("raw_content")
        title = _clean(result.title)
        if title and item.title is None:
            item.title = title
            filled.append("title")
            session.execute(
                text("UPDATE entities SET title = :t, updated_at = now() "
                     "WHERE id = :id AND title IS NULL"),
                {"t": title, "id": item.entity_id},
            )  # fmt: skip
        item.content_meta = meta
        record_event(
            session,
            EventType.CONTENT_FETCHED if result.ok else EventType.FETCH_FAILED,
            actor=actor,
            item_id=item.id,
            entity_id=item.entity_id,
            payload=meta | {"filled": filled},
        )
        session.flush()
        # Now that the final address is known: one thing per page (D48). The item may move to
        # another entity, so the snapshot is taken afterwards.
        librarian.merge_same_page(session, item.id, actor=actor)
        return _snapshot(session.get_one(Item, snap.id))


def _save_card(
    session_factory: sessionmaker[Session],
    snap: _Snapshot,
    result: LLMResult[Enrichment],
    prompt_version: str,
    truncated: bool,
    actor: str,
) -> dict[str, Any]:
    card = result.answer
    summary = "\n".join(_clean_lines(card.summary_lines)[:3])
    tags = normalize_tags(card.tags)
    duration = snap.content_meta.get("duration_seconds")
    if isinstance(duration, int | float) and duration > 0:
        est_minutes, est_source = max(1, math.ceil(duration / 60)), "duration"  # D26
    else:
        est_minutes, est_source = max(1, card.est_minutes), "claude"
    guess = _clean(card.why_saved_guess) or ""

    with session_factory.begin() as session:
        item = session.get_one(Item, snap.id)
        item.summary = summary
        item.tags = tags
        item.est_minutes = est_minutes
        item.why_saved_guess = guess  # never why_saved: that one is the user's (D25)
        item.enriched_at = datetime.now(UTC)
        record_event(
            session,
            EventType.ENRICHED,
            actor=actor,
            item_id=item.id,
            entity_id=item.entity_id,
            payload={
                "model": result.model,
                "prompt_version": prompt_version,
                "cache_hit": result.cache_hit,
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
                "content_truncated": truncated,
                "est_minutes_from": est_source,
                "tags": tags,
            },
        )
        title = item.title
    return {
        "title": title,
        "summary": summary,
        "tags": tags,
        "est_minutes": est_minutes,
        "why_saved_guess": guess,
    }


def _save_embedding(
    session_factory: sessionmaker[Session],
    embedder: Embedder,
    snap: _Snapshot,
    embed_text: str,
    actor: str,
) -> str:
    model = embedder.model_name
    content_hash = hashlib.sha256(f"{model}\x00{embed_text}".encode()).hexdigest()
    with session_factory() as session:
        existing = session.scalars(
            select(Embedding.content_hash).where(
                Embedding.entity_id == snap.entity_id, Embedding.model == model
            )
        ).one_or_none()
    if existing == content_hash:
        state = "unchanged"
        dim = None
    else:
        vector = embedder.embed([embed_text])[0]
        dim = len(vector)
        state = "created" if existing is None else "updated"
        with session_factory.begin() as session:
            session.execute(
                pg_insert(Embedding)
                .values(
                    entity_id=snap.entity_id,
                    model=model,
                    dim=dim,
                    vector=vector,
                    content_hash=content_hash,
                )
                .on_conflict_do_update(
                    constraint="uq_embeddings_entity_id_model",
                    set_={"dim": dim, "vector": vector, "content_hash": content_hash,
                          "created_at": text("now()")},
                )
            )  # fmt: skip
    with session_factory.begin() as session:
        record_event(
            session,
            EventType.EMBEDDED,
            actor=actor,
            item_id=snap.id,
            entity_id=snap.entity_id,
            payload={"model": model, "dim": dim, "state": state, "chars": len(embed_text)},
        )
    return state


# ---------------------------------------------------------------------------- helpers


def normalize_tags(tags: list[str]) -> list[str]:
    """lowercase, hyphenated, de-duplicated, at most MAX_TAGS, original order kept."""
    out: list[str] = []
    for tag in tags:
        cleaned = _TAG_CLEAN_RE.sub("-", tag.strip().lower().replace("_", "-")).strip("-.")
        cleaned = re.sub(r"-{2,}", "-", cleaned)
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out[:MAX_TAGS]


def _content_for_prompt(content: str | None, limit: int) -> tuple[str, bool]:
    if not content:
        return "", False
    if len(content) <= limit:
        return content, False
    return content[:limit], True


def _placeholders(snap: _Snapshot, content: str, truncated: bool) -> dict[str, str]:
    meta = snap.content_meta
    kind = meta.get("kind") or (
        "chat" if snap.source == "claude" else "note" if snap.url is None else "article"
    )
    lines = []
    if meta.get("author"):
        label = {"video": "Channel", "post": "Author"}.get(kind, "Author")
        lines.append(f"- {label}: {meta['author']}")
    if meta.get("site"):
        lines.append(f"- Site: {meta['site']}")
    if meta.get("duration_seconds"):
        lines.append(f"- Length: {math.ceil(meta['duration_seconds'] / 60)} min")
    if content and truncated:
        content += f"\n\n[content cut here: only the first {len(content)} characters are shown]"
    description = _CONTENT_DESCRIPTIONS.get(kind, "content") if content else "not available"
    return {
        "source": snap.source,
        "url": snap.url or "(none: a note)",
        "title": snap.title or "(no title)",
        "saved_at": snap.saved_at.date().isoformat(),
        "user_note": snap.why_saved or "(none)",
        "metadata": "\n".join(lines),
        "content_description": description,
        "content": content or "(no content could be retrieved; use the URL and title)",
    }


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.replace("\x00", "").strip()
    return value or None


def _clean_lines(lines: list[str]) -> list[str]:
    return [c for c in (_clean(line.replace("\n", " ")) for line in lines) if c]
