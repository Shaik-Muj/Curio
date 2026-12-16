"""Phase 6, the librarian: saves that lead to the same page become one thing (SPEC D46, D48, D52).

Two saves are the same thing only when they lead to the same page, never because of a similar
title or topic:

* the same link: `capture()` already gives them one entity;
* a link that opens a page already saved, such as a short link (bit.ly, t.co) or a redirect.
  Only the worker can tell, because it sees the final address when it reads the page
  (`content_meta.final_url`), so it calls `merge_same_page()` after every fetch.

`landing_page()` decides which page a fetched save stands for. A redirect that ends on a site's
front page, or on a sign-in, consent or paywall page, says nothing about the page itself (dead
links and paywalls end there), so such a save keeps its own link (D52).

`merge()` joins two entities. Items stay one row per save and now point at the survivor; the
merged entity keeps a tombstone (`merged_into_id`), so a later save of its link lands on the
survivor too. `find_merges()` checks the whole library (`kipple merge`).

No network and no LLM here: everything comes from what the worker already stored.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from backlog_brain.events import EventType, record_event
from backlog_brain.models import Entity, Item
from backlog_brain.urls import InvalidURLError, canonicalize

ACTOR = "librarian"

# A path segment (without its file extension) that marks a wall in front of the page.
_WALL_SEGMENTS = frozenset(
    {
        "login", "log-in", "signin", "sign-in", "signup", "sign-up", "register", "auth",
        "authwall", "oauth", "sso", "consent", "paywall", "subscribe", "account", "accounts",
        "checkpoint", "captcha",
    }
)  # fmt: skip
_WALL_HOSTS = ("accounts.", "auth.", "consent.", "login.", "signin.", "sso.")
# A front page: nothing after the host, or only a language ("/en", "/en-us") or "/home".
_FRONT_PATH_RE = re.compile(r"^/(?:[a-z]{2}(?:[-_][a-z]{2})?/?|home/?|index\.\w+)?$", re.IGNORECASE)


def is_dead_end(canonical: str) -> bool:
    """True for a site's front page or a sign-in, consent or paywall page (D52)."""
    parts = urlsplit(canonical)
    if _FRONT_PATH_RE.match(parts.path or "/"):
        return True
    if (parts.hostname or "").startswith(_WALL_HOSTS):
        return True
    segments = (s.lower().split(".")[0] for s in parts.path.split("/") if s)
    return any(segment in _WALL_SEGMENTS for segment in segments)


def landing_page(canonical: str, meta: Mapping[str, Any]) -> str:
    """The page a fetched save stands for: where its link ended up, or its own link.

    Its own link unless the worker followed a redirect to a page that opened (no HTTP error)
    and that is not a dead end, or the save was itself a dead end (a front page saved as such).
    """
    final = meta.get("final_url")
    if not isinstance(final, str) or not final:
        return canonical
    if str(meta.get("error") or "").startswith("HTTP "):
        return canonical  # the redirect ended on an error page
    try:
        target = canonicalize(final)
    except InvalidURLError:
        return canonical
    if target != canonical and is_dead_end(target) and not is_dead_end(canonical):
        return canonical
    return target


@dataclass(frozen=True, slots=True)
class Merge:
    survivor: int  # entity ids
    merged: int
    page: str  # the page both lead to
    items: tuple[int, ...]  # the merged entity's items, now the survivor's


@dataclass(frozen=True, slots=True)
class Planned:
    """A group of entities that lead to the same page (`find_merges`)."""

    survivor: int
    merged: tuple[int, ...]
    page: str


def _redirected(session: Session) -> list[tuple[int, int, str, dict[str, Any]]]:
    """Every save whose link the worker followed to another address."""
    return [
        (item_id, entity_id, canonical, dict(meta or {}))
        for item_id, entity_id, canonical, meta in session.execute(
            select(Item.id, Item.entity_id, Item.canonical_url, Item.content_meta).where(
                Item.canonical_url.is_not(None), Item.content_meta.has_key("final_url")
            )
        )
    ]


def _survivor(session: Session, entity_ids: Iterable[int], pages: Iterable[str]) -> int:
    """The entity saved under one of the pages' own addresses, else the oldest one."""
    ids = sorted(set(entity_ids))
    own = set(
        session.scalars(
            select(Item.entity_id).where(
                Item.entity_id.in_(ids), Item.canonical_url.in_(list(set(pages)))
            )
        )
    )
    return min(own) if own else ids[0]


def merge_same_page(session: Session, item_id: int, *, actor: str = ACTOR) -> list[Merge]:
    """After the worker read this save: join every other thing that leads to the same page."""
    item = session.get(Item, item_id)
    if item is None or item.canonical_url is None:
        return []
    page = landing_page(item.canonical_url, item.content_meta or {})
    found = {item.entity_id}
    found.update(session.scalars(select(Item.entity_id).where(Item.canonical_url == page)))
    for _, entity_id, canonical, meta in _redirected(session):
        if landing_page(canonical, meta) == page:
            found.add(entity_id)
    if len(found) < 2:
        return []
    survivor = _survivor(session, found, [page])
    return [
        merge(session, survivor, other, page=page, actor=actor, item_id=item_id)
        for other in sorted(found - {survivor})
    ]


