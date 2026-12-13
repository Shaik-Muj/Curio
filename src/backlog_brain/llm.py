"""Model calls: structured output, error classification, and a response cache.

* `AnthropicLLM` (cards and topic names, Claude Haiku): `client.messages.parse()` with a Pydantic
  model, adaptive thinking with `output_config.effort`. Haiku 5.5 has no server-side refusal
  fallback, so a refusal is handled here as a permanent failure for that request.
* `GroqLLM` (topic briefs, Phase 4, D42): Groq's OpenAI-compatible chat API with a strict JSON
  schema, called with plain httpx2 so nothing new is installed.

Both map their errors onto the same classes and share the `llm_cache`.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

import httpx2
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from backlog_brain.models import LlmCache

if TYPE_CHECKING:  # the SDK takes seconds to import: only commands that call Claude load it
    import anthropic


class Enrichment(BaseModel):
    """The answer's shape is fixed here; tune wording in prompts/, not the JSON."""

    summary_lines: list[str] = Field(description="Exactly 3 short lines summarizing the item")
    tags: list[str] = Field(description="3 to 6 lowercase topic tags")
    est_minutes: int = Field(description="Minutes to read or watch it in full, at least 1")
    why_saved_guess: str = Field(description='One sentence starting with "Probably"')


class ClusterName(BaseModel):
    """Phase 3: what Haiku answers for one topic pile (wording in prompts/cluster_*.md)."""

    label: str = Field(description="Topic name of 2 to 5 words")
    description: str = Field(description="One plain sentence of at most 20 words")


class BriefPoint(BaseModel):
    """Phase 4: one point of a brief and the numbers of the items it comes from."""

    text: str = Field(description="One plain sentence")
    item_numbers: list[int] = Field(description="Numbers of the items this point comes from")


class BriefPick(BaseModel):
    item_number: int = Field(description="The item's number")
    reason: str = Field(description="One short sentence saying why")


class BriefAnswer(BaseModel):
    """Phase 4: one topic's brief (wording in prompts/brief_*.md). Items are cited by the number
    they have in the prompt; `briefs.py` turns those into item ids."""

    overview: str = Field(description="2 or 3 plain sentences on what the topic covers")
    key_ideas: list[BriefPoint] = Field(description="3 to 6 ideas that come up across the items")
    agreements: list[BriefPoint] = Field(description="Up to 3 points several items agree on")
    disagreements: list[BriefPoint] = Field(description="Up to 3 points where the items differ")
    read_in_full: list[BriefPick] = Field(description="Up to 3 items worth reading in full")
    skip: list[BriefPick] = Field(description="Items whose summary already gives the point")


# ---------------------------------------------------------------------------- errors


class EnrichmentError(Exception):
    """Base class. `permanent` errors are not retried by the worker."""

    permanent = False


class TemporaryLLMError(EnrichmentError):
    """Rate limit, overload, server error, network: retry later with backoff."""


class PermanentLLMError(EnrichmentError):
    """Bad request, unknown model, cut-off answer: retrying the same request won't help."""

    permanent = True


class RefusedError(PermanentLLMError):
    def __init__(self, category: str | None, explanation: str | None) -> None:
        super().__init__(f"refused ({category or 'uncategorized'}): {explanation or ''}".strip())
        self.category = category


class RateLimitedError(TemporaryLLMError):
    """Too many requests or tokens for now. `retry_after` is in seconds, when the API says."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class LLMAuthError(EnrichmentError):
    """Missing/invalid API key or no permission: stop the worker, don't burn the queue."""


# ---------------------------------------------------------------------------- client


class LLM(Protocol):
    model: str

    def params(self) -> dict[str, object]: ...

    def complete[T: BaseModel](
        self, system: str, user: str, schema: type[T]
    ) -> tuple[T, int | None, int | None]: ...


