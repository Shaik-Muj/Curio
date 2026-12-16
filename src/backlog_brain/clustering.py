"""Topic clustering (SPEC §12, Phase 3): group entities by meaning, name groups, keep ids stable.

* `find_groups` is pure math: vectors in, groups out (optional UMAP, then HDBSCAN).
* `match_groups` keeps a cluster's id when a rebuild produces mostly the same group (Jaccard).
* `rebuild` = load -> group -> name with Haiku -> save. No network call inside a transaction.
* `join_new` puts entities that arrived since the last rebuild into the nearest cluster, if it is
  near enough. It never calls Claude.

Only entities with real content behind their card take part: title-only cards are skipped.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from sqlalchemy import Select, delete, func, select, text, tuple_
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from backlog_brain.config import Settings
from backlog_brain.events import EventType, record_event
from backlog_brain.llm import LLM, ClusterName, EnrichmentError, LLMAuthError, complete_cached
from backlog_brain.models import Cluster, ClusterMember, Embedding, Entity, Event, Item
from backlog_brain.prompts import CLUSTER, PromptTemplates

MIN_JACCARD = 0.5  # a rebuilt group keeps an old cluster's id from this overlap up
JOIN_PERCENTILE = 10  # a new entity must be at least as close as a cluster's outer members
NAMING_MEMBERS = 12  # how many of a group's most central members Haiku sees
_LOCK_KEY = 0x4B_52_41_49  # advisory lock: one cluster write at a time


class ClusterError(Exception):
    """A rebuild that saved nothing; the message says why."""


# ---------------------------------------------------------------------------- grouping (pure)


@dataclass(frozen=True, slots=True)
class Params:
    min_size: int
    min_samples: int = 1
    selection: str = "leaf"  # "eom" | "leaf"
    umap_dims: int = 0  # 0 = cluster the embeddings directly
    umap_neighbors: int = 10
    seed: int = 42

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        min_size: int | None = None,
        selection: str | None = None,
        umap_dims: int | None = None,
    ) -> Params:
        return cls(
            min_size=settings.cluster_min_size if min_size is None else min_size,
            min_samples=settings.cluster_min_samples,
            selection=settings.cluster_selection if selection is None else selection,
            umap_dims=settings.cluster_umap_dims if umap_dims is None else umap_dims,
            umap_neighbors=settings.cluster_umap_neighbors,
            seed=settings.cluster_seed,
        )

    def describe(self) -> str:
        umap = (
            f"umap(dims={self.umap_dims}, neighbors={self.umap_neighbors}, seed={self.seed}) + "
            if self.umap_dims
            else ""
        )
        return (
            f"{umap}hdbscan({self.selection}, min_size={self.min_size}, "
            f"min_samples={self.min_samples})"
        )


@dataclass(frozen=True, slots=True)
class Group:
    members: list[int]  # row numbers, most central first
    similarities: list[float]  # cosine similarity to the centroid, same order
    centroid: list[float]
    join_similarity: float  # how close a new entity must be to join later


def find_groups(vectors: np.ndarray, params: Params) -> tuple[list[Group], list[int]]:
    """Groups (largest first) and the rows that fit none."""
    unit = _unit_rows(vectors)
    count = len(unit)
    # HDBSCAN only reports a group when the data splits into at least two.
    if count < 2 * params.min_size:
        return [], list(range(count))

    from sklearn.cluster import HDBSCAN

    labels = (
        HDBSCAN(
            min_cluster_size=params.min_size,
            min_samples=min(params.min_samples, count),
            cluster_selection_method=params.selection,
            copy=True,
        )
        .fit(_reduce(unit, params))
        .labels_
    )
    groups = [_group(unit, np.flatnonzero(labels == k)) for k in range(labels.max() + 1)]
    groups.sort(key=lambda g: (-len(g.members), min(g.members)))
    return groups, np.flatnonzero(labels < 0).tolist()


def _unit_rows(vectors: np.ndarray) -> np.ndarray:
    rows = np.asarray(vectors, dtype=np.float64)
    norms = np.linalg.norm(rows, axis=1, keepdims=True)
    return rows / np.where(norms == 0, 1.0, norms)


def _reduce(unit: np.ndarray, params: Params) -> np.ndarray:
    # Too few rows for UMAP's start-up step: cluster the embeddings directly instead.
    if params.umap_dims == 0 or len(unit) <= params.umap_dims + 2:
        return unit
    import umap  # slow import (numba), so only when asked for

    return umap.UMAP(
        n_components=params.umap_dims,
        n_neighbors=min(params.umap_neighbors, len(unit) - 1),
        min_dist=0.0,
        metric="cosine",
        random_state=params.seed,
        n_jobs=1,
        compatibility_layout=True,  # pinned: a newer UMAP default would change the groups
    ).fit_transform(unit)


def _group(unit: np.ndarray, rows: np.ndarray) -> Group:
    centroid = _unit_rows(unit[rows].mean(axis=0, keepdims=True))[0]
    similarities = unit[rows] @ centroid
    order = np.argsort(-similarities, kind="stable")
    return Group(
        members=rows[order].tolist(),
        similarities=similarities[order].tolist(),
        centroid=centroid.tolist(),
        join_similarity=float(np.percentile(similarities, JOIN_PERCENTILE)),
    )


def match_groups(
    new: Sequence[AbstractSet[int]], old: Mapping[int, AbstractSet[int]]
) -> dict[int, int]:
    """Which old cluster id each new group continues: {position in `new`: old id}.

    Overlap is measured only among entities that were in a cluster before. Otherwise a cluster
    that simply grew a lot (14 -> 80 members, nobody left) would look like a different one.
    """
    known: set[int] = set().union(*old.values()) if old else set()
    candidates = []
    for position, members in enumerate(new):
        before = members & known
        for old_id, old_members in old.items():
            shared = len(before & old_members)
            jaccard = shared / len(before | old_members) if shared else 0.0
            if jaccard >= MIN_JACCARD:
                candidates.append((-jaccard, old_id, position))
    matched: dict[int, int] = {}
    for _, old_id, position in sorted(candidates):
        if position not in matched and old_id not in matched.values():
            matched[position] = old_id
    return matched


# ---------------------------------------------------------------------------- loading


@dataclass(frozen=True, slots=True)
class Doc:
    entity_id: int
    item_id: int
    title: str | None
    summary: str
    tags: list[str]
    vector: list[float]


@dataclass(frozen=True, slots=True)
class _Stored:
    label: str | None
    description: str | None
    members: frozenset[int]


def _eligible(model: str) -> Select:
    """One row per live entity that has an embedding and real content behind its card."""
    return (
        select(
            Entity.id,
            Item.id,
            func.coalesce(Item.title, Entity.title),
            Item.summary,
            Item.tags,
            Embedding.vector,
        )
        .ext(distinct_on(Entity.id))
        .join(Item, Item.entity_id == Entity.id)
        .join(Embedding, (Embedding.entity_id == Entity.id) & (Embedding.model == model))
        .where(
            Entity.merged_into_id.is_(None),
            Item.enriched_at.is_not(None),
            # Blank text is never stored (capture and the worker store NULL instead), and a NULL
            # check doesn't read every transcript: the page runs this on every load.
            Item.raw_content.is_not(None),
        )
        .order_by(Entity.id, Item.id)
    )


def ready_entity_ids(model: str) -> Select:
    """Ids of the entities that can be grouped: read, carded and embedded (see `_eligible`)."""
    return select(_eligible(model).subquery().c[0])


def load_docs(session: Session, model: str) -> list[Doc]:
    return [
        Doc(entity_id, item_id, title, summary or "", list(tags), list(vector))
        for entity_id, item_id, title, summary, tags, vector in session.execute(_eligible(model))
    ]


def _load_stored(session: Session) -> dict[int, _Stored]:
    members: dict[int, set[int]] = {}
    for cluster_id, entity_id in session.execute(
        select(ClusterMember.cluster_id, ClusterMember.entity_id)
    ):
        members.setdefault(cluster_id, set()).add(entity_id)
    return {
        cluster_id: _Stored(label, description, frozenset(members.get(cluster_id, ())))
        for cluster_id, label, description in session.execute(
            select(Cluster.id, Cluster.label, Cluster.description).order_by(Cluster.id)
        )
    }


# ---------------------------------------------------------------------------- full rebuild


@dataclass
class GroupReport:
    cluster_id: int | None  # None for a brand-new cluster (and in a preview)
    label: str | None
    description: str | None
    docs: list[Doc]  # most central first


@dataclass
class RebuildReport:
    method: str
    groups: list[GroupReport]
    ungrouped: list[Doc]
    kept: int = 0
    created: int = 0
    removed: list[str] = field(default_factory=list)  # labels of clusters that went away
    naming_calls: int = 0  # paid calls (cache hits don't count)
    input_tokens: int = 0
    output_tokens: int = 0
    naming_error: str | None = None


def preview(session_factory: sessionmaker[Session], model: str, params: Params) -> RebuildReport:
    """What a rebuild would group, without naming or saving anything."""
    return _plan(session_factory, model, params)[0]


def rebuild(
    session_factory: sessionmaker[Session],
    llm: LLM,
    prompts_dir: Path,
    model: str,
    params: Params,
    *,
    actor: str = "cli",
) -> RebuildReport:
    """Group everything again, name new or changed groups, and save the result."""
    templates = PromptTemplates.load(prompts_dir, CLUSTER)  # fail before any work if missing
    report, groups, stored = _plan(session_factory, model, params)
    if not groups:  # e.g. the embedding model changed: don't wipe the groups that exist
        raise ClusterError("no groups found: too few items are ready, or none are similar enough")
    _name_groups(session_factory, llm, templates, report, stored)
    _save(session_factory, model, groups, report, stored, actor)
    return report


def _plan(
    session_factory: sessionmaker[Session], model: str, params: Params
) -> tuple[RebuildReport, list[Group], dict[int, _Stored]]:
    with session_factory() as session:
        docs = load_docs(session, model)
        stored = _load_stored(session)
    groups, ungrouped = _find(docs, params)
    matched = match_groups(
        [{docs[row].entity_id for row in g.members} for g in groups],
        {cluster_id: s.members for cluster_id, s in stored.items()},
    )
    report = RebuildReport(
        params.describe(),
        [],
        [docs[row] for row in ungrouped],
        kept=len(matched),
        created=len(groups) - len(matched),
        removed=[s.label or "(no name)" for i, s in stored.items() if i not in matched.values()],
    )
    for n, group in enumerate(groups):
        before = stored[matched[n]] if n in matched else None
        report.groups.append(
            GroupReport(
                matched.get(n),
                before.label if before else None,
                before.description if before else None,
                [docs[row] for row in group.members],
            )
        )
    return report, groups, stored


def _find(docs: Sequence[Doc], params: Params) -> tuple[list[Group], list[int]]:
    if not docs:
        return [], []
    return find_groups(np.array([d.vector for d in docs]), params)


def _name_groups(
    session_factory: sessionmaker[Session],
    llm: LLM,
    templates: PromptTemplates,
    report: RebuildReport,
    stored: Mapping[int, _Stored],
) -> None:
    """Ask Haiku for a name where a group is new, changed or still nameless.

    A naming failure never loses the grouping: the group keeps its old name, or stays nameless
    and the next rebuild tries again.
    """

    def unchanged(g: GroupReport) -> bool:
        before = stored.get(g.cluster_id) if g.cluster_id is not None else None
        return bool(before and before.label and before.members == {d.entity_id for d in g.docs})

    for group in report.groups:
        if unchanged(group):
            continue
        taken = [g.label for g in report.groups if g is not group and g.label]
        prompt = templates.render_user(
            count=str(len(group.docs)),
            current_name=group.label or "(none yet)",
            taken_names="; ".join(taken) or "(none yet)",
            members="\n\n".join(_member_text(d) for d in group.docs[:NAMING_MEMBERS]),
        )
        try:
            result = complete_cached(session_factory, llm, templates.system, prompt, ClusterName)
        except LLMAuthError as exc:
            report.naming_error = str(exc)
            return  # every further call would fail the same way
        except EnrichmentError as exc:
            report.naming_error = str(exc)
            continue
        group.label = _one_line(result.answer.label) or group.label
        group.description = _one_line(result.answer.description) or group.description
        if not result.cache_hit:
            report.naming_calls += 1
            report.input_tokens += result.input_tokens or 0
            report.output_tokens += result.output_tokens or 0


def _member_text(doc: Doc) -> str:
    return "\n".join(
        [
            f"- Title: {doc.title or '(no title)'}",
            f"  Summary: {_one_line(doc.summary)}",
            f"  Tags: {', '.join(doc.tags)}",
        ]
    )


def _one_line(value: str) -> str:
    return " ".join(value.split())


def _save(
    session_factory: sessionmaker[Session],
    model: str,
    groups: Sequence[Group],
    report: RebuildReport,
    stored: Mapping[int, _Stored],
    actor: str,
) -> None:
    with session_factory.begin() as session:
        lock_clusters(session)
        if _load_stored(session) != stored:
            raise ClusterError("the saved groups changed while this run was working; run it again")
        kept_ids = [g.cluster_id for g in report.groups if g.cluster_id is not None]
        session.execute(delete(Cluster).where(Cluster.id.not_in(kept_ids)))
        for group, shown in zip(groups, report.groups, strict=True):
            values = {
                "label": shown.label,
                "description": shown.description,
                "method": report.method,
                "embedding_model": model,
                "centroid": group.centroid,
                "join_similarity": group.join_similarity,
            }
            if shown.cluster_id is None:
                cluster = Cluster(**values)
                session.add(cluster)
                session.flush()
                shown.cluster_id = cluster.id
            else:
                cluster = session.get_one(Cluster, shown.cluster_id)
                for name, value in values.items():
                    setattr(cluster, name, value)
                cluster.updated_at = func.now()
        session.flush()
        _save_members(session, groups, report)
        record_event(
            session,
            EventType.CLUSTERS_REBUILT,
            actor=actor,
            payload={
                "method": report.method,
                "embedding_model": model,
                "clusters": [
                    {"id": g.cluster_id, "label": g.label, "size": len(g.docs)}
                    for g in report.groups
                ],
                "ungrouped": [d.entity_id for d in report.ungrouped],
                "kept": kept_ids,
                "removed": [
                    {"id": cluster_id, "label": s.label, "size": len(s.members)}
                    for cluster_id, s in stored.items()
                    if cluster_id not in kept_ids
                ],
                "naming": {
                    "calls": report.naming_calls,
                    "input_tokens": report.input_tokens,
                    "output_tokens": report.output_tokens,
                    "error": report.naming_error,
                },
            },
        )


def _save_members(session: Session, groups: Sequence[Group], report: RebuildReport) -> None:
    rows = [
        {"cluster_id": shown.cluster_id, "entity_id": doc.entity_id, "score": similarity}
        for group, shown in zip(groups, report.groups, strict=True)
        for doc, similarity in zip(shown.docs, group.similarities, strict=True)
    ]
    # Drop what moved or left first (one cluster per entity); staying members keep added_at.
    session.execute(
        delete(ClusterMember).where(
            tuple_(ClusterMember.cluster_id, ClusterMember.entity_id).not_in(
                [(r["cluster_id"], r["entity_id"]) for r in rows]
            )
        )
    )
    insert = pg_insert(ClusterMember).values(rows)
    session.execute(
        insert.on_conflict_do_update(
            index_elements=[ClusterMember.cluster_id, ClusterMember.entity_id],
            set_={"score": insert.excluded.score},
        )
    )


def lock_clusters(session: Session) -> None:
    """One writer at a time for clusters and briefs (held until the transaction ends)."""
    session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _LOCK_KEY})


# ---------------------------------------------------------------------------- incremental


@dataclass(frozen=True, slots=True)
class Joined:
    doc: Doc
    cluster_id: int
    label: str | None
    similarity: float


@dataclass
class JoinReport:
    has_clusters: bool
    joined: list[Joined] = field(default_factory=list)
    waiting: list[Doc] = field(default_factory=list)  # no cluster was near enough


def join_new(
    session_factory: sessionmaker[Session], model: str, *, actor: str = "cli"
) -> JoinReport:
    """Put entities that arrived since the last rebuild into the nearest cluster, if near enough.

    Entities the last rebuild left ungrouped stay ungrouped until the next rebuild.
    """
    with session_factory.begin() as session:
        lock_clusters(session)
        clusters = session.execute(
            select(Cluster.id, Cluster.label, Cluster.centroid, Cluster.join_similarity)
            .where(Cluster.centroid.is_not(None), Cluster.embedding_model == model)
            .order_by(Cluster.id)
        ).all()
        report = JoinReport(has_clusters=bool(clusters))
        if not clusters:
            return report
        known = set(session.scalars(select(ClusterMember.entity_id))) | _left_ungrouped(session)
        new = [d for d in load_docs(session, model) if d.entity_id not in known]
        if not new:
            return report

        similarities = (
            _unit_rows(np.array([d.vector for d in new]))
            @ _unit_rows(np.array([c.centroid for c in clusters])).T
        )
        for doc, row in zip(new, similarities, strict=True):
            nearest = int(row.argmax())
            cluster, similarity = clusters[nearest], float(row[nearest])
            if similarity < (cluster.join_similarity or 0.0):
                report.waiting.append(doc)
                continue
            session.add(
                ClusterMember(cluster_id=cluster.id, entity_id=doc.entity_id, score=similarity)
            )
            record_event(
                session,
                EventType.CLUSTER_JOINED,
                actor=actor,
                item_id=doc.item_id,
                entity_id=doc.entity_id,
                payload={
                    "cluster_id": cluster.id,
                    "similarity": similarity,
                    "needed": cluster.join_similarity,
                },
            )
            report.joined.append(Joined(doc, cluster.id, cluster.label, similarity))
    return report


def _left_ungrouped(session: Session) -> set[int]:
    payload = session.scalars(
        select(Event.payload)
        .where(Event.type == str(EventType.CLUSTERS_REBUILT))
        .order_by(Event.id.desc())
        .limit(1)
    ).one_or_none()
    return set(payload.get("ungrouped", ())) if payload else set()


# ---------------------------------------------------------------------------- listing


@dataclass
class ClusterRow:
    id: int
    label: str | None
    description: str | None
    size: int
    titles: list[str] = field(default_factory=list)


@dataclass
class ClusterList:
    clusters: list[ClusterRow]  # largest first
    ungrouped: list[str]  # titles of eligible entities in no cluster
    not_ready: int  # live entities without an embedding or without real content yet


def list_clusters(session: Session, model: str) -> ClusterList:
    rows = {
        cluster_id: ClusterRow(cluster_id, label, description, 0)
        for cluster_id, label, description in session.execute(
            select(Cluster.id, Cluster.label, Cluster.description)
        )
    }
    members: dict[int, tuple[int, float]] = {}
    for cluster_id, entity_id, score in session.execute(
        select(ClusterMember.cluster_id, ClusterMember.entity_id, ClusterMember.score).order_by(
            ClusterMember.score.desc().nulls_last(), ClusterMember.entity_id
        )
    ):
        members[entity_id] = (cluster_id, score or 0.0)
    titles = {
        entity_id: title or "(no title)"
        for entity_id, title in session.execute(
            select(Entity.id, func.coalesce(Item.title, Entity.title))
            .ext(distinct_on(Entity.id))
            .join(Item, Item.entity_id == Entity.id)
            .order_by(Entity.id, Item.id)
        )
    }
    for entity_id, (cluster_id, _) in members.items():  # already sorted by score
        rows[cluster_id].size += 1
        rows[cluster_id].titles.append(titles.get(entity_id, "(no title)"))

    eligible = list(session.scalars(ready_entity_ids(model)))
    entities = session.scalar(
        select(func.count()).select_from(Entity).where(Entity.merged_into_id.is_(None))
    )
    return ClusterList(
        clusters=sorted(rows.values(), key=lambda r: (-r.size, r.id)),
        ungrouped=[titles.get(e, "(no title)") for e in eligible if e not in members],
        not_ready=(entities or 0) - len(eligible),
    )
