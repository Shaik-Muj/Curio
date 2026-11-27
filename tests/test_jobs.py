"""Postgres job queue primitives (docs/SPEC.md §4, jobs)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from backlog_brain import jobs
from backlog_brain.models import Job

pytestmark = pytest.mark.db


def enqueue(factory: sessionmaker[Session], kind: str = "enrich", **kw) -> int | None:
    with factory.begin() as s:
        return jobs.enqueue(s, kind, kw.pop("payload", {}), **kw)


def get(factory: sessionmaker[Session], job_id: int) -> Job:
    with factory() as s:
        return s.get_one(Job, job_id)


def test_dedupe_key_blocks_only_active_duplicates(session_factory, db: Engine) -> None:
    first = enqueue(session_factory, dedupe_key="enrich:item:1")
    assert first is not None
    assert enqueue(session_factory, dedupe_key="enrich:item:1") is None
    assert enqueue(session_factory, dedupe_key="enrich:item:2") is not None
    assert enqueue(session_factory) is not None  # no key: never deduped

    with session_factory.begin() as s:
        claimed = jobs.claim(s, "w1", kinds=["enrich"])
        assert claimed is not None
        assert claimed.id == first
        jobs.complete(s, claimed.id)
    # once the job is done, the same work can be queued again
    assert enqueue(session_factory, dedupe_key="enrich:item:1") is not None


def test_claim_order_priority_then_age(session_factory, db: Engine) -> None:
    low = enqueue(session_factory, priority=0)
    high = enqueue(session_factory, priority=10)
    low2 = enqueue(session_factory, priority=0)
    order = []
    with session_factory.begin() as s:
        while (job := jobs.claim(s, "w1")) is not None:
            order.append(job.id)
    assert order == [high, low, low2]


def test_claim_respects_run_after_and_kinds(session_factory, db: Engine) -> None:
    enqueue(session_factory, run_after=datetime.now(UTC) + timedelta(hours=1))
    other = enqueue(session_factory, kind="something_else")
    with session_factory.begin() as s:
        assert jobs.claim(s, "w1", kinds=["enrich"]) is None
        claimed = jobs.claim(s, "w1")
        assert claimed is not None
        assert (claimed.id, claimed.kind, claimed.attempts) == (other, "something_else", 1)


def test_concurrent_workers_skip_locked_rows(session_factory, db: Engine) -> None:
    a = enqueue(session_factory)
    b = enqueue(session_factory)
    with session_factory.begin() as worker1, session_factory.begin() as worker2:
        job1 = jobs.claim(worker1, "w1")  # worker1's transaction keeps the row locked...
        job2 = jobs.claim(worker2, "w2")  # ...so worker2 skips it instead of waiting
        assert job1 is not None
        assert job2 is not None
        assert {job1.id, job2.id} == {a, b}
        assert jobs.claim(worker2, "w2") is None
    assert get(session_factory, a).status == "running"


def test_fail_backs_off_then_gives_up(session_factory, db: Engine) -> None:
    job_id = enqueue(session_factory, max_attempts=2)
    with session_factory.begin() as s:
        assert jobs.claim(s, "w1") is not None
        assert jobs.fail(s, job_id, "boom") == "queued"
    job = get(session_factory, job_id)
    assert (job.status, job.attempts, job.last_error, job.locked_by) == ("queued", 1, "boom", None)
    assert job.run_after > datetime.now(UTC) + timedelta(seconds=20)  # 30 s backoff

    with session_factory.begin() as s:  # fast-forward past the backoff
        s.execute(
            text("UPDATE jobs SET run_after = now() - interval '1 second' WHERE id = :id"),
            {"id": job_id},
        )
    with session_factory.begin() as s:
        assert jobs.claim(s, "w1") is not None
        assert jobs.fail(s, job_id, "boom again") == "failed"
    job = get(session_factory, job_id)
    assert (job.status, job.attempts) == ("failed", 2)
    assert job.finished_at is not None


def test_complete_marks_done(session_factory, db: Engine) -> None:
    job_id = enqueue(session_factory)
    with session_factory.begin() as s:
        jobs.claim(s, "w1")
        jobs.complete(s, job_id)
    job = get(session_factory, job_id)
    assert (job.status, job.locked_at) == ("done", None)
    assert job.finished_at is not None