class AnthropicLLM:
    def __init__(
        self, *, model: str, effort: str, max_tokens: int, api_key: str | None = None
    ) -> None:
        self.model = model
        self.effort = effort
        self.max_tokens = max_tokens
        self._api_key = api_key
        self._client: anthropic.Anthropic | None = None

    def params(self) -> dict[str, object]:
        return {"effort": self.effort, "max_tokens": self.max_tokens}

    def _get_client(self) -> anthropic.Anthropic:
        # Created on first use, so commands that never call Claude work without a key.
        # api_key=None lets the SDK resolve ANTHROPIC_API_KEY / auth token / `ant` profile.
        import anthropic

        if self._client is None:
            try:
                self._client = (
                    anthropic.Anthropic(api_key=self._api_key)
                    if self._api_key
                    else anthropic.Anthropic()
                )
            except anthropic.AnthropicError as exc:
                raise LLMAuthError(f"no Anthropic credentials found ({exc})") from exc
        return self._client

    def complete[T: BaseModel](
        self, system: str, user: str, schema: type[T]
    ) -> tuple[T, int | None, int | None]:
        import anthropic

        client = self._get_client()
        try:
            response = client.messages.parse(
                model=self.model,
                max_tokens=self.max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_format=schema,
                output_config={"effort": self.effort},
            )
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
            raise LLMAuthError(f"Anthropic API rejected the credentials: {exc.message}") from exc
        except TypeError as exc:
            # The SDK raises a plain TypeError when no API key / token / profile is configured.
            if "authentication method" in str(exc):
                raise LLMAuthError("no Anthropic API key configured") from exc
            raise
        except (anthropic.NotFoundError, anthropic.BadRequestError) as exc:
            raise PermanentLLMError(f"{type(exc).__name__}: {exc.message}") from exc
        except anthropic.RateLimitError as exc:
            raise TemporaryLLMError(f"rate limited: {exc.message}") from exc
        except anthropic.APIStatusError as exc:
            if exc.status_code >= 500:
                raise TemporaryLLMError(f"server error {exc.status_code}") from exc
            raise PermanentLLMError(f"API error {exc.status_code}: {exc.message}") from exc
        except (anthropic.APIConnectionError, anthropic.APITimeoutError) as exc:
            raise TemporaryLLMError(f"network: {exc}") from exc

        if response.stop_reason == "refusal":
            details = response.stop_details
            raise RefusedError(
                getattr(details, "category", None), getattr(details, "explanation", None)
            )
        if response.stop_reason == "max_tokens" or response.parsed_output is None:
            raise PermanentLLMError(
                f"answer cut off (stop_reason={response.stop_reason}); raise ENRICH_MAX_TOKENS"
            )
        usage = response.usage
        return response.parsed_output, usage.input_tokens, usage.output_tokens


GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"


class GroqLLM:
    """Groq's chat completions with a strict JSON schema (Phase 4, D42).

    Strict mode makes Groq decode only answers that fit the schema. The model's own reasoning is
    left out of the reply (`include_reasoning: false`); it still counts toward
    `max_completion_tokens`.
    """

    def __init__(
        self,
        *,
        model: str,
        effort: str,
        max_tokens: int,
        api_key: str | None,
        timeout: float = 120.0,
        transport: httpx2.BaseTransport | None = None,
    ) -> None:
        self.model = model
        self.effort = effort
        self.max_tokens = max_tokens
        self._api_key = api_key
        self._timeout = timeout
        self._transport = transport
        self._client: httpx2.Client | None = None

    def params(self) -> dict[str, object]:
        return {
            "provider": "groq",
            "reasoning_effort": self.effort,
            "max_completion_tokens": self.max_tokens,
        }

    def _get_client(self) -> httpx2.Client:
        if not self._api_key:
            raise LLMAuthError("no Groq API key configured")
        if self._client is None:
            self._client = httpx2.Client(
                timeout=self._timeout,
                transport=self._transport,
                headers={"Authorization": f"Bearer {self._api_key}"},
            )
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def complete[T: BaseModel](
        self, system: str, user: str, schema: type[T]
    ) -> tuple[T, int | None, int | None]:
        client = self._get_client()
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": schema.__name__,
                    "strict": True,
                    "schema": strict_json_schema(schema),
                },
            },
            "reasoning_effort": self.effort,
            "include_reasoning": False,
            "max_completion_tokens": self.max_tokens,
        }
        try:
            response = client.post(GROQ_URL, json=body)
        except httpx2.TimeoutException as exc:
            raise TemporaryLLMError(f"network: Groq did not answer in time ({exc})") from exc
        except httpx2.HTTPError as exc:
            raise TemporaryLLMError(f"network: {exc}") from exc
        if response.status_code != 200:
            raise _groq_error(response)

        try:
            data = response.json()
            choice = data["choices"][0]
            content = choice["message"]["content"]
        except (ValueError, LookupError, TypeError) as exc:
            raise PermanentLLMError("Groq sent an answer in an unexpected shape") from exc
        if choice.get("finish_reason") == "length":
            raise PermanentLLMError("answer cut off (finish_reason=length); raise BRIEF_MAX_TOKENS")
        try:
            answer = schema.model_validate_json(content or "")
        except ValidationError as exc:
            raise PermanentLLMError(
                f"Groq's answer did not fit the schema ({exc.error_count()} problem(s))"
            ) from exc
        usage = data.get("usage") or {}
        return answer, usage.get("prompt_tokens"), usage.get("completion_tokens")


