"""The enrichment pipeline end to end, with fakes for the web, Claude and the embedder."""

from __future__ import annotations

import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from backlog_brain import jobs
from backlog_brain.capture import CaptureRequest, capture
from backlog_brain.enrich import enqueue_all, enqueue_blocked, enrich_item
from backlog_brain.fetchers import Snippet
from backlog_brain.llm import Enrichment, RefusedError
from backlog_brain.models import Embedding, Event, Item, Source
from backlog_brain.prompts import PromptTemplates
from tests.conftest import scalar
from tests.fakes import (
    ARTICLE_HTML,
    FakeEmbedder,
    FakeLLM,
    FakeTranscripts,
    FakeWeb,
    html,
    json_response,
    make_services,
)

pytestmark = pytest.mark.db

ARTICLE = "https://blog.example.org/posts/queues?utm_source=x"


def save(factory: sessionmaker[Session], url: str, source: Source = Source.MANUAL, **kw) -> int:
    with factory.begin() as s:
        return capture(s, CaptureRequest(url=url, source=source, **kw), actor="test").item_id


def item(factory: sessionmaker[Session], item_id: int) -> Item:
    with factory() as s:
        return s.get_one(Item, item_id)


def event_types(factory: sessionmaker[Session], item_id: int) -> list[str]:
    with factory() as s:
        return list(
            s.scalars(select(Event.type).where(Event.item_id == item_id).order_by(Event.id))
        )


def article_web() -> FakeWeb:
    return FakeWeb({"blog.example.org/posts/queues": html(ARTICLE_HTML)})


def test_article_is_fetched_summarized_and_embedded(session_factory, db_url: str) -> None:
    item_id = save(session_factory, ARTICLE, note="for my queue blog post")
    llm, embedder = FakeLLM(), FakeEmbedder()
    services = make_services(db_url, web=article_web(), llm=llm, embedder=embedder)

    outcome = enrich_item(session_factory, services, item_id)

    stored = item(session_factory, item_id)
    assert stored.title == "Running job queues on Postgres"  # filled from the page
    assert stored.raw_content is not None
    assert "SKIP LOCKED" in stored.raw_content
    assert stored.summary == "\n".join(llm.card.summary_lines)
    assert stored.tags == ["postgres", "job-queues", "background-jobs"]
    assert stored.est_minutes == 7
    assert stored.why_saved == "for my queue blog post"  # the user's note is untouched
    assert stored.why_saved_guess == "Probably saved to build a job queue without Redis."
    assert stored.enriched_at is not None
    assert stored.content_meta["fetcher"] == "article"
    assert (outcome.fetch, outcome.cache_hit, outcome.embedded) == ("fetched", False, "created")

    assert event_types(session_factory, item_id) == [
        "captured", "content_fetched", "enriched", "embedded",
    ]  # fmt: skip
    system, user = llm.calls[0]
    assert "personal library" in system
    assert "- Title: Running job queues on Postgres" in user
    assert "- My own note on why I saved it: for my queue blog post" in user
    assert "SKIP LOCKED" in user
    with session_factory() as s:
        vector = s.scalars(select(Embedding)).one()
        assert (vector.model, vector.dim, vector.entity_id) == ("fake-embed", 4, stored.entity_id)


def test_rerun_hits_the_cache_and_skips_unchanged_work(session_factory, db_url: str) -> None:
    item_id = save(session_factory, ARTICLE)
    web, llm, embedder = article_web(), FakeLLM(), FakeEmbedder()
    services = make_services(db_url, web=web, llm=llm, embedder=embedder)
    enrich_item(session_factory, services, item_id)
    requests_after_first = len(web.requests)

    again = enrich_item(session_factory, services, item_id)
    assert (again.fetch, again.cache_hit, again.embedded) == ("not needed", True, "unchanged")
    assert len(llm.calls) == 1  # not billed again
    assert embedder.calls == 1
    assert len(web.requests) == requests_after_first  # content already stored

    tuned = PromptTemplates(system="A different system prompt.", user="Title: $title")
    services.prompts = tuned
    third = enrich_item(session_factory, services, item_id)
    assert not third.cache_hit
    assert len(llm.calls) == 2
    with session_factory() as s:
        versions = s.scalars(
            select(Event.payload["prompt_version"].astext).where(Event.type == "enriched")
        ).all()
    assert versions[-1] == tuned.version
    assert versions[0] != tuned.version


def test_video_minutes_come_from_its_length(session_factory, db_url: str) -> None:
    item_id = save(session_factory, "https://www.youtube.com/watch?v=aaaaaaaaaa1", Source.YOUTUBE)
    web = FakeWeb(
        {"www.youtube.com/oembed": json_response({"title": "Queues talk", "author_name": "Chan"})}
    )
    transcripts = FakeTranscripts([Snippet("hi", 0, 2), Snippet("bye", 120, 5)])  # 125 s
    card = FakeLLM().card.model_copy(update={"est_minutes": 99})
    llm = FakeLLM(card=card)
    services = make_services(db_url, web=web, llm=llm, transcripts=transcripts)

    enrich_item(session_factory, services, item_id)

    stored = item(session_factory, item_id)
    assert stored.est_minutes == 3  # ceil(125 / 60), not Claude's 99
    assert stored.title == "Queues talk"
    assert stored.content_meta["duration_seconds"] == 125
    user = llm.calls[0][1]
    assert "- Channel: Chan" in user
    assert "- Length: 3 min" in user
    assert "Content (video transcript)" in user
    with session_factory() as s:
        source = s.scalar(
            select(Event.payload["est_minutes_from"].astext).where(Event.type == "enriched")
        )
    assert source == "duration"


