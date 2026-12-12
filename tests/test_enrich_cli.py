"""`backlog worker` / `backlog enrich` / stats line, with fake services injected."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import Engine
from typer.testing import CliRunner

from backlog_brain import cli
from backlog_brain.capture import CaptureRequest, capture
from backlog_brain.config import get_settings
from backlog_brain.db import make_session_factory
from backlog_brain.fetchers import FetchBlockedError
from backlog_brain.llm import LLMAuthError, RefusedError
from backlog_brain.models import Source
from tests.conftest import scalar
from tests.fakes import FakeLLM, FakeTranscripts, make_services

pytestmark = pytest.mark.db


@pytest.fixture
def runner(db: Engine, db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[CliRunner]:
    monkeypatch.setenv("DATABASE_URL", db_url)
    get_settings.cache_clear()
    yield CliRunner()
    get_settings.cache_clear()


def use_fakes(monkeypatch: pytest.MonkeyPatch, db_url: str, llm: FakeLLM | None = None) -> None:
    monkeypatch.setattr(cli, "build_services", lambda settings: make_services(db_url, llm=llm))


def flat(output: str) -> str:
    return " ".join(output.split())


def add_chat(db: Engine, n: int = 1) -> int:
    with make_session_factory(db).begin() as s:
        return capture(
            s,
            CaptureRequest(
                url=f"https://claude.ai/chat/{n}",
                source=Source.CLAUDE,
                title=f"Chat {n}",
                raw_content="User:\nhi\n\nClaude:\nhello",
            ),
            actor="test",
        ).item_id


def test_enrich_item_prints_the_card(runner, db: Engine, db_url, monkeypatch) -> None:
    use_fakes(monkeypatch, db_url)
    item_id = add_chat(db)
    result = runner.invoke(cli.app, ["enrich", "--item", str(item_id)])
    assert result.exit_code == 0, result.output
    out = flat(result.output)
    assert "A guide to background jobs using only Postgres." in out
    assert "postgres, job-queues, background-jobs" in out
    assert "Probably saved to build a job queue without Redis." in out
    assert "1200 input + 150 output tokens" in out

    again = runner.invoke(cli.app, ["enrich", "--item", str(item_id)])
    assert "cache hit (no cost)" in flat(again.output)


def test_enrich_needs_exactly_one_option(runner) -> None:
    assert runner.invoke(cli.app, ["enrich"]).exit_code == 2
    assert runner.invoke(cli.app, ["enrich", "--all", "--retry-failed"]).exit_code == 2
    assert runner.invoke(cli.app, ["enrich", "--all", "--redo-blocked"]).exit_code == 2


def test_enrich_all_and_worker_once(runner, db: Engine, db_url, monkeypatch) -> None:
    use_fakes(monkeypatch, db_url)
    add_chat(db, 1)
    add_chat(db, 2)
    result = runner.invoke(cli.app, ["worker", "--once"])
    assert result.exit_code == 0, result.output
    assert "2 done" in flat(result.output)

    result = runner.invoke(cli.app, ["enrich", "--all"])
    assert "2 item(s) queued" in flat(result.output)

    stats = runner.invoke(cli.app, ["stats"])
    assert "enriched: 2 of 2 items" in flat(stats.output)
    assert "embeddings: 2" in flat(stats.output)


def test_failed_jobs_and_retry(runner, db: Engine, db_url, monkeypatch) -> None:
    use_fakes(monkeypatch, db_url, llm=FakeLLM(error=RefusedError("general_harms", "no")))
    add_chat(db)
    result = runner.invoke(cli.app, ["worker", "--once"])
    assert "1 failed" in flat(result.output)
    assert "backlog enrich --retry-failed" in flat(result.output)

    result = runner.invoke(cli.app, ["enrich", "--retry-failed"])
    assert "1 failed job(s) queued again" in flat(result.output)
    assert scalar(db, "SELECT count(*) FROM jobs WHERE status = 'queued'") == 1


def test_missing_api_key_explains_what_to_do(runner, db: Engine, db_url, monkeypatch) -> None:
    use_fakes(
        monkeypatch, db_url, llm=FakeLLM(error=LLMAuthError("no Anthropic API key configured"))
    )
    item_id = add_chat(db)
    result = runner.invoke(cli.app, ["worker", "--once"])
    assert result.exit_code == 1
    assert "ANTHROPIC_API_KEY" in flat(result.output)

    result = runner.invoke(cli.app, ["enrich", "--item", str(item_id)])
    assert result.exit_code == 1
    assert "console.anthropic.com" in flat(result.output)


def test_a_block_is_explained_in_plain_words(runner, db: Engine, db_url, monkeypatch) -> None:
    blocked = FakeTranscripts(error=FetchBlockedError("YouTube is refusing caption downloads"))
    monkeypatch.setattr(
        cli, "build_services", lambda settings: make_services(db_url, transcripts=blocked)
    )
    with make_session_factory(db).begin() as s:
        item_id = capture(
            s,
            CaptureRequest(
                url="https://www.youtube.com/watch?v=aaaaaaaaaa1", source=Source.YOUTUBE
            ),
            actor="test",
        ).item_id
    result = runner.invoke(cli.app, ["worker", "--once"])
    assert result.exit_code == 0, result.output
    assert "Stopped early: YouTube is refusing caption downloads" in flat(result.output)
    assert "still waiting" in flat(result.output)

    result = runner.invoke(cli.app, ["enrich", "--item", str(item_id)])
    assert result.exit_code == 1
    assert "YouTube is refusing" in flat(result.output)
