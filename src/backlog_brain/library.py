"""What the local web page shows (docs/SPEC.md §12, D39): an overview, item lists, marking done.

Everything here only reads, except `set_status`. Every item is in exactly one place: a topic (its
entity is in a cluster), "loose" (read and embedded, but in no cluster) or "waiting" (not read
yet, or read without any text). "Read" means what clustering means by it (`ready_entity_ids`).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel
from sqlalchemy import ColumnElement, Select, Subquery, exists, func, select, update
from sqlalchemy.orm import Session

from backlog_brain import jobs
from backlog_brain.clustering import ready_entity_ids
from backlog_brain.events import EventType, record_event
from backlog_brain.models import (
    Brief,
    Cluster,
    ClusterMember,
    Entity,
    Item,
    ItemStatus,
    Job,
    JobStatus,
)

Reading = Literal["ready", "queued", "title_only", "not_read"]
Place = Literal["loose", "waiting"]
StatusFilter = Literal["open", "done", "all"]

DONE = str(ItemStatus.CONSUMED)
CLOSED = (DONE, str(ItemStatus.ARCHIVED))  # not shown under "not done yet"
ACTIVE_JOBS = (str(JobStatus.QUEUED), str(JobStatus.RUNNING))
MAX_WORDS = 8
MAX_WORD_LENGTH = 60
PREVIEW = 5
_POINT_KEYS = ("key_ideas", "agreements", "disagreements")  # in a brief's stored body
_PICK_KEYS = ("read_in_full", "skip")


class Card(BaseModel):
    id: int
    source: str
    title: str
    url: str | None  # None for a note saved without a link (D44)
    site: str
    author: str | None
    summary: str | None
    tags: list[str]
    minutes: int | None
    status: str
    note: str | None  # the user's own why_saved, never the AI guess
    saved_at: datetime
    topic_id: int | None
    topic_label: str | None
    # Its place in its topic, most typical first. A topic page numbers its cards with it, so a
    # brief's "[3]" is card 03 in every tab.
    rank: int | None
    reading: Reading


class BriefPoint(BaseModel):
    text: str
    items: list[int]  # item ids


class BriefPick(BaseModel):
    item: int  # item id
    reason: str


class BriefRef(BaseModel):
    """An item a brief cites."""

    item_id: int
    title: str
    url: str | None
    rank: int | None  # its card number in the topic now; None if it has left the topic


class TopicBrief(BaseModel):
    """A topic's latest brief (Phase 4)."""

    id: int
    version: int  # 1 for the first brief of this topic, 2 after one rewrite, ...
    written_at: datetime
    model: str
    count: int  # how many items it was written from
    new_since: int  # items that joined the topic after it was written
    overview: str
    key_ideas: list[BriefPoint]
    agreements: list[BriefPoint]
    disagreements: list[BriefPoint]
    read_in_full: list[BriefPick]
    skip: list[BriefPick]
    refs: list[BriefRef]


class TopicPart(BaseModel):
    """A topic's items with one source and one status, so the page can filter its tiles."""

    source: str
    status: str
    count: int
    minutes: int


class Topic(BaseModel):
    id: int
    number: int  # 1 for the largest topic, 2 for the next, ...: the page shows it as 01, 02
    label: str
    description: str | None
    count: int
    done: int
    minutes_left: int
    sources: dict[str, int]
    parts: list[TopicPart]


class Loose(BaseModel):
    count: int
    preview: list[Card]  # the most recently saved few


class Waiting(BaseModel):
    count: int
    queued: int  # an enrich job is waiting for it
    title_only: int  # read, but no text was found; the card came from the title alone
    not_read: int  # no job and no card (a failed job, usually)
    sources: dict[str, int]


class Overview(BaseModel):
    total: int
    done: int
    ready: int
    sources: dict[str, int]
    topics: list[Topic]  # largest first
    loose: Loose
    waiting: Waiting


