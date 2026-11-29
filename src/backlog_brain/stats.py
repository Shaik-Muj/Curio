"""Counts for `backlog stats`."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backlog_brain.models import Embedding, Entity, Item, Job


@dataclass(frozen=True, slots=True)
class Stats:
    items: dict[tuple[str, str], int]  # (source, status) -> count
    entities: int
    jobs: dict[str, int]  # status -> count
    enriched: int = 0
    embeddings: int = 0

    @property
    def total_items(self) -> int:
        return sum(self.items.values())


def collect_stats(session: Session) -> Stats:
    items = {
        (source, status): count
        for source, status, count in session.execute(
            select(Item.source, Item.status, func.count()).group_by(Item.source, Item.status)
        )
    }
    entities = session.scalar(
        select(func.count()).select_from(Entity).where(Entity.merged_into_id.is_(None))
    )
    job_counts = {
        status: count
        for status, count in session.execute(select(Job.status, func.count()).group_by(Job.status))
    }
    enriched = session.scalar(
        select(func.count()).select_from(Item).where(Item.enriched_at.is_not(None))
    )
    embeddings = session.scalar(select(func.count()).select_from(Embedding))
    return Stats(
        items=items,
        entities=entities or 0,
        jobs=job_counts,
        enriched=enriched or 0,
        embeddings=embeddings or 0,
    )