def _groq_error(response: httpx2.Response) -> EnrichmentError:
    code = response.status_code
    try:
        message = str(response.json()["error"]["message"])
    except (ValueError, LookupError, TypeError):
        message = response.text[:200]
    if code in (401, 403):
        return LLMAuthError(f"Groq refused the API key ({code}): {message}")
    if code == 429:
        return RateLimitedError(f"rate limited: {message}", _seconds(response.headers))
    if code == 413:
        return PermanentLLMError(f"request too large for Groq (413): {message}")
    if code >= 500 or code == 498:  # 498: Groq's capacity is full right now
        return TemporaryLLMError(f"Groq server error {code}: {message}")
    return PermanentLLMError(f"Groq API error {code}: {message}")


def _seconds(headers: httpx2.Headers) -> float | None:
    try:
        return max(0.0, float(headers.get("retry-after", "")))
    except ValueError:
        return None


def strict_json_schema(schema: type[BaseModel]) -> dict[str, Any]:
    """The model's JSON schema the way strict structured output wants it: references inlined,
    every property required, no extra properties, and no titles or defaults."""
    raw = schema.model_json_schema()
    defs = raw.pop("$defs", {})

    def fix(node: Any) -> Any:
        if isinstance(node, list):
            return [fix(value) for value in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            return fix(defs[node["$ref"].rsplit("/", 1)[-1]])
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key == "properties":  # property names are data here, never schema keywords
                out[key] = {name: fix(sub) for name, sub in value.items()}
            elif key not in ("title", "default"):
                out[key] = fix(value)
        if out.get("type") == "object":
            out["additionalProperties"] = False
            out["required"] = list(out.get("properties", {}))
        return out

    return fix(raw)


# ---------------------------------------------------------------------------- cache


def _strip_nul(value: Any) -> Any:
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, list):
        return [_strip_nul(v) for v in value]
    if isinstance(value, dict):
        return {k: _strip_nul(v) for k, v in value.items()}
    return value


@dataclass(frozen=True, slots=True)
class LLMResult[T: BaseModel]:
    answer: T
    cache_hit: bool
    model: str
    input_tokens: int | None
    output_tokens: int | None


def cache_key(llm: LLM, system: str, user: str, schema: type[BaseModel]) -> str:
    """Everything that shapes the answer: model, params, both prompts, and the output schema."""
    material = json.dumps(
        {
            "model": llm.model,
            "params": llm.params(),
            "system": system,
            "user": user,
            "schema": schema.model_json_schema(),
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(material.encode()).hexdigest()


def complete_cached[T: BaseModel](
    session_factory: sessionmaker[Session], llm: LLM, system: str, user: str, schema: type[T]
) -> LLMResult[T]:
    key = cache_key(llm, system, user, schema)
    with session_factory() as session:
        row = session.scalars(select(LlmCache).where(LlmCache.key == key)).one_or_none()
        if row is not None:
            return LLMResult(
                schema.model_validate(row.response),
                True,
                row.model,
                row.input_tokens,
                row.output_tokens,
            )
    answer, input_tokens, output_tokens = llm.complete(system, user, schema)
    # Postgres JSONB/text can't hold NUL characters; scrub them from the answer before storing.
    answer = schema.model_validate(_strip_nul(answer.model_dump()))
    with session_factory.begin() as session:
        session.execute(
            pg_insert(LlmCache)
            .values(
                key=key,
                model=llm.model,
                response=answer.model_dump(),
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )
            .on_conflict_do_nothing(index_elements=[LlmCache.key])
        )
    return LLMResult(answer, False, llm.model, input_tokens, output_tokens)