class ItemPage(BaseModel):
    total: int
    items: list[Card]
    sources: dict[str, int]  # counts for the same filters, ignoring the source filter
    statuses: dict[str, int]  # "open", "done", "all": the same filters, ignoring the status one
    minutes_left: int  # estimated minutes of the items not done yet, ignoring the status filter
    topic: Topic | None = None
    brief: TopicBrief | None = None  # the topic's latest brief, on a topic's page


@dataclass(frozen=True, slots=True)
class _Flags:
    ready: ColumnElement[bool]
    queued: ColumnElement[bool]
    has_text: ColumnElement[bool]

    @classmethod
    def build(cls, model: str) -> _Flags:
        return cls(
            ready=Item.entity_id.in_(ready_entity_ids(model)),
            queued=exists().where(
                Job.dedupe_key == func.concat(f"{jobs.ENRICH}:item:", Item.id),
                Job.status.in_(ACTIVE_JOBS),
            ),
            has_text=func.btrim(func.coalesce(Item.raw_content, ""), " \n\r\t") != "",
        )


def _ranks() -> Subquery:
    """Every topic item's place in its topic: most typical first, the order of a topic's page."""
    return (
        select(
            Item.id.label("item_id"),
            ClusterMember.cluster_id,
            func.row_number()
            .over(
                partition_by=ClusterMember.cluster_id,
                order_by=(ClusterMember.score.desc().nulls_last(), Item.id),
            )
            .label("rank"),
        )
        .join(ClusterMember, ClusterMember.entity_id == Item.entity_id)
        .subquery("ranks")
    )


def _cards(flags: _Flags) -> Select:
    """Card columns only: never raw_content, which can be megabytes."""
    ranks = _ranks()
    return (
        select(
            Item.id,
            Item.source,
            func.coalesce(func.nullif(Item.title, ""), Entity.title).label("title"),
            Item.url,
            Item.summary,
            Item.tags,
            Item.est_minutes,
            Item.status,
            Item.why_saved,
            Item.saved_at,
            Item.enriched_at,
            Item.content_meta["author"].astext.label("author"),
            ClusterMember.cluster_id,
            Cluster.label.label("topic_label"),
            ranks.c.rank,
            flags.ready.label("ready"),
            flags.queued.label("queued"),
            flags.has_text.label("has_text"),
        )
        .join(Entity, Entity.id == Item.entity_id)
        .outerjoin(ClusterMember, ClusterMember.entity_id == Item.entity_id)
        .outerjoin(Cluster, Cluster.id == ClusterMember.cluster_id)
        .outerjoin(ranks, ranks.c.item_id == Item.id)
    )


def _reading(row: Any) -> Reading:
    if row.ready:
        return "ready"
    if row.queued:
        return "queued"
    if row.enriched_at is not None and not row.has_text:
        return "title_only"
    return "not_read"


def _site(url: str | None) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.") if url else ""


def _card(row: Any) -> Card:
    return Card(
        id=row.id,
        source=row.source,
        title=row.title or row.url or "(untitled note)",
        url=row.url,
        site=_site(row.url),
        author=row.author or None,
        summary=row.summary,
        tags=list(row.tags or ()),
        minutes=row.est_minutes,
        status=row.status,
        note=row.why_saved,
        saved_at=row.saved_at,
        topic_id=row.cluster_id,
        topic_label=row.topic_label,
        rank=row.rank,
        reading=_reading(row),
    )


def topics(session: Session) -> list[Topic]:
    found: dict[int, Topic] = {}
    sources: dict[int, Counter[str]] = {}
    parts: dict[tuple[int, str, str], TopicPart] = {}
    for cluster_id, label, description, source, status, minutes in session.execute(
        select(
            Cluster.id,
            Cluster.label,
            Cluster.description,
            Item.source,
            Item.status,
            Item.est_minutes,
        )
        .join(ClusterMember, ClusterMember.cluster_id == Cluster.id)
        .join(Item, Item.entity_id == ClusterMember.entity_id)
    ):
        topic = found.setdefault(
            cluster_id,
            Topic(
                id=cluster_id,
                number=0,
                label=label or f"Topic {cluster_id}",
                description=description,
                count=0,
                done=0,
                minutes_left=0,
                sources={},
                parts=[],
            ),
        )
        topic.count += 1
        if status == DONE:
            topic.done += 1
        if status not in CLOSED:
            topic.minutes_left += minutes or 0
        sources.setdefault(cluster_id, Counter())[source] += 1
        part = parts.get((cluster_id, source, status))
        if part is None:
            part = parts[cluster_id, source, status] = TopicPart(
                source=source, status=status, count=0, minutes=0
            )
            topic.parts.append(part)
        part.count += 1
        part.minutes += minutes or 0
    for cluster_id, counter in sources.items():
        found[cluster_id].sources = dict(counter.most_common())
        found[cluster_id].parts.sort(key=lambda p: (p.source, p.status))
    ordered = sorted(found.values(), key=lambda t: (-t.count, t.id))
    for number, topic in enumerate(ordered, start=1):
        topic.number = number
    return ordered


