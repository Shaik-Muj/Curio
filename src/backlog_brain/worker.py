"""`backlog worker`: process `enrich` jobs from the Postgres queue (SPEC §4 jobs, §12).

Claiming uses FOR UPDATE SKIP LOCKED, so several workers can run side by side. Outcomes:
* success                  -> job done
* temporary error          -> job re-queued with exponential backoff (jobs.fail)
* permanent error/refusal  -> job failed now; `backlog enrich --retry-failed` re-queues it
* bad credentials          -> job handed back untouched and the worker stops (nothing burned)
* site refuses everything  -> same: job handed back, worker stops, try again later (D33)
"""

from __future__ import annotations

import os
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from backlog_brain import jobs
from backlog_brain.enrich import EnrichOutcome, Services, enrich_item
from backlog_brain.events import EventType, record_event
from backlog_brain.fetchers import FetchBlockedError
from backlog_brain.llm import EnrichmentError, LLMAuthError

STALE_AFTER_SECONDS = 15 * 60


class WorkerStoppedError(Exception):
    """Raised when the worker must stop (e.g. the API key was rejected)."""


@dataclass
class WorkerReport:
    done: int = 0
    retrying: int = 0
    failed: int = 0
    requeued_stale: int = 0
    blocked: str | None = None  # why the worker stopped early, if a site blocked it

    @property
    def processed(self) -> int:
        return self.done + self.retrying + self.failed


def worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def run_worker(
    session_factory: sessionmaker[Session],
    services: Services,
    *,
    once: bool = False,
    max_jobs: int | None = None,
    poll_seconds: float = 2.0,
    on_result: Callable[[int, str, EnrichOutcome | None, str | None], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> WorkerReport:
    """Run until the queue is empty (`once`), `max_jobs` are done, a site blocks us, or forever."""
    me = worker_id()
    report = WorkerReport()
    with session_factory.begin() as session:
        report.requeued_stale = jobs.requeue_stale(session, STALE_AFTER_SECONDS)

    while max_jobs is None or report.processed < max_jobs:
        with session_factory.begin() as session:  # commit the claim straight away
            job = jobs.claim(session, me, kinds=[jobs.ENRICH])
        if job is None:
            if once:
                break
            sleep(poll_seconds)
            continue

        item_id = int(job.payload.get("item_id", 0))
        try:
            outcome = enrich_item(session_factory, services, item_id)
        except KeyboardInterrupt:
            with session_factory.begin() as session:  # Ctrl+C mid-job: hand it back untouched
                jobs.release(session, job.id)
            raise
        except LLMAuthError as exc:
            with session_factory.begin() as session:
                jobs.release(session, job.id)
            raise WorkerStoppedError(str(exc)) from exc
        except FetchBlockedError as exc:
            with session_factory.begin() as session:
                jobs.release(session, job.id)
            report.blocked = str(exc)
            break
        except Exception as exc:
            permanent = isinstance(exc, EnrichmentError) and exc.permanent
            message = f"{type(exc).__name__}: {exc}"[:2000]
            with session_factory.begin() as session:
                status = jobs.fail(session, job.id, message, permanent=permanent)
                record_event(
                    session,
                    EventType.ENRICH_FAILED,
                    actor="worker",
                    item_id=item_id or None,
                    payload={
                        "job_id": job.id,
                        "attempt": job.attempts,
                        "error": message,
                        "will_retry": status == "queued",
                    },
                )
            if status == "queued":
                report.retrying += 1
            else:
                report.failed += 1
            if on_result:
                on_result(item_id, status or "failed", None, message)
            continue

        with session_factory.begin() as session:
            jobs.complete(session, job.id)
        report.done += 1
        if on_result:
            on_result(item_id, "done", outcome, None)
    return report
