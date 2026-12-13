"""Fakes for Phase 2 tests: no network, no LLM calls, no model downloads."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence
from typing import Any

import httpx2
from pydantic import BaseModel

from backlog_brain.config import PROJECT_ROOT, Settings
from backlog_brain.enrich import Services
from backlog_brain.fetchers import Fetchers, Snippet, TranscriptUnavailableError
from backlog_brain.llm import BriefAnswer, BriefPick, BriefPoint, ClusterName, Enrichment
from backlog_brain.prompts import PromptTemplates

ARTICLE_HTML = """<!doctype html>
<html><head>
<title>Running job queues on Postgres | Example Blog</title>
<meta property="og:title" content="Running job queues on Postgres">
<meta name="author" content="Ada Example">
</head><body>
<nav>Home | About | Subscribe</nav>
<article>
<h1>Running job queues on Postgres</h1>
<p>Most small projects do not need Redis or a message broker to run background jobs. A single
table in Postgres, claimed with SELECT ... FOR UPDATE SKIP LOCKED, gives you a reliable queue
that many workers can share without stepping on each other.</p>
<p>The trick is that SKIP LOCKED lets each worker take the next unlocked row and move on, so
two workers never block each other waiting for the same job, and a crashed worker simply
releases its lock when its transaction ends.</p>
<p>Retries are a matter of storing an attempt counter and a run_after timestamp, then pushing
run_after into the future with exponential backoff whenever a job fails.</p>
<p>Deduplication is a partial unique index on a dedupe key, limited to jobs that are still
queued or running, so the same work is never queued twice while it is pending.</p>
</article>
<footer>Copyright Example Blog</footer>
</body></html>"""

DEFAULT_CARD = Enrichment(
    summary_lines=[
        "A guide to background jobs using only Postgres.",
        "SKIP LOCKED lets many workers share one jobs table safely.",
        "Useful for small apps that want to avoid Redis.",
    ],
    tags=["Postgres", "Job Queues", "postgres", "background_jobs"],
    est_minutes=7,
    why_saved_guess="Probably saved to build a job queue without Redis.",
)

DEFAULT_BRIEF = BriefAnswer(
    overview="These items explain how to run background jobs on Postgres.",
    key_ideas=[
        BriefPoint(text="One table with SKIP LOCKED is enough for a queue.", item_numbers=[1, 2]),
        BriefPoint(text="Retries need an attempt counter.", item_numbers=[2]),
    ],
    agreements=[BriefPoint(text="Both skip Redis.", item_numbers=[1, 2])],
    disagreements=[],
    read_in_full=[BriefPick(item_number=1, reason="It has the full worked example.")],
    skip=[BriefPick(item_number=2, reason="The summary gives the point.")],
)


class FakeLLM:
    model = "fake-haiku"

    def __init__(self, card: Enrichment = DEFAULT_CARD, error: Exception | None = None) -> None:
        self.card = card
        self.error = error
        self.calls: list[tuple[str, str]] = []
        self.cluster_names: list[ClusterName] = []  # answers in order; then "Topic 1", "Topic 2"...
        self.briefs: list[BriefAnswer] = []  # answers in order; then DEFAULT_BRIEF
        self.errors: list[Exception] = []  # raised once each, in order, before answering

    def params(self) -> dict[str, object]:
        return {"effort": "low", "max_tokens": 4096}

    def complete(
        self, system: str, user: str, schema: type[BaseModel]
    ) -> tuple[Any, int | None, int | None]:
        self.calls.append((system, user))
        if self.errors:
            raise self.errors.pop(0)
        if self.error is not None:
            raise self.error
        if schema is BriefAnswer:
            return (self.briefs.pop(0) if self.briefs else DEFAULT_BRIEF), 1500, 600
        if schema is ClusterName:
            if self.cluster_names:
                return self.cluster_names.pop(0), 800, 40
            n = len(self.calls)
            return ClusterName(label=f"Topic {n}", description=f"About topic {n}."), 800, 40
        return self.card, 1200, 150


class FakeEmbedder:
    model_name = "fake-embed"
    dim = 4

    def __init__(self) -> None:
        self.calls = 0

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self.calls += 1
        out = []
        for text in texts:
            digest = hashlib.sha256(text.encode()).digest()
            out.append([b / 255 for b in digest[:4]])
        return out


class FakeTranscripts:
    def __init__(
        self, snippets: Sequence[Snippet] | None = None, error: Exception | None = None
    ) -> None:
        self.snippets = snippets
        self.error = error

    def fetch(self, video_id: str) -> Sequence[Snippet]:
        if self.error is not None:
            raise self.error
        if self.snippets is None:
            raise TranscriptUnavailableError("TranscriptsDisabled")
        return self.snippets


Route = Callable[[httpx2.Request], httpx2.Response] | httpx2.Response


class FakeWeb:
    """Routes 'host/path' to canned responses; records every request."""

    def __init__(self, routes: dict[str, Route] | None = None) -> None:
        self.routes = dict(routes or {})
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        key = f"{request.url.host}{request.url.path}"
        route = self.routes.get(key)
        if route is None:
            return httpx2.Response(404, text="not found")
        return route(request) if callable(route) else route

    def fetchers(self, transcripts: Any = None) -> Fetchers:
        client = httpx2.Client(transport=httpx2.MockTransport(self), follow_redirects=True)
        return Fetchers(client, transcripts)


def html(body: str, status: int = 200) -> httpx2.Response:
    return httpx2.Response(status, text=body, headers={"content-type": "text/html; charset=utf-8"})


def json_response(data: Any, status: int = 200) -> httpx2.Response:
    return httpx2.Response(status, json=data)


def make_services(
    db_url: str,
    *,
    web: FakeWeb | None = None,
    llm: FakeLLM | None = None,
    embedder: FakeEmbedder | None = None,
    transcripts: Any = None,
    prompts: PromptTemplates | None = None,
    **settings_overrides: Any,
) -> Services:
    settings = Settings(
        database_url=db_url, prompts_dir=PROJECT_ROOT / "prompts", **settings_overrides
    )
    return Services(
        settings=settings,
        fetchers=(web or FakeWeb()).fetchers(transcripts),
        llm=llm or FakeLLM(),
        embedder=embedder or FakeEmbedder(),
        prompts=prompts,
    )
