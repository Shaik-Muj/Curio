"""Append-only event log (docs/SPEC.md §4, events)."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Any

from sqlalchemy import insert
from sqlalchemy.orm import Session

from backlog_brain.models import Event


class EventType(StrEnum):
    CAPTURED = "captured"
    RECAPTURED = "recaptured"
    SOURCE_UPDATED = "source_updated"
    IMPORT_RUN = "import_run"
    # Phase 2: one event per enrichment step (SPEC §4)
    CONTENT_FETCHED = "content_fetched"
    FETCH_FAILED = "fetch_failed"
    ENRICHED = "enriched"
    EMBEDDED = "embedded"
    ENRICH_FAILED = "enrich_failed"
    # Phase 3
    CLUSTERS_REBUILT = "clusters_rebuilt"
    CLUSTER_JOINED = "cluster_joined"
    # Local web UI (D39)
    STATUS_CHANGED = "status_changed"
    # Phase 4
    BRIEF_GENERATED = "brief_generated"
    # Phase 6, the librarian (D48, D52)
    ENTITY_MERGED = "entity_merged"


def record_event(
    session: Session,
    event_type: str,
    *,
    actor: str,
    item_id: int | None = None,
    entity_id: int | None = None,
    payload: Mapping[str, Any] | None = None,
) -> None:
    session.execute(
        insert(Event).values(
            type=str(event_type),
            actor=actor,
            item_id=item_id,
            entity_id=entity_id,
            payload=dict(payload or {}),
        )
    )