def test_blocked_fetch_still_produces_a_card(session_factory, db_url: str) -> None:
    item_id = save(session_factory, "https://example.com/paywalled")  # FakeWeb answers 404
    llm = FakeLLM()
    outcome = enrich_item(session_factory, make_services(db_url, llm=llm), item_id)
    assert outcome.fetch == "degraded: HTTP 404"
    assert item(session_factory, item_id).enriched_at is not None
    assert event_types(session_factory, item_id)[1] == "fetch_failed"
    user = llm.calls[0][1]
    assert "Content (not available)" in user
    assert "no content could be retrieved" in user


def test_claude_chats_use_the_imported_text(session_factory, db_url: str) -> None:
    item_id = save(
        session_factory,
        "https://claude.ai/chat/11111111-1111-4111-8111-111111111111",
        Source.CLAUDE,
        title="Postgres queues",
        raw_content="User:\nHow do I build a queue?\n\nClaude:\nUse SKIP LOCKED.",
    )
    web, llm = FakeWeb(), FakeLLM()
    outcome = enrich_item(session_factory, make_services(db_url, web=web, llm=llm), item_id)
    assert outcome.fetch == "not needed"
    assert web.requests == []
    assert "Content (transcript of my chat with Claude)" in llm.calls[0][1]


def test_long_content_is_cut_and_marked(session_factory, db_url: str) -> None:
    item_id = save(
        session_factory,
        "https://claude.ai/chat/22222222-2222-4222-8222-222222222222",
        Source.CLAUDE,
        raw_content="x" * 500,
    )
    llm = FakeLLM()
    enrich_item(session_factory, make_services(db_url, llm=llm, enrich_max_chars=100), item_id)
    user = llm.calls[0][1]
    assert "x" * 100 in user
    assert "x" * 101 not in user
    assert "[content cut here: only the first 100 characters are shown]" in user
    with session_factory() as s:
        truncated = s.scalar(
            select(Event.payload["content_truncated"].astext).where(Event.type == "enriched")
        )
    assert truncated == "true"


def test_refusal_writes_no_card(session_factory, db_url: str) -> None:
    item_id = save(session_factory, ARTICLE)
    llm = FakeLLM(error=RefusedError("general_harms", "declined"))
    with pytest.raises(RefusedError):
        enrich_item(session_factory, make_services(db_url, web=article_web(), llm=llm), item_id)
    stored = item(session_factory, item_id)
    assert stored.enriched_at is None
    assert stored.summary is None
    assert stored.raw_content is not None  # the fetch step still happened and was kept


def test_summary_is_cleaned_to_three_lines(session_factory, db_url: str) -> None:
    item_id = save(session_factory, "https://claude.ai/chat/3", Source.CLAUDE, raw_content="hi")
    card = Enrichment(
        summary_lines=["one\nsplit", " ", "two", "three", "four"],
        tags=[],
        est_minutes=0,
        why_saved_guess="  Probably testing.\x00 ",
    )
    enrich_item(session_factory, make_services(db_url, llm=FakeLLM(card=card)), item_id)
    stored = item(session_factory, item_id)
    assert stored.summary == "one split\ntwo\nthree"
    assert stored.est_minutes == 1  # never below 1
    assert stored.why_saved_guess == "Probably testing."


def test_enqueue_all_skips_items_already_waiting(session_factory, db: Engine) -> None:
    save(session_factory, "https://example.com/a")
    save(session_factory, "https://example.com/b")
    with session_factory.begin() as s:
        assert enqueue_all(s) == 0  # capture already queued both
    with session_factory.begin() as s:
        job = jobs.claim(s, "w")
        assert job is not None
        jobs.complete(s, job.id)
    with session_factory.begin() as s:
        assert enqueue_all(s) == 1
    assert scalar(db, "SELECT count(*) FROM jobs WHERE status = 'queued'") == 2


def test_enqueue_blocked_picks_only_title_cards_made_during_a_block(
    session_factory, db: Engine
) -> None:
    def video(letter: str) -> int:
        return save(session_factory, f"https://youtu.be/{letter * 11}", Source.YOUTUBE)

    blocked, no_captions, redone, never_read = video("a"), video("b"), video("c"), video("d")
    with session_factory.begin() as s:
        s.execute(text("UPDATE jobs SET status = 'done'"))
        for item_id, error, words, enriched in [
            (blocked, "transcript: IpBlocked", None, True),
            (no_captions, "transcript: TranscriptsDisabled", None, True),
            (redone, "transcript: IpBlocked", "the spoken words", True),
            (never_read, "transcript: IpBlocked", None, False),
        ]:
            s.execute(
                text(
                    "UPDATE items SET raw_content = :words, "
                    "enriched_at = CASE WHEN :enriched THEN now() END, "
                    "content_meta = jsonb_build_object('error', CAST(:error AS text)) "
                    "WHERE id = :id"
                ),
                {"words": words, "enriched": enriched, "error": error, "id": item_id},
            )
    with session_factory.begin() as s:
        assert enqueue_blocked(s) == 1
    with session_factory.begin() as s:
        assert enqueue_blocked(s) == 0  # its job is already waiting
    assert scalar(db, "SELECT payload->>'item_id' FROM jobs WHERE status = 'queued'") == str(
        blocked
    )


def test_fetch_never_overwrites_existing_titles(session_factory, db_url: str) -> None:
    item_id = save(session_factory, ARTICLE, title="My own title")
    enrich_item(session_factory, make_services(db_url, web=article_web()), item_id)
    assert item(session_factory, item_id).title == "My own title"
