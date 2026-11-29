"""Postgres-backed job queue (docs/SPEC.md §4, jobs).

Phase 1 ships the primitives; the worker loop and the `enrich` handler arrive in Phase 2.
All functions run inside the caller's transaction.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from backlog_brain.models import Job

ENRICH = "enrich"
# Must match the predicate of the uq_jobs_dedupe_key_active partial index exactly.
_ACTIVE_PREDICATE = text("status IN ('queued', 'running')")


@dataclass(frozen=True, slots=True)
class ClaimedJob:
    id: int
    kind: str
    payload: dict[str, Any]
    attempts: int
    max_attempts: int


def enqueue(
    session: Session,
    kind: str,
    payload: Mapping[str, Any],
    *,
    dedupe_key: str | None = None,
    priority: int = 0,
    run_after: datetime | None = None,
    max_attempts: int = 5,
) -> int | None:
    """Queue a job. Returns its id, or None if an active job with `dedupe_key` already exists."""
    values: dict[str, Any] = {
        "kind": kind,
        "payload": dict(payload),
        "priority": priority,
        "max_attempts": max_attempts,
        "dedupe_key": dedupe_key,
    }
    if run_after is not None:
        values["run_after"] = run_after
    stmt = pg_insert(Job).values(**values)
    if dedupe_key is not None:
        stmt = stmt.on_conflict_do_nothing(
            index_elements=[Job.dedupe_key], index_where=_ACTIVE_PREDICATE
        )
    return session.scalar(stmt.returning(Job.id))


_CLAIM_SQL = """
WITH next AS (
    SELECT id FROM jobs
    WHERE status = 'queued' AND run_after <= now() {kind_filter}
    ORDER BY priority DESC, run_after, id
    LIMIT 1
    FOR UPDATE SKIP LOCKED
)
UPDATE jobs
SET status = 'running', attempts = jobs.attempts + 1, locked_at = now(),
    locked_by = :worker, updated_at = now()
FROM next
WHERE jobs.id = next.id
RETURNING jobs.id, jobs.kind, jobs.payload, jobs.attempts, jobs.max_attempts
"""


def claim(session: Session, worker: str, kinds: Sequence[str] | None = None) -> ClaimedJob | None:
    """Atomically take the next runnable job, skipping rows other workers hold locked."""
    params: dict[str, Any] = {"worker": worker}
    kind_filter = ""
    if kinds:
        kind_filter = "AND kind = ANY(:kinds)"
        params["kinds"] = list(kinds)
    row = session.execute(text(_CLAIM_SQL.format(kind_filter=kind_filter)), params).one_or_none()
    if row is None:
        return None
    return ClaimedJob(
        id=row.id,
        kind=row.kind,
        payload=row.payload,
        attempts=row.attempts,
        max_attempts=row.max_attempts,
    )


def complete(session: Session, job_id: int) -> None:
    session.execute(
        text(
            "UPDATE jobs SET status = 'done', finished_at = now(), updated_at = now(), "
            "locked_at = NULL, locked_by = NULL WHERE id = :id AND status = 'running'"
        ),
        {"id": job_id},
    )


def fail(session: Session, job_id: int, error: str, *, permanent: bool = False) -> str | None:
    """Record a failure: re-queue with exponential backoff, or mark `failed` when out of attempts
    (or immediately, when `permanent`). Returns the new status (None if the job wasn't running).
    """
    return session.scalar(
        text(
            """
            UPDATE jobs SET
                status = CASE WHEN :permanent OR attempts >= max_attempts
                    THEN 'failed' ELSE 'queued' END,
                run_after = CASE WHEN :permanent OR attempts >= max_attempts THEN run_after
                    ELSE now() + make_interval(secs => LEAST(3600, 30 * power(2, attempts - 1)))
                    END,
                finished_at = CASE WHEN :permanent OR attempts >= max_attempts
                    THEN now() ELSE NULL END,
                last_error = :error, locked_at = NULL, locked_by = NULL, updated_at = now()
            WHERE id = :id AND status = 'running'
            RETURNING status
            """
        ),
        {"id": job_id, "error": error[:10_000], "permanent": permanent},
    )


def release(session: Session, job_id: int) -> None:
    """Hand a claimed job back untouched (the attempt doesn't count), e.g. when the worker must
    stop because of bad credentials."""
    session.execute(
        text(
            "UPDATE jobs SET status = 'queued', attempts = GREATEST(attempts - 1, 0), "
            "locked_at = NULL, locked_by = NULL, updated_at = now() "
            "WHERE id = :id AND status = 'running'"
        ),
        {"id": job_id},
    )


def requeue_stale(session: Session, older_than_seconds: int = 900) -> int:
    """Jobs left `running` by a worker that died get queued again. Returns how many."""
    rows = session.execute(
        text(
            "UPDATE jobs SET status = 'queued', locked_at = NULL, locked_by = NULL, "
            "updated_at = now() WHERE status = 'running' "
            "AND locked_at < now() - make_interval(secs => :age) RETURNING id"
        ),
        {"age": older_than_seconds},
    ).all()
    return len(rows)


def retry_failed(session: Session, kind: str) -> int:
    """Queue failed jobs again with a fresh attempt budget: the newest failed job per dedupe key,
    and only where no queued/running job with that key exists. Returns how many."""
    rows = session.execute(
        text(
            """
            UPDATE jobs SET status = 'queued', attempts = 0, run_after = now(),
                locked_at = NULL, locked_by = NULL, finished_at = NULL, updated_at = now()
            WHERE id IN (
                SELECT DISTINCT ON (f.dedupe_key) f.id FROM jobs f
                WHERE f.status = 'failed' AND f.kind = :kind
                  AND NOT EXISTS (
                      SELECT 1 FROM jobs a WHERE a.dedupe_key = f.dedupe_key
                        AND a.status IN ('queued', 'running'))
                ORDER BY f.dedupe_key, f.id DESC
            )
            RETURNING id
            """
        ),
        {"kind": kind},
    ).all()
    return len(rows)