def find_merges(session: Session) -> list[Planned]:
    """Every group of things in the library that leads to the same page (nothing is changed)."""
    on_page: dict[str, set[int]] = defaultdict(set)
    for entity_id, canonical in session.execute(
        select(Item.entity_id, Item.canonical_url).where(Item.canonical_url.is_not(None))
    ):
        on_page[canonical].add(entity_id)
    targets: set[str] = set()
    for _, entity_id, canonical, meta in _redirected(session):
        page = landing_page(canonical, meta)
        if page != canonical:
            on_page[page].add(entity_id)
            targets.add(page)

    # Join groups that share an entity (union-find), so a chain of pages is one group.
    parent: dict[int, int] = {}

    def root(x: int) -> int:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for entities in on_page.values():
        first, *rest = sorted(entities)
        for other in rest:
            parent[root(other)] = root(first)
    groups: dict[int, set[int]] = defaultdict(set)
    for entities in on_page.values():
        for entity_id in entities:
            groups[root(entity_id)].add(entity_id)

    planned = []
    for members in groups.values():
        if len(members) < 2:
            continue
        pages = sorted(p for p in targets if on_page[p] & members)
        survivor = _survivor(session, members, pages)
        planned.append(
            Planned(survivor, tuple(sorted(members - {survivor})), pages[0] if pages else "")
        )
    return sorted(planned, key=lambda p: p.survivor)


def apply(session: Session, planned: Iterable[Planned], *, actor: str = ACTOR) -> list[Merge]:
    return [
        merge(session, plan.survivor, merged, page=plan.page, actor=actor)
        for plan in planned
        for merged in plan.merged
    ]


def merge(
    session: Session,
    survivor: int,
    merged: int,
    *,
    page: str,
    actor: str,
    item_id: int | None = None,
) -> Merge:
    """Join entity `merged` into `survivor`, in the caller's transaction.

    Its saves (items) move to the survivor, one row per save as before. The survivor keeps its
    own embedding and topic; the merged entity's are moved over only when the survivor has none.
    The merged entity stays as a tombstone, and so do older tombstones that pointed at it.
    """
    if survivor == merged:
        raise ValueError("an entity can't be merged into itself")
    rows = session.execute(
        select(Entity.id, Entity.merged_into_id)
        .where(Entity.id.in_([survivor, merged]))
        .order_by(Entity.id)
        .with_for_update()
    ).all()
    live = {entity_id for entity_id, into in rows if into is None}
    if live != {survivor, merged}:
        raise ValueError(f"entities {survivor} and {merged} must both exist and not be merged")
    ids = {"s": survivor, "m": merged}
    moved = tuple(
        sorted(
            session.scalars(
                text("UPDATE items SET entity_id = :s WHERE entity_id = :m RETURNING id"), ids
            )
        )
    )
    for table, same in (("embeddings", "AND s.model = e.model"), ("cluster_members", "")):
        session.execute(
            text(
                f"DELETE FROM {table} e WHERE e.entity_id = :m AND EXISTS "
                f"(SELECT 1 FROM {table} s WHERE s.entity_id = :s {same})"
            ),
            ids,
        )
        session.execute(text(f"UPDATE {table} SET entity_id = :s WHERE entity_id = :m"), ids)
    session.execute(
        text(
            "UPDATE entities SET updated_at = now(), title = COALESCE(title, "
            "(SELECT title FROM entities WHERE id = :m)) WHERE id = :s"
        ),
        ids,
    )
    session.execute(
        text(
            "UPDATE entities SET merged_into_id = :s, updated_at = now() "
            "WHERE id = :m OR merged_into_id = :m"
        ),
        ids,
    )
    record_event(
        session,
        EventType.ENTITY_MERGED,
        actor=actor,
        item_id=item_id,
        entity_id=survivor,
        payload={"merged": merged, "into": survivor, "page": page, "items": list(moved)},
    )
    session.flush()
    session.expire_all()  # items and entities changed under the ORM's feet
    return Merge(survivor, merged, page, moved)


def counts(session: Session) -> tuple[int, int]:
    """(things that were saved more than once, merged entities kept as tombstones)."""
    multi = session.scalar(
        select(func.count()).select_from(
            select(Item.entity_id).group_by(Item.entity_id).having(func.count() > 1).subquery()
        )
    )
    merged = session.scalar(
        select(func.count()).select_from(Entity).where(Entity.merged_into_id.is_not(None))
    )
    return multi or 0, merged or 0
