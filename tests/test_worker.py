"""`run_worker`: job outcomes, retries, permanent failures, credential stops, stale jobs."""

from __future__ import annotations

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from backlog_brain import jobs
from backlog_brain.capture import CaptureRequest, capture
from backlog_brain.fetchers import FetchBlockedError
from backlog_brain.llm import LLMAuthError, RefusedError, TemporaryLLMError
from backlog_brain.models import Source
from backlog_brain.worker import WorkerStoppedError, run_worker
from tests.conftest import scalar
from tests.fakes import FakeLLM, FakeTranscripts, FakeWeb, json_response, make_services

pytestmark = pytest.mark.db


def save_chat(factory: sessionmaker[Session], n: int) -> int:
    with factory.begin() as s:
        return capture(
            s,
            CaptureRequest(
                url=f"https://claude.ai/chat/{n}", source=Source.CLAUDE, raw_content=f"chat {n}"
            ),
            actor="test",
        ).item_id


def job_row(db: Engine, item_id: int) -> tuple:
    with db.connect() as conn:
        return conn.execute(
            text("SELECT status, attempts, run_after > now() FROM jobs "
                 "WHERE payload->>'item_id' = :id ORDER BY id DESC LIMIT 1"),
            {"id": str(item_id)},
        ).one()  # fmt: skip


def test_drains_the_queue(session_factory, db: Engine, db_url: str) -> None:
    ids = [save_chat(session_factory, n) for n in range(3)]
    seen: list[tuple[int, str]] = []
    report = run_worker(
        session_factory,
        make_services(db_url),
        once=True,
        on_result=lambda item_id, status, outcome, error: seen.append((item_id, status)),
    )
    assert (report.done, report.retrying, report.failed) == (3, 0, 0)
    assert sorted(seen) == sorted((i, "done") for i in ids)
    assert scalar(db, "SELECT count(*) FROM jobs WHERE status = 'done'") == 3
    assert scalar(db, "SELECT count(*) FROM items WHERE enriched_at IS NOT NULL") == 3


def test_max_jobs(session_factory, db_url: str) -> None:
    for n in range(3):
        save_chat(session_factory, n)
    report = run_worker(session_factory, make_services(db_url), once=True, max_jobs=2)
    assert report.done == 2


def test_temporary_error_retries_with_backoff(session_factory, db: Engine, db_url: str) -> None:
    item_id = save_chat(session_factory, 1)
    llm = FakeLLM(error=TemporaryLLMError("overloaded"))
    report = run_worker(session_factory, make_services(db_url, llm=llm), once=True)
    assert report.retrying == 1
    assert job_row(db, item_id) == ("queued", 1, True)  # back in the queue, later
    payload = scalar(
        db, "SELECT payload FROM events WHERE type = 'enrich_failed' AND item_id = :i", i=item_id
    )
    assert isinstance(payload, dict)
    assert payload["will_retry"] is True
    assert "overloaded" in payload["error"]


def test_refusal_fails_permanently_and_can_be_retried(
    session_factory, db: Engine, db_url: str
) -> None:
    item_id = save_chat(session_factory, 1)
    llm = FakeLLM(error=RefusedError("general_harms", "declined"))
    report = run_worker(session_factory, make_services(db_url, llm=llm), once=True)
    assert report.failed == 1
    assert job_row(db, item_id)[:2] == ("failed", 1)

    with session_factory.begin() as s:
        assert jobs.retry_failed(s, jobs.ENRICH) == 1
        assert jobs.retry_failed(s, jobs.ENRICH) == 0  # nothing left to retry
    assert job_row(db, item_id) == ("queued", 0, False)

    report = run_worker(session_factory, make_services(db_url), once=True)
    assert report.done == 1


def test_bad_credentials_stop_the_worker_without_burning_jobs(
    session_factory, db: Engine, db_url: str
) -> None:
    item_id = save_chat(session_factory, 1)
    save_chat(session_factory, 2)
    llm = FakeLLM(error=LLMAuthError("no Anthropic API key configured"))
    with pytest.raises(WorkerStoppedError, match="API key"):
        run_worker(session_factory, make_services(db_url, llm=llm), once=True)
    assert job_row(db, item_id) == ("queued", 0, False)  # handed back, attempt not counted
    assert len(llm.calls) == 1  # stopped at the first job


def test_jobs_left_running_by_a_dead_worker_are_requeued(
    session_factory, db: Engine, db_url: str
) -> None:
    item_id = save_chat(session_factory, 1)
    with session_factory.begin() as s:
        jobs.claim(s, "dead-worker")
        s.execute(text("UPDATE jobs SET locked_at = now() - interval '1 hour'"))
    report = run_worker(session_factory, make_services(db_url), once=True)
    assert report.requeued_stale == 1
    assert report.done == 1
    assert job_row(db, item_id)[0] == "done"


def test_a_youtube_block_stops_the_worker_and_keeps_videos_waiting(
    session_factory, db: Engine, db_url: str
) -> None:
    chat = save_chat(session_factory, 1)
    with session_factory.begin() as s:
        videos = [
            capture(
                s,
                CaptureRequest(
                    url=f"https://www.youtube.com/watch?v=aaaaaaaaaa{n}", source=Source.YOUTUBE
                ),
                actor="test",
            ).item_id
            for n in range(3)
        ]
    web = FakeWeb(
        {"www.youtube.com/oembed": json_response({"title": "A talk", "author_name": "C"})}
    )
    llm = FakeLLM()
    blocked = FakeTranscripts(error=FetchBlockedError("YouTube is refusing"))
    services = make_services(db_url, web=web, llm=llm, transcripts=blocked)

    report = run_worker(session_factory, services, once=True)

    assert report.blocked == "YouTube is refusing"
    assert (report.done, report.retrying, report.failed) == (1, 0, 0)  # just the chat
    assert len(llm.calls) == 1  # no paid card for a blocked video
    assert len([r for r in web.requests if r.url.path == "/oembed"]) == 1  # stopped at the first
    assert job_row(db, chat)[0] == "done"
    for video in videos:
        assert job_row(db, video) == ("queued", 0, False)  # still waiting, no attempt used up
    assert (
        scalar(db, "SELECT count(*) FROM items WHERE source = 'youtube' AND enriched_at IS NULL")
        == 3
    )
    payload = scalar(
        db, "SELECT payload FROM events WHERE type = 'fetch_failed' AND item_id = :i", i=videos[0]
    )
    assert isinstance(payload, dict)
    assert (payload["blocked"], payload["will_retry"]) == (True, True)

    # later, once YouTube answers again, the same queue simply continues
    from backlog_brain.fetchers import Snippet

    services = make_services(
        db_url, web=web, llm=llm, transcripts=FakeTranscripts([Snippet("hello", 0, 60)])
    )
    again = run_worker(session_factory, services, once=True)
    assert (again.done, again.blocked) == (3, None)