def overview(session: Session, model: str) -> Overview:
    rows = session.execute(
        _cards(_Flags.build(model)).order_by(Item.saved_at.desc(), Item.id.desc())
    ).all()
    loose = [row for row in rows if row.ready and row.cluster_id is None]
    not_ready = [row for row in rows if not row.ready]
    waiting = Counter(_reading(row) for row in not_ready)
    return Overview(
        total=len(rows),
        done=sum(row.status == DONE for row in rows),
        ready=sum(bool(row.ready) for row in rows),
        sources=dict(Counter(row.source for row in rows).most_common()),
        topics=topics(session),
        loose=Loose(count=len(loose), preview=[_card(row) for row in loose[:PREVIEW]]),
        waiting=Waiting(
            count=waiting.total(),
            queued=waiting["queued"],
            title_only=waiting["title_only"],
            not_read=waiting["not_read"],
            sources=dict(Counter(row.source for row in not_ready).most_common()),
        ),
    )


def _words(q: str | None) -> list[str]:
    return [word[:MAX_WORD_LENGTH] for word in (q or "").split()][:MAX_WORDS]


def _matches(word: str) -> ColumnElement[bool]:
    """Every word must appear somewhere in the title, summary, note, tags or link."""
    escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    haystack = func.concat_ws(
        " ",
        Item.title,
        Entity.title,
        Item.summary,
        Item.why_saved,
        func.array_to_string(Item.tags, " "),
        Item.url,
    )
    return haystack.ilike(f"%{escaped}%", escape="\\")


def list_items(
    session: Session,
    model: str,
    *,
    topic: int | None = None,
    place: Place | None = None,
    q: str | None = None,
    source: str | None = None,
    status: StatusFilter = "open",
    limit: int = 100,
    offset: int = 0,
) -> ItemPage | None:
    """One page of cards, or None when `topic` names no topic."""
    found = None
    if topic is not None:
        found = next((t for t in topics(session) if t.id == topic), None)
        if found is None:
            return None
    flags = _Flags.build(model)
    where: list[ColumnElement[bool]] = [_matches(word) for word in _words(q)]
    if topic is not None:
        where.append(ClusterMember.cluster_id == topic)
    if place == "loose":
        where += [flags.ready, ClusterMember.cluster_id.is_(None)]
    elif place == "waiting":
        where.append(~flags.ready)
    status_where: list[ColumnElement[bool]] = []
    if status == "open":
        status_where.append(Item.status.not_in(CLOSED))
    elif status == "done":
        status_where.append(Item.status == DONE)
    source_where = [Item.source == source] if source else []
    scope = _cards(flags).where(*where)

    # Counts for the page's filters: each ignores its own filter and keeps the others.
    by_source = scope.where(*status_where).subquery()
    sources = dict(
        session.execute(
            select(by_source.c.source, func.count())
            .group_by(by_source.c.source)
            .order_by(func.count().desc(), by_source.c.source)
        ).all()
    )
    by_status = scope.where(*source_where).subquery()
    statuses = {"open": 0, "done": 0, "all": 0}
    minutes_left = 0
    for item_status, count, minutes in session.execute(
        select(by_status.c.status, func.count(), func.sum(by_status.c.est_minutes)).group_by(
            by_status.c.status
        )
    ):
        statuses["all"] += count
        if item_status == DONE:
            statuses["done"] += count
        if item_status not in CLOSED:
            statuses["open"] += count
            minutes_left += minutes or 0

    order = (
        (ClusterMember.score.desc().nulls_last(), Item.id)
        if topic is not None
        else (Item.saved_at.desc(), Item.id.desc())
    )
    chosen = scope.where(*status_where, *source_where)
    rows = session.execute(chosen.order_by(*order).limit(limit).offset(offset))
    return ItemPage(
        total=statuses[status],
        items=[_card(row) for row in rows],
        sources=sources,
        statuses=statuses,
        minutes_left=minutes_left,
        topic=found,
        brief=topic_brief(session, topic) if topic is not None else None,
    )


