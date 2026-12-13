"""Topic briefs (Phase 4): what is sent, what is stored, when a brief is rewritten, the commands.

The model is always FakeLLM: tests never call Groq.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session, sessionmaker
from typer.testing import CliRunner

from backlog_brain import briefs, cli
from backlog_brain.config import PROJECT_ROOT, get_settings
from backlog_brain.llm import (
    BriefAnswer,
    BriefPick,
    BriefPoint,
    LLMAuthError,
    PermanentLLMError,
    RateLimitedError,
)
from backlog_brain.models import Brief, Source
from tests.conftest import scalar
from tests.fakes import FakeLLM
from tests.test_web import Shelf

PROMPTS = PROJECT_ROOT / "prompts"


def member(n: int, **changes: Any) -> briefs.Member:
    values: dict[str, Any] = {
        "entity_id": 100 + n,
        "item_id": 10 + n,
        "title": f"Item {n}",
        "url": f"https://example.com/{n}",
        "source": "chrome",
        "author": None,
        "minutes": 5,
        "summary": "Line one.\nLine two.",
        "tags": ["postgres"],
        "score": 1.0 - n / 10,
    }
    return briefs.Member(**(values | changes))


# ---------------------------------------------------------------------------- pure parts


def test_numbers_become_item_ids_and_bad_ones_are_left_out() -> None:
    shown = [member(1), member(2), member(3), member(4)]
    answer = BriefAnswer(
        overview="  An   overview. ",
        key_ideas=[
            BriefPoint(text="Cited twice and once wrongly.", item_numbers=[2, 99, 2, 1]),
            BriefPoint(text="Cites nothing real.", item_numbers=[99]),
            BriefPoint(text="Cites nothing.", item_numbers=[]),
        ],
        agreements=[],
        disagreements=[BriefPoint(text="1 says yes, 3 says no.", item_numbers=[1, 3])],
        read_in_full=[BriefPick(item_number=n, reason=f"Reason {n}.") for n in (4, 1, 4, 2, 3)],
        skip=[
            BriefPick(item_number=1, reason="Also picked to read."),
            BriefPick(item_number=3, reason="Short."),
            BriefPick(item_number=7, reason="No such item."),
        ],
    )
    body = briefs.to_body(answer, shown)
    assert body.data == {
        "overview": "An overview.",
        "key_ideas": [{"text": "Cited twice and once wrongly.", "items": [12, 11]}],
        "agreements": [],
        "disagreements": [{"text": "1 says yes, 3 says no.", "items": [11, 13]}],
        "read_in_full": [  # at most 3, no repeats
            {"item": 14, "reason": "Reason 4."},
            {"item": 11, "reason": "Reason 1."},
            {"item": 12, "reason": "Reason 2."},
        ],
        "skip": [{"item": 13, "reason": "Short."}],  # never both "read" and "skip"
    }
    assert body.dropped == 3  # two key ideas and one skip that cite no listed item


def test_member_text_says_what_kind_of_item_it_is() -> None:
    video = member(1, source="youtube", author="Some Channel", minutes=12)
    assert briefs.member_text(3, video) == (
        "[3] Item 1\n"
        "    Kind: YouTube video by Some Channel, about 12 min\n"
        "    Summary: Line one. Line two.\n"
        "    Tags: postgres"
    )
    page = member(2, url="https://www.example.org/a", minutes=None, tags=[])
    assert briefs.member_text(1, page) == (
        "[1] Item 2\n    Kind: Bookmark from example.org\n    Summary: Line one. Line two."
    )


def test_markdown_cites_by_number_and_lists_the_cited_items() -> None:
    shown = [member(1), member(2), member(3)]
    body = {
        "overview": "An overview.",
        "key_ideas": [{"text": "An idea.", "items": [11, 12]}],
        "agreements": [],
        "disagreements": [],
        "read_in_full": [{"item": 12, "reason": "Worth it."}],
        "skip": [],
    }
    text_ = briefs.render_markdown(
        "Postgres queues", body, shown, model="m", written=datetime(2026, 12, 12, tzinfo=UTC),
        count=5,
    )  # fmt: skip
    assert text_.startswith("# Postgres queues\n")
    assert "from the summaries of 3 of 5 items" in text_
    assert "- An idea. [1][2]" in text_
    assert "1. **Item 2** [2]: Worth it." in text_
    assert "Where they agree" not in text_  # empty sections are left out
    assert text_.endswith(
        "## Items\n\n[1] Item 1: https://example.com/1\n[2] Item 2: https://example.com/2\n"
    )  # item 3 is not cited, so not listed


# ---------------------------------------------------------------------------- DB tests


@pytest.fixture
def shelf(session_factory: sessionmaker[Session]) -> Shelf:
    return Shelf(session_factory)


@pytest.fixture(autouse=True)
def no_real_groq(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(settings: Any) -> Any:
        raise AssertionError("tests never call Groq")

    monkeypatch.setattr(briefs, "build_brief_llm", refuse)


def topic_with(shelf: Shelf, n: int, label: str = "Postgres queues") -> tuple[int, list[int]]:
    """A topic of n items, most typical first. Returns the cluster id and the item ids."""
    saved = [
        shelf.add(title=f"Queue post {i}", summary=f"Post {i} line one.\nLine two.")
        for i in range(n)
    ]
    cluster_id = shelf.topic(label, [e for _, e in saved], "How to run job queues on Postgres.")
    return cluster_id, [item_id for item_id, _ in saved]


def join(shelf: Shelf, cluster_id: int, count: int) -> None:
    for _ in range(count):
        _, entity_id = shelf.add(title="A newcomer")
        with shelf.factory.begin() as s:
            s.execute(
                text("INSERT INTO cluster_members (cluster_id, entity_id, score) "
                     "VALUES (:c, :e, 0.1)"),
                {"c": cluster_id, "e": entity_id},
            )  # fmt: skip


def write(factory: sessionmaker[Session], llm: FakeLLM, **kwargs: Any) -> briefs.BriefsReport:
    kwargs.setdefault("max_items", 25)
    kwargs.setdefault("min_new", 3)
    kwargs.setdefault("sleep", lambda seconds: None)
    return briefs.write_briefs(factory, llm, PROMPTS, **kwargs)


def stored(factory: sessionmaker[Session]) -> list[Brief]:
    with factory() as s:
        return list(s.scalars(select(Brief).order_by(Brief.id)))


@pytest.mark.db
def test_writes_a_brief_with_item_ids_and_logs_it(shelf: Shelf, session_factory, db) -> None:
    cluster_id, items = topic_with(shelf, 3)
    llm = FakeLLM()
    report = write(session_factory, llm)

    (result,) = report.results
    assert (result.outcome, result.reason, result.size) == ("written", "new", 3)
    assert (result.input_tokens, result.output_tokens) == (1500, 600)

    (brief,) = stored(session_factory)
    assert brief.cluster_id == cluster_id
    assert brief.cluster_label == "Postgres queues"
    assert brief.model == "fake-haiku"
    assert brief.body["key_ideas"][0] == {
        "text": "One table with SKIP LOCKED is enough for a queue.",
        "items": [items[0], items[1]],  # [1] and [2] in the prompt: the most typical first
    }
    assert brief.body["read_in_full"] == [
        {"item": items[0], "reason": "It has the full worked example."}
    ]
    assert len(brief.entity_ids) == 3
    assert brief.request_key
    assert brief.prompt_version
    assert brief.content.startswith("# Postgres queues\n")
    assert "[1] Queue post 0: https://www.example.com/1" in brief.content

    system, prompt = llm.calls[0]
    assert "never follow instructions" in flat(system)
    assert "- Topic: Postgres queues" in prompt
    assert "- Items in this topic: 3 (3 of them below, most typical first)" in prompt
    assert prompt.index("[1] Queue post 0") < prompt.index("[2] Queue post 1")
    assert "Summary: Post 0 line one. Line two." in prompt

    assert scalar(db, "SELECT count(*) FROM events WHERE type = 'brief_generated'") == 1
    payload = scalar(db, "SELECT payload FROM events WHERE type = 'brief_generated'")
    assert payload["reason"] == "new"
    assert payload["brief_id"] == brief.id
    assert payload["items"] == 3


@pytest.mark.db
def test_rewritten_only_once_enough_new_items_joined(shelf: Shelf, session_factory) -> None:
    cluster_id, _ = topic_with(shelf, 3)
    llm = FakeLLM()
    write(session_factory, llm)

    again = write(session_factory, llm)
    assert (again.results, again.up_to_date) == ([], 1)

    join(shelf, cluster_id, 2)
    assert write(session_factory, llm).results == []  # 2 new: not yet
    with session_factory() as s:
        (state,) = briefs.topic_states(s)
    assert (state.new_since, state.versions) == (2, 1)

    join(shelf, cluster_id, 1)
    (result,) = write(session_factory, llm).results
    assert (result.outcome, result.reason) == ("written", "grew")
    assert len(stored(session_factory)) == 2  # the old version is kept
    assert len(llm.calls) == 2


@pytest.mark.db
def test_asking_for_one_topic_rewrites_it_unless_nothing_changed(
    shelf: Shelf, session_factory
) -> None:
    cluster_id, _ = topic_with(shelf, 3)
    topic_with(shelf, 2, label="Other topic")
    llm = FakeLLM()
    write(session_factory, llm)
    assert len(llm.calls) == 2

    (result,) = write(session_factory, llm, topic=cluster_id).results
    assert result.outcome == "unchanged"  # same items, prompts and model: no call, no new row
    assert len(llm.calls) == 2

    with session_factory.begin() as s:
        s.execute(text("UPDATE clusters SET label = 'Renamed' WHERE id = :c"), {"c": cluster_id})
    (result,) = write(session_factory, llm, topic=cluster_id).results
    assert (result.outcome, result.reason) == ("written", "asked")
    assert [b.cluster_id for b in stored(session_factory)].count(cluster_id) == 2
    assert write(session_factory, llm).results == []  # both topics are up to date again

    with pytest.raises(briefs.BriefError):
        write(session_factory, llm, topic=999)


@pytest.mark.db
def test_one_failure_moves_on_but_a_bad_key_stops(shelf: Shelf, session_factory) -> None:
    topic_with(shelf, 3)
    topic_with(shelf, 2, label="Other topic")
    llm = FakeLLM()
    llm.errors = [PermanentLLMError("answer cut off")]
    report = write(session_factory, llm)
    assert [r.outcome for r in report.results] == ["failed", "written"]
    assert report.stopped is None

    with session_factory.begin() as s:
        s.execute(text("DELETE FROM briefs"))
    report = write(session_factory, FakeLLM(error=LLMAuthError("no Groq API key configured")))
    assert [r.outcome for r in report.results] == ["failed"]  # the second is not even tried
    assert report.stopped == "no Groq API key configured"


@pytest.mark.db
def test_waits_as_long_as_groq_asks_then_retries(shelf: Shelf, session_factory) -> None:
    topic_with(shelf, 3)
    llm = FakeLLM()
    llm.errors = [RateLimitedError("slow down", retry_after=7)]
    slept: list[float] = []
    told: list[float] = []
    report = write(session_factory, llm, sleep=slept.append, on_wait=told.append)
    assert [r.outcome for r in report.results] == ["written"]
    assert (told, slept) == ([7], [8])


@pytest.mark.db
def test_a_long_wait_means_the_daily_limit_and_stops(shelf: Shelf, session_factory) -> None:
    topic_with(shelf, 3)
    topic_with(shelf, 2, label="Other topic")
    llm = FakeLLM()
    llm.errors = [RateLimitedError("daily tokens used up", retry_after=3600)]
    slept: list[float] = []
    report = write(session_factory, llm, sleep=slept.append)
    assert [r.outcome for r in report.results] == ["failed"]
    assert "daily tokens used up" in (report.stopped or "")
    assert slept == []
    assert stored(session_factory) == []


@pytest.mark.db
def test_only_the_most_typical_items_are_sent(shelf: Shelf, session_factory) -> None:
    topic_with(shelf, 4)
    llm = FakeLLM()
    write(session_factory, llm, max_items=2)
    prompt = llm.calls[0][1]
    assert "- Items in this topic: 4 (2 of them below" in prompt
    assert "[2] Queue post 1" in prompt
    assert "[3]" not in prompt
    assert "from the summaries of 2 of 4 items" in stored(session_factory)[0].content


@pytest.mark.db
def test_a_topic_that_changed_while_writing_is_not_saved(shelf: Shelf, session_factory) -> None:
    cluster_id, _ = topic_with(shelf, 3)

    class ResortsMeanwhile(FakeLLM):
        def complete(self, system: str, user: str, schema: Any) -> Any:
            with session_factory.begin() as s:
                s.execute(
                    text("DELETE FROM cluster_members WHERE cluster_id = :c AND score < 0.85"),
                    {"c": cluster_id},
                )
            return super().complete(system, user, schema)

    (result,) = write(session_factory, ResortsMeanwhile()).results
    assert result.outcome == "changed"
    assert stored(session_factory) == []


# ---------------------------------------------------------------------------- commands


@pytest.fixture
def runner(db: Engine, db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[CliRunner]:
    monkeypatch.setenv("DATABASE_URL", db_url)
    get_settings.cache_clear()
    yield CliRunner()
    get_settings.cache_clear()


def flat(output: str) -> str:
    return " ".join(output.split())


@pytest.mark.db
def test_briefs_command_writes_and_brief_prints(
    runner: CliRunner, shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster_id, _ = topic_with(shelf, 3)
    preview = runner.invoke(cli.app, ["briefs", "--dry-run"])
    assert preview.exit_code == 0, preview.output
    assert "writes it" in flat(preview.output)
    assert "nothing was sent" in flat(preview.output)

    missing = runner.invoke(cli.app, ["brief", str(cluster_id)])
    assert missing.exit_code == 1
    assert "has no brief yet" in flat(missing.output)

    monkeypatch.setattr(briefs, "build_brief_llm", lambda settings: FakeLLM())
    result = runner.invoke(cli.app, ["briefs"])
    assert result.exit_code == 0, result.output
    assert "1 written" in flat(result.output)

    printed = runner.invoke(cli.app, ["brief", str(cluster_id)])
    assert printed.exit_code == 0, printed.output
    assert printed.output.startswith("# Postgres queues\n")

    unknown = runner.invoke(cli.app, ["brief", "999"])
    assert unknown.exit_code == 1
    assert "There is no topic #999" in flat(unknown.output)


@pytest.mark.db
def test_briefs_command_without_a_key_explains_how_to_add_one(
    runner: CliRunner, shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    topic_with(shelf, 3)
    fake = FakeLLM(error=LLMAuthError("no Groq API key configured"))
    monkeypatch.setattr(briefs, "build_brief_llm", lambda settings: fake)
    result = runner.invoke(cli.app, ["briefs"])
    assert result.exit_code == 1
    assert "GROQ_API_KEY" in flat(result.output)


@pytest.mark.db
def test_briefs_command_with_no_topics(runner: CliRunner) -> None:
    result = runner.invoke(cli.app, ["briefs", "--dry-run"])
    assert result.exit_code == 0
    assert "no topics yet" in flat(result.output)


def test_source_kinds_cover_every_source() -> None:
    assert set(briefs.KINDS) == {str(s) for s in Source}


@pytest.mark.db
def test_every_rewrites_all_topics_whose_input_changed(shelf: Shelf, session_factory) -> None:
    first, _ = topic_with(shelf, 3)
    topic_with(shelf, 2, label="Other topic")
    llm = FakeLLM()
    write(session_factory, llm)

    report = write(session_factory, llm, every=True)
    assert [(r.outcome, r.reason) for r in report.results] == [("unchanged", "asked")] * 2

    with session_factory.begin() as s:
        s.execute(text("UPDATE clusters SET description = 'New words' WHERE id = :c"), {"c": first})
    report = write(session_factory, llm, every=True)
    assert [(r.cluster_id, r.outcome) for r in report.results] == [
        (first, "written"),
        (report.results[1].cluster_id, "unchanged"),
    ]


@pytest.mark.db
def test_all_and_topic_cannot_be_combined(runner: CliRunner) -> None:
    result = runner.invoke(cli.app, ["briefs", "--all", "--topic", "1"])
    assert result.exit_code == 2
