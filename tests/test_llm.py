"""AnthropicLLM request shape and error mapping (with a fake SDK client), prompts, cache key."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import pytest

from backlog_brain.config import PROJECT_ROOT
from backlog_brain.enrich import normalize_tags
from backlog_brain.llm import (
    AnthropicLLM,
    Enrichment,
    LLMAuthError,
    PermanentLLMError,
    RefusedError,
    TemporaryLLMError,
    cache_key,
)
from backlog_brain.prompts import PromptTemplates
from tests.fakes import DEFAULT_CARD, FakeLLM

REQUEST = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


class FakeMessages:
    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome
        self.kwargs: dict[str, Any] = {}

    def parse(self, **kwargs: Any) -> Any:
        self.kwargs = kwargs
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def llm_with(outcome: Any) -> tuple[AnthropicLLM, FakeMessages]:
    llm = AnthropicLLM(model="claude-haiku-5-5", effort="low", max_tokens=4096, api_key="x")
    messages = FakeMessages(outcome)
    llm._client = SimpleNamespace(messages=messages)  # type: ignore[assignment]
    return llm, messages


def response(stop_reason: str = "end_turn", parsed: Enrichment | None = DEFAULT_CARD, details=None):
    return SimpleNamespace(
        stop_reason=stop_reason,
        stop_details=details,
        parsed_output=parsed,
        usage=SimpleNamespace(input_tokens=900, output_tokens=120),
    )


def status_error(cls: type[anthropic.APIStatusError], code: int) -> anthropic.APIStatusError:
    return cls("boom", response=httpx2.Response(code, request=REQUEST), body=None)


def test_request_shape_and_success() -> None:
    llm, messages = llm_with(response())
    card, tokens_in, tokens_out = llm.complete("SYSTEM", "USER", Enrichment)
    assert card == DEFAULT_CARD
    assert (tokens_in, tokens_out) == (900, 120)
    sent = messages.kwargs
    assert sent["model"] == "claude-haiku-5-5"
    assert sent["output_format"] is Enrichment  # structured outputs via messages.parse
    assert sent["output_config"] == {"effort": "low"}
    assert sent["system"] == "SYSTEM"
    assert sent["messages"] == [{"role": "user", "content": "USER"}]
    assert "temperature" not in sent  # Haiku 5.5 rejects sampling parameters


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (response("refusal", None, SimpleNamespace(category="general_harms", explanation="no")),
         RefusedError),
        (response("max_tokens", None), PermanentLLMError),
        (status_error(anthropic.RateLimitError, 429), TemporaryLLMError),
        (status_error(anthropic.InternalServerError, 500), TemporaryLLMError),
        (status_error(anthropic.BadRequestError, 400), PermanentLLMError),
        (status_error(anthropic.NotFoundError, 404), PermanentLLMError),
        (status_error(anthropic.AuthenticationError, 401), LLMAuthError),
        (status_error(anthropic.PermissionDeniedError, 403), LLMAuthError),
        (anthropic.APIConnectionError(request=REQUEST), TemporaryLLMError),
        (TypeError("Could not resolve authentication method. Expected one of api_key"),
         LLMAuthError),
    ],
)  # fmt: skip
def test_error_mapping(outcome: Any, expected: type[Exception]) -> None:
    llm, _ = llm_with(outcome)
    with pytest.raises(expected):
        llm.complete("s", "u", Enrichment)


def test_refusal_is_permanent_and_keeps_category() -> None:
    llm, _ = llm_with(response("refusal", None, SimpleNamespace(category="bio", explanation="x")))
    with pytest.raises(RefusedError) as caught:
        llm.complete("s", "u", Enrichment)
    assert caught.value.permanent
    assert caught.value.category == "bio"


def test_cache_key_covers_everything_that_shapes_the_answer() -> None:
    base = FakeLLM()
    key = cache_key(base, "system", "user", Enrichment)
    assert key == cache_key(FakeLLM(), "system", "user", Enrichment)
    assert key != cache_key(base, "system!", "user", Enrichment)
    assert key != cache_key(base, "system", "user!", Enrichment)
    other_model = FakeLLM()
    other_model.model = "other"
    assert key != cache_key(other_model, "system", "user", Enrichment)


def test_prompts_load_render_and_version(tmp_path: Path) -> None:
    real = PromptTemplates.load(PROJECT_ROOT / "prompts")
    rendered = real.render_user(
        source="x", url="u", title="T", saved_at="2026-01-01", user_note="n",
        metadata="- Length: 3 min", content_description="d", content="C $not_a_placeholder",
    )  # fmt: skip
    assert "- Title: T" in rendered
    assert "C $not_a_placeholder" in rendered  # values are inserted verbatim

    (tmp_path / "enrich_system.md").write_text("Sys {json: braces ok}", encoding="utf-8")
    (tmp_path / "enrich_user.md").write_text("Item $title costs $$5", encoding="utf-8")
    custom = PromptTemplates.load(tmp_path)
    assert custom.render_user(title="X") == "Item X costs $5"
    assert custom.version != real.version

    (tmp_path / "enrich_user.md").unlink()
    with pytest.raises(FileNotFoundError, match=r"enrich_user\.md"):
        PromptTemplates.load(tmp_path)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (["Postgres", "Job Queues", "postgres", "background_jobs"],
         ["postgres", "job-queues", "background-jobs"]),
        (["C++", "C#", " Machine  Learning ", "---"], ["c++", "c#", "machine-learning"]),
        ([f"t{i}" for i in range(9)], [f"t{i}" for i in range(6)]),
    ],
)  # fmt: skip
def test_normalize_tags(raw: list[str], expected: list[str]) -> None:
    assert normalize_tags(raw) == expected