def topic_brief(session: Session, topic: int) -> TopicBrief | None:
    """The topic's latest brief, with the items it cites, or None if it has none yet."""
    versions = session.execute(
        select(Brief.id, Brief.created_at, Brief.model, Brief.body, Brief.entity_ids)
        .where(Brief.cluster_id == topic)
        .order_by(Brief.id.desc())
    ).all()
    if not versions:
        return None
    latest = versions[0]
    body: dict[str, Any] = latest.body or {}
    points = {key: [BriefPoint(**p) for p in body.get(key, ())] for key in _POINT_KEYS}
    picks = {key: [BriefPick(**p) for p in body.get(key, ())] for key in _PICK_KEYS}
    cited = list(
        dict.fromkeys(
            [i for values in points.values() for p in values for i in p.items]
            + [p.item for values in picks.values() for p in values]
        )
    )
    ranks = _ranks()
    refs = [
        BriefRef(item_id=item_id, title=title or url or "(untitled note)", url=url, rank=rank)
        for item_id, title, url, rank in session.execute(
            select(
                Item.id,
                func.coalesce(func.nullif(Item.title, ""), Entity.title),
                Item.url,
                ranks.c.rank,
            )
            .join(Entity, Entity.id == Item.entity_id)
            .outerjoin(ranks, (ranks.c.item_id == Item.id) & (ranks.c.cluster_id == topic))
            .where(Item.id.in_(cited))
        )
    ]
    members = set(
        session.scalars(select(ClusterMember.entity_id).where(ClusterMember.cluster_id == topic))
    )
    return TopicBrief(
        id=latest.id,
        version=len(versions),
        written_at=latest.created_at,
        model=latest.model,
        count=len(latest.entity_ids),
        new_since=len(members - set(latest.entity_ids)),
        overview=str(body.get("overview", "")),
        refs=sorted(refs, key=lambda r: (r.rank is None, r.rank or 0, r.item_id)),
        **points,
        **picks,
    )


def cards(session: Session, model: str, item_ids: Iterable[int]) -> dict[int, Card]:
    """The cards of these items, by id (ids with no item are left out)."""
    ids = list(item_ids)
    if not ids:
        return {}
    rows = session.execute(_cards(_Flags.build(model)).where(Item.id.in_(ids)))
    return {row.id: _card(row) for row in rows}


def set_status(
    session: Session,
    model: str,
    item_id: int,
    status: ItemStatus,
    *,
    actor: str,
    note: str | None = None,
) -> Card | None:
    """Change one item's status and log a `status_changed` event. None if there is no such item.

    Setting the status it already has changes nothing and logs nothing. `note` (from the MCP
    tool) is kept in the event only; it never overwrites the item's why_saved.
    """
    current = session.execute(
        select(Item.status, Item.entity_id).where(Item.id == item_id).with_for_update()
    ).one_or_none()
    if current is None:
        return None
    if current.status != str(status):
        session.execute(update(Item).where(Item.id == item_id).values(status=str(status)))
        record_event(
            session,
            EventType.STATUS_CHANGED,
            actor=actor,
            item_id=item_id,
            entity_id=current.entity_id,
            payload={"from": current.status, "to": str(status)} | ({"note": note} if note else {}),
        )
    return _card(session.execute(_cards(_Flags.build(model)).where(Item.id == item_id)).one())
