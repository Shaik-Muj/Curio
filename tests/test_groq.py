"""GroqLLM (Phase 4, D42): request shape, strict schema, error mapping. No network: every
request goes to an httpx2.MockTransport."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from typing import Any

import httpx2
import pytest
from pydantic import BaseModel

from backlog_brain.llm import (
    GROQ_URL,
    BriefAnswer,
    GroqLLM,
    LLMAuthError,
    PermanentLLMError,
    RateLimitedError,
    TemporaryLLMError,
    cache_key,
    strict_json_schema,
)
from tests.fakes import DEFAULT_BRIEF

Handler = Callable[[httpx2.Request], httpx2.Response]


def groq(handler: Handler, **kwargs: Any) -> tuple[GroqLLM, list[httpx2.Request]]:
    seen: list[httpx2.Request] = []

    def record(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return handler(request)

    settings = {"model": "openai/gpt-oss-120b", "effort": "medium", "max_tokens": 4096}
    settings |= kwargs
    llm = GroqLLM(api_key="gsk_test", transport=httpx2.MockTransport(record), **settings)
    return llm, seen


def answer(content: str | None = None, finish: str = "stop") -> Handler:
    body = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": DEFAULT_BRIEF.model_dump_json() if content is None else content,
                },
                "finish_reason": finish,
            }
        ],
        "usage": {"prompt_tokens": 3100, "completion_tokens": 900, "total_tokens": 4000},
    }
    return lambda request: httpx2.Response(200, json=body)


def error(status: int, headers: dict[str, str] | None = None) -> Handler:
    body = {"error": {"message": "boom", "type": "invalid_request_error"}}
    return lambda request: httpx2.Response(status, headers=headers, json=body)


def test_request_shape_and_success() -> None:
    llm, seen = groq(answer())
    brief, tokens_in, tokens_out = llm.complete("SYSTEM", "USER", BriefAnswer)
    assert brief == DEFAULT_BRIEF
    assert (tokens_in, tokens_out) == (3100, 900)

    (request,) = seen
    assert str(request.url) == GROQ_URL
    assert request.headers["authorization"] == "Bearer gsk_test"
    body = json.loads(request.content)
    assert body["model"] == "openai/gpt-oss-120b"
    assert body["messages"] == [
        {"role": "system", "content": "SYSTEM"},
        {"role": "user", "content": "USER"},
    ]
    assert body["response_format"] == {
        "type": "json_schema",
        "json_schema": {
            "name": "BriefAnswer",
            "strict": True,  # constrained decoding: the answer always fits the schema
            "schema": strict_json_schema(BriefAnswer),
        },
    }
    assert body["reasoning_effort"] == "medium"
    assert body["include_reasoning"] is False
    assert body["max_completion_tokens"] == 4096
    assert "temperature" not in body


def _objects(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        if node.get("type") == "object":
            yield node
        for value in node.values():
            yield from _objects(value)
    elif isinstance(node, list):
        for value in node:
            yield from _objects(value)


def test_strict_schema_inlines_references_and_requires_every_field() -> None:
    schema = strict_json_schema(BriefAnswer)
    text = json.dumps(schema)
    assert "$ref" not in text
    assert "$defs" not in text
    objects = list(_objects(schema))
    assert len(objects) == 1 + 3 + 2  # the answer, and one per list of points or picks
    for obj in objects:
        assert obj["additionalProperties"] is False
        assert obj["required"] == list(obj["properties"])
    point = schema["properties"]["key_ideas"]["items"]
    assert point["properties"]["item_numbers"] == {
        "description": "Numbers of the items this point comes from",
        "items": {"type": "integer"},
        "type": "array",
    }


def test_strict_schema_keeps_properties_named_like_keywords() -> None:
    class Odd(BaseModel):
        title: str
        default: int = 3

    schema = strict_json_schema(Odd)
    assert list(schema["properties"]) == ["title", "default"]
    assert schema["required"] == ["title", "default"]
    assert "default" not in schema["properties"]["default"]  # the value's default is dropped


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, LLMAuthError),
        (403, LLMAuthError),
        (400, PermanentLLMError),
        (404, PermanentLLMError),
        (413, PermanentLLMError),
        (422, PermanentLLMError),
        (429, RateLimitedError),
        (498, TemporaryLLMError),
        (500, TemporaryLLMError),
        (503, TemporaryLLMError),
    ],
)
def test_error_mapping(status: int, expected: type[Exception]) -> None:
    llm, _ = groq(error(status))
    with pytest.raises(expected):
        llm.complete("s", "u", BriefAnswer)


def test_rate_limit_says_how_long_to_wait() -> None:
    llm, _ = groq(error(429, {"retry-after": "7"}))
    with pytest.raises(RateLimitedError) as caught:
        llm.complete("s", "u", BriefAnswer)
    assert caught.value.retry_after == 7.0
    assert not caught.value.permanent

    llm, _ = groq(error(429))
    with pytest.raises(RateLimitedError) as caught:
        llm.complete("s", "u", BriefAnswer)
    assert caught.value.retry_after is None


def test_network_errors_are_temporary() -> None:
    def unreachable(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("no route to host", request=request)

    llm, _ = groq(unreachable)
    with pytest.raises(TemporaryLLMError):
        llm.complete("s", "u", BriefAnswer)


@pytest.mark.parametrize(
    "handler",
    [
        answer(finish="length"),  # cut off
        answer(content="not json"),
        answer(content='{"overview": 1}'),  # does not fit the schema
        lambda request: httpx2.Response(200, json={"choices": []}),
        lambda request: httpx2.Response(200, text="<html>"),
    ],
)
def test_unusable_answers_are_permanent(handler: Handler) -> None:
    llm, _ = groq(handler)
    with pytest.raises(PermanentLLMError):
        llm.complete("s", "u", BriefAnswer)


def test_no_key_is_an_auth_error_before_any_request() -> None:
    seen: list[httpx2.Request] = []
    llm = GroqLLM(
        model="m",
        effort="low",
        max_tokens=100,
        api_key=None,
        transport=httpx2.MockTransport(lambda r: seen.append(r) or httpx2.Response(200)),
    )
    with pytest.raises(LLMAuthError):
        llm.complete("s", "u", BriefAnswer)
    assert seen == []


def test_settings_are_part_of_the_cache_key() -> None:
    medium, _ = groq(answer())
    low, _ = groq(answer(), effort="low")
    longer, _ = groq(answer(), max_tokens=8000)
    keys = {cache_key(llm, "s", "u", BriefAnswer) for llm in (medium, low, longer)}
    assert len(keys) == 3
    assert medium.params()["provider"] == "groq"
