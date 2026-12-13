"""Topic briefs (SPEC §12, Phase 4): one short page per topic, written by Groq's gpt-oss-120b.

* `topic_states` says, for every topic, whether its brief is missing, up to date, or has gained
  enough new items to be rewritten.
* `write_briefs` writes the briefs that need it, or the one asked for: load -> prompt -> model
  -> save. No network call inside a transaction. When Groq says "too many for now", it waits as
  long as Groq asks, within limits, and otherwise stops.
* Each rewrite adds a row to `briefs`, so older versions stay.

The model sees each item's card (title, summary, tags), never the full text: the free plan allows
8,000 tokens a minute (D42). It cites items by their number in the prompt; those are turned into
item ids here, and a point that cites no real item is left out.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session, sessionmaker

from backlog_brain.clustering import lock_clusters
from backlog_brain.config import Settings
from backlog_brain.events import EventType, record_event
from backlog_brain.llm import (
    LLM,
    BriefAnswer,
    BriefPick,
    BriefPoint,
    EnrichmentError,
    GroqLLM,
    LLMAuthError,
    LLMResult,
    RateLimitedError,
    cache_key,
    complete_cached,
)
from backlog_brain.models import Brief, Cluster, ClusterMember, Entity, Item
from backlog_brain.prompts import BRIEF, PromptTemplates

MAX_KEY_IDEAS = 6
MAX_POINTS = 3  # agreements, disagreements
MAX_READ = 3
RATE_LIMIT_TRIES = 3
DEFAULT_WAIT = 20.0  # seconds, when Groq says "too many" without saying how long
MAX_WAIT = 90.0  # a longer wait means a daily limit: stop and say so

KINDS = {
    "youtube": "YouTube video",
    "chrome": "Bookmark",
    "x": "X post",
    "claude": "Claude chat",
    "manual": "Saved link",
}

Reason = Literal["new", "grew", "asked"]
Outcome = Literal["written", "unchanged", "changed", "failed"]


class BriefError(Exception):
    """A run that could not start; the message says why."""


def build_brief_llm(settings: Settings) -> GroqLLM:
    key = settings.groq_api_key.get_secret_value() if settings.groq_api_key else None
    return GroqLLM(
        model=settings.brief_model,
        effort=settings.brief_effort,
        max_tokens=settings.brief_max_tokens,
        api_key=key,
    )


# ---------------------------------------------------------------------------- loading


@dataclass(frozen=True, slots=True)
class Member:
    """A topic's member as the brief sees it: its first saved item's card."""

    entity_id: int
    item_id: int
    title: str
    url: str | None  # None for a note without a link
    source: str
    author: str | None
    minutes: int | None
    summary: str
    tags: list[str]
    score: float


@dataclass
class TopicState:
    cluster_id: int
    label: str | None
    description: str | None
    members: list[Member]  # most typical first
    brief_id: int | None = None
    brief_at: datetime | None = None
    request_key: str | None = None
    new_since: int = 0  # members that joined after the latest brief was written
    versions: int = 0

    def reason(self, min_new: int) -> Reason | None:
        """Why this topic needs a (new) brief, or None when its brief is up to date."""
        if self.brief_id is None:
            return "new"
        if self.new_since >= min_new:
            return "grew"
        return None


def topic_states(session: Session) -> list[TopicState]:
    """Every topic with its members and latest brief, largest first."""
    states = {
        cluster_id: TopicState(cluster_id, label, description, [])
        for cluster_id, label, description in session.execute(
            select(Cluster.id, Cluster.label, Cluster.description)
        )
    }
    for row in session.execute(
        select(
            ClusterMember.cluster_id,
            ClusterMember.score,
            Entity.id,
            Item.id,
            func.coalesce(func.nullif(Item.title, ""), Entity.title),
            Item.url,
            Item.source,
            Item.content_meta["author"].astext,
            Item.est_minutes,
            Item.summary,
            Item.tags,
        )
        .join(Entity, Entity.id == ClusterMember.entity_id)
        .join(Item, Item.entity_id == Entity.id)
        .ext(distinct_on(ClusterMember.entity_id))  # one card per entity: the first saved
        .order_by(ClusterMember.entity_id, Item.id)
    ):
        (
            cluster_id,
            score,
            entity_id,
            item_id,
            title,
            url,
            source,
            author,
            minutes,
            summary,
            tags,
        ) = row
        states[cluster_id].members.append(
            Member(
                entity_id,
                item_id,
                _one_line(title or "") or url or "(untitled note)",
                url,
                source,
                author or None,
                minutes,
                summary or "",
                list(tags or ()),
                score if score is not None else 0.0,
            )
        )
    for state in states.values():
        state.members.sort(key=lambda m: (-m.score, m.item_id))

    versions = Counter(
        session.scalars(select(Brief.cluster_id).where(Brief.cluster_id.is_not(None)))
    )
    for cluster_id, brief_id, created_at, request_key, entity_ids in session.execute(
        select(Brief.cluster_id, Brief.id, Brief.created_at, Brief.request_key, Brief.entity_ids)
        .where(Brief.cluster_id.is_not(None))
        .ext(distinct_on(Brief.cluster_id))
        .order_by(Brief.cluster_id, Brief.id.desc())
    ):
        state = states.get(cluster_id)
        if state is None:
            continue
        state.brief_id, state.brief_at, state.request_key = brief_id, created_at, request_key
        state.new_since = len({m.entity_id for m in state.members} - set(entity_ids))
        state.versions = versions[cluster_id]
    return sorted(states.values(), key=lambda s: (-len(s.members), s.cluster_id))


# ---------------------------------------------------------------------------- the prompt


def _one_line(value: str) -> str:
    return " ".join(value.split())


def _site(url: str | None) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.") if url else ""


def member_text(number: int, member: Member) -> str:
    kind = KINDS.get(member.source, "Saved link") if member.url else "Note"
    if member.source == "youtube" and member.author:
        kind += f" by {_one_line(member.author)}"
    elif member.source != "youtube" and _site(member.url):
        kind += f" from {_site(member.url)}"
    if member.minutes:
        kind += f", about {member.minutes} min"
    lines = [
        f"[{number}] {member.title}",
        f"    Kind: {kind}",
        f"    Summary: {_one_line(member.summary) or '(none)'}",
    ]
    if member.tags:
        lines.append(f"    Tags: {', '.join(member.tags)}")
    return "\n".join(lines)


def render_prompt(templates: PromptTemplates, state: TopicState, shown: Sequence[Member]) -> str:
    return templates.render_user(
        label=_one_line(state.label or "") or "(no name yet)",
        description=_one_line(state.description or "") or "(none)",
        count=str(len(state.members)),
        shown=str(len(shown)),
        items="\n\n".join(member_text(n, m) for n, m in enumerate(shown, start=1)),
    )


# ---------------------------------------------------------------------------- the answer


@dataclass
class Body:
    """The answer with item ids in place of prompt numbers, as stored in `briefs.body`."""

    data: dict[str, Any]
    dropped: int  # points or picks left out because they cited no item from the list


def to_body(answer: BriefAnswer, shown: Sequence[Member]) -> Body:
    by_number = {n: m.item_id for n, m in enumerate(shown, start=1)}
    dropped = 0

    def points(values: Sequence[BriefPoint], limit: int) -> list[dict[str, Any]]:
        nonlocal dropped
        out: list[dict[str, Any]] = []
        for point in values:
            text = _one_line(point.text)
            ids = list(dict.fromkeys(by_number[n] for n in point.item_numbers if n in by_number))
            if not text:
                continue
            if not ids:
                dropped += 1
                continue
            if len(out) < limit:
                out.append({"text": text, "items": ids})
        return out

    def picks(values: Sequence[BriefPick], limit: int, taken: set[int]) -> list[dict[str, Any]]:
        nonlocal dropped
        out: list[dict[str, Any]] = []
        for pick in values:
            item_id = by_number.get(pick.item_number)
            reason = _one_line(pick.reason)
            if item_id is None:
                dropped += 1
                continue
            if item_id in taken or not reason or len(out) >= limit:
                continue
            taken.add(item_id)
            out.append({"item": item_id, "reason": reason})
        return out

    read = picks(answer.read_in_full, MAX_READ, set())
    data = {
        "overview": _one_line(answer.overview),
        "key_ideas": points(answer.key_ideas, MAX_KEY_IDEAS),
        "agreements": points(answer.agreements, MAX_POINTS),
        "disagreements": points(answer.disagreements, MAX_POINTS),
        "read_in_full": read,
        "skip": picks(answer.skip, len(shown), {p["item"] for p in read}),
    }
    return Body(data, dropped)


def render_markdown(
    label: str | None,
    body: dict[str, Any],
    shown: Sequence[Member],
    *,
    model: str,
    written: datetime,
    count: int,
) -> str:
    """The brief as markdown (`briefs.content`). Items are cited as [n], listed at the end."""
    numbers = {m.item_id: n for n, m in enumerate(shown, start=1)}
    members = {m.item_id: m for m in shown}
    cited: set[int] = set()

    def cite(ids: Sequence[int]) -> str:
        cited.update(ids)
        return " " + "".join(f"[{numbers[i]}]" for i in ids if i in numbers)

    def bullets(points: Sequence[dict[str, Any]]) -> list[str]:
        return [f"- {p['text']}{cite(p['items'])}" for p in points]

    def picked(picks: Sequence[dict[str, Any]], ordered: bool) -> list[str]:
        lines = []
        for n, pick in enumerate(picks, start=1):
            member = members.get(pick["item"])
            title = member.title if member else f"Item {pick['item']}"
            mark = f"{n}." if ordered else "-"
            lines.append(f"{mark} **{title}**{cite([pick['item']])}: {pick['reason']}")
        return lines

    shown_note = f"{len(shown)} of {count}" if len(shown) < count else str(count)
    out = [
        f"# {label or 'Topic brief'}",
        "",
        f"_Written {written:%Y-%m-%d} by {model} from the summaries of {shown_note} items._",
        "",
        body["overview"],
    ]
    sections = [
        ("Key ideas", bullets(body["key_ideas"])),
        ("Where they agree", bullets(body["agreements"])),
        ("Where they differ", bullets(body["disagreements"])),
        ("Worth reading in full", picked(body["read_in_full"], ordered=True)),
        ("Fine to skip: the summary is enough", picked(body["skip"], ordered=False)),
    ]
    for heading, lines in sections:
        if lines:
            out += ["", f"## {heading}", "", *lines]
    sources = [
        f"[{n}] {members[i].title}: {members[i].url or '(a note, no link)'}"
        for i, n in numbers.items()
        if i in cited
    ]
    if sources:
        out += ["", "## Items", "", *sources]
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------- writing


@dataclass
class BriefResult:
    cluster_id: int
    label: str | None
    size: int
    reason: Reason
    outcome: Outcome
    brief_id: int | None = None
    cache_hit: bool = False
    input_tokens: int = 0
    output_tokens: int = 0
    dropped: int = 0
    error: str | None = None
    stops_run: bool = False  # bad key, or Groq's limit for the day: the next topic would fail too


@dataclass
class BriefsReport:
    model: str
    results: list[BriefResult] = field(default_factory=list)
    up_to_date: int = 0  # topics whose brief needed nothing
    stopped: str | None = None  # why the run ended early, if it did

    @property
    def tokens(self) -> tuple[int, int]:
        paid = [r for r in self.results if not r.cache_hit]
        return sum(r.input_tokens for r in paid), sum(r.output_tokens for r in paid)


def write_briefs(
    session_factory: sessionmaker[Session],
    llm: LLM,
    prompts_dir: Path,
    *,
    max_items: int,
    min_new: int,
    topic: int | None = None,
    every: bool = False,
    actor: str = "cli",
    sleep: Callable[[float], None] = time.sleep,
    on_wait: Callable[[float], None] | None = None,
    on_result: Callable[[BriefResult], None] | None = None,
) -> BriefsReport:
    """Write the briefs that are missing or out of date. `topic` (one topic) and `every` (all of
    them) rewrite even an up-to-date brief, unless nothing that shapes it changed."""
    templates = PromptTemplates.load(prompts_dir, BRIEF)  # fail before any work if missing
    with session_factory() as session:
        states = topic_states(session)
    if topic is not None:
        states = [s for s in states if s.cluster_id == topic]
        if not states:
            raise BriefError(f"there is no topic #{topic} (see `backlog clusters`)")
    report = BriefsReport(llm.model)

    for state in states:
        asked = topic is not None or every
        reason: Reason | None = "asked" if asked else state.reason(min_new)
        if reason is None:
            report.up_to_date += 1
            continue
        result = _write_one(
            session_factory, llm, templates, state, reason, max_items, actor, sleep, on_wait
        )
        report.results.append(result)
        if on_result:
            on_result(result)
        if result.stops_run:
            report.stopped = result.error
            break
    return report


def _write_one(
    session_factory: sessionmaker[Session],
    llm: LLM,
    templates: PromptTemplates,
    state: TopicState,
    reason: Reason,
    max_items: int,
    actor: str,
    sleep: Callable[[float], None],
    on_wait: Callable[[float], None] | None,
) -> BriefResult:
    result = BriefResult(state.cluster_id, state.label, len(state.members), reason, "failed")
    if not state.members:
        result.error = "the topic has no items"
        return result
    shown = state.members[:max_items]
    prompt = render_prompt(templates, state, shown)
    key = cache_key(llm, templates.system, prompt, BriefAnswer)
    if key == state.request_key:
        result.outcome = "unchanged"  # same items, same prompts, same model: same brief
        result.brief_id = state.brief_id
        return result

    try:
        answer = _complete_with_waits(
            session_factory, llm, templates.system, prompt, sleep, on_wait
        )
    except (LLMAuthError, RateLimitedError) as exc:
        result.error, result.stops_run = str(exc), True
        return result
    except EnrichmentError as exc:
        result.error = str(exc)
        return result

    body = to_body(answer.answer, shown)
    result.cache_hit = answer.cache_hit
    result.input_tokens = answer.input_tokens or 0
    result.output_tokens = answer.output_tokens or 0
    result.dropped = body.dropped
    if not body.data["key_ideas"] or not body.data["overview"]:
        result.error = "the answer had no overview or no key idea that cites an item"
        return result

    with session_factory.begin() as session:
        lock_clusters(session)
        current = set(
            session.scalars(
                select(ClusterMember.entity_id).where(ClusterMember.cluster_id == state.cluster_id)
            )
        )
        if current != {m.entity_id for m in state.members}:
            result.outcome = "changed"  # re-sorted while the model was writing: try again
            return result
        content = render_markdown(
            state.label,
            body.data,
            shown,
            model=llm.model,
            written=datetime.now(UTC),
            count=len(state.members),
        )
        brief = Brief(
            cluster_id=state.cluster_id,
            cluster_label=state.label,
            model=llm.model,
            content=content,
            body=body.data,
            entity_ids=sorted(current),
            request_key=key,
            prompt_version=templates.version,
            input_tokens=answer.input_tokens,
            output_tokens=answer.output_tokens,
        )
        session.add(brief)
        session.flush()
        record_event(
            session,
            EventType.BRIEF_GENERATED,
            actor=actor,
            payload={
                "brief_id": brief.id,
                "cluster_id": state.cluster_id,
                "label": state.label,
                "reason": reason,
                "model": llm.model,
                "prompt_version": templates.version,
                "items": len(state.members),
                "shown": len(shown),
                "cache_hit": answer.cache_hit,
                "input_tokens": answer.input_tokens,
                "output_tokens": answer.output_tokens,
                "dropped": body.dropped,
            },
        )
        result.brief_id = brief.id
    result.outcome = "written"
    return result


def _complete_with_waits(
    session_factory: sessionmaker[Session],
    llm: LLM,
    system: str,
    prompt: str,
    sleep: Callable[[float], None],
    on_wait: Callable[[float], None] | None,
) -> LLMResult[BriefAnswer]:
    """One call; on "too many for now" wait as long as Groq asks (up to MAX_WAIT) and retry."""
    for attempt in range(1, RATE_LIMIT_TRIES + 1):
        try:
            return complete_cached(session_factory, llm, system, prompt, BriefAnswer)
        except RateLimitedError as exc:
            wait = exc.retry_after if exc.retry_after is not None else DEFAULT_WAIT
            if wait > MAX_WAIT or attempt == RATE_LIMIT_TRIES:
                raise
            if on_wait:
                on_wait(wait)
            sleep(wait + 1)
    raise AssertionError("unreachable")  # pragma: no cover


# ---------------------------------------------------------------------------- reading


def latest_content(session: Session, cluster_id: int) -> tuple[str, int] | None:
    """The newest brief's markdown and how many versions the topic has, or None."""
    rows = session.scalars(
        select(Brief.content).where(Brief.cluster_id == cluster_id).order_by(Brief.id.desc())
    ).all()
    return (rows[0], len(rows)) if rows else None
