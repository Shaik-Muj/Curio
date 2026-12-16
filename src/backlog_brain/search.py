"""Phase 5: search the library by meaning and by words (SPEC §12, D45).

Two candidate lists for a query, each at most `CANDIDATES` items long:

* **meaning**: cosine similarity between the query's embedding and each entity's embedding
  (the same local model as enrichment), keeping matches at or above `MIN_SIMILARITY`;
* **words**: Postgres full-text search (English stemming) over the title, summary, tags and the
  user's own note, ranked by `ts_rank_cd`.

`fuse()` merges them by reciprocal rank fusion: an item scores 1 / (K + rank) for each list it
is in, so one found both ways ranks above one found only one way. Then one item per entity.

Read-only and no network: the embedding model is local. When it can't be loaded the caller
passes no vector, and the search uses words only.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import ColumnElement, exists, func, literal_column, select
from sqlalchemy.orm import Session, aliased

from backlog_brain.library import CLOSED, DONE
from backlog_brain.models import Embedding, Entity, Item

K = 60  # the usual reciprocal-rank-fusion constant: damps the gap between rank 1 and rank 2
CANDIDATES = 50  # per list, before fusing
# bge-small on the real library (2026-12-13, D45): queries about nothing saved ("cooking
# recipes", "quantum physics") still peak at 0.60-0.61; real matches score 0.63 and up.
MIN_SIMILARITY = 0.62
MAX_QUERY_CHARS = 500
BGE_QUERY_PREFIX = "Represent this sentence for searching relevant passages: "

StatusFilter = Literal["open", "done", "all"]
Found = tuple[int, int, float]  # item id, entity id, the list's own score


@dataclass(frozen=True, slots=True)
class Hit:
    item_id: int
    score: float  # the fused score; only the order matters
    similarity: float | None  # cosine similarity to the query, when found by meaning
    words: bool  # found by full-text search

    @property
    def matched(self) -> str:
        if self.similarity is not None and self.words:
            return "both"
        return "words" if self.words else "meaning"


def query_text(model: str, query: str) -> str:
    """BGE's English models want short queries prefixed when they search longer passages."""
    if model.startswith("BAAI/bge-") and "-en" in model:
        return BGE_QUERY_PREFIX + query
    return query


def _filters(source: str | None, status: StatusFilter) -> list[ColumnElement[bool]]:
    """`source`: this save came from there. `status` is the whole thing's (D49): it is open
    while any of its saves is, and done when none is open and one is done."""
    where: list[ColumnElement[bool]] = []
    if source:
        where.append(Item.source == source)
    save = aliased(Item)
    any_open = exists().where(save.entity_id == Item.entity_id, save.status.not_in(CLOSED))
    if status == "open":
        where.append(any_open)
    elif status == "done":
        where += [
            ~any_open,
            exists().where(save.entity_id == Item.entity_id, save.status == DONE),
        ]
    return where


def by_meaning(
    session: Session,
    model: str,
    vector: Sequence[float],
    where: Sequence[ColumnElement[bool]] = (),
    *,
    limit: int = CANDIDATES,
    min_similarity: float = MIN_SIMILARITY,
) -> list[Found]:
    similarity = (1 - Embedding.vector.cosine_distance(list(vector))).label("similarity")
    rows = session.execute(
        select(Item.id, Item.entity_id, similarity)
        .join(Embedding, (Embedding.entity_id == Item.entity_id) & (Embedding.model == model))
        .join(Entity, Entity.id == Item.entity_id)
        .where(Entity.merged_into_id.is_(None), similarity >= min_similarity, *where)
        .order_by(similarity.desc(), Item.id)
        .limit(limit)
    )
    return [(item_id, entity_id, float(score)) for item_id, entity_id, score in rows]


def by_words(
    session: Session,
    query: str,
    where: Sequence[ColumnElement[bool]] = (),
    *,
    limit: int = CANDIDATES,
) -> list[Found]:
    english = literal_column("'english'::regconfig")
    document = func.to_tsvector(
        english,
        func.concat_ws(
            " ",
            Item.title,
            Entity.title,
            Item.summary,
            Item.why_saved,
            func.array_to_string(Item.tags, " "),
        ),
    )
    wanted = func.websearch_to_tsquery(english, query)
    rank = func.ts_rank_cd(document, wanted).label("rank")
    rows = session.execute(
        select(Item.id, Item.entity_id, rank)
        .join(Entity, Entity.id == Item.entity_id)
        .where(Entity.merged_into_id.is_(None), document.op("@@")(wanted), *where)
        .order_by(rank.desc(), Item.id)
        .limit(limit)
    )
    return [(item_id, entity_id, float(score)) for item_id, entity_id, score in rows]


def fuse(meaning: Sequence[Found], words: Sequence[Found], limit: int) -> list[Hit]:
    """Reciprocal rank fusion of the two lists (each best first), one item per entity."""
    scores: dict[int, float] = {}
    entity: dict[int, int] = {}
    similarity: dict[int, float] = {}
    found_by_words: set[int] = set()
    for rank, (item_id, entity_id, score) in enumerate(meaning, start=1):
        scores[item_id] = scores.get(item_id, 0.0) + 1 / (K + rank)
        entity[item_id] = entity_id
        similarity[item_id] = score
    for rank, (item_id, entity_id, _) in enumerate(words, start=1):
        scores[item_id] = scores.get(item_id, 0.0) + 1 / (K + rank)
        entity[item_id] = entity_id
        found_by_words.add(item_id)
    hits: list[Hit] = []
    seen: set[int] = set()
    for item_id in sorted(scores, key=lambda i: (-scores[i], i)):
        if entity[item_id] in seen:
            continue  # the same thing saved from two places: keep its best item
        seen.add(entity[item_id])
        hits.append(
            Hit(item_id, scores[item_id], similarity.get(item_id), item_id in found_by_words)
        )
        if len(hits) == limit:
            break
    return hits


def clean_query(query: str) -> str:
    return " ".join(query.split())[:MAX_QUERY_CHARS]


def search(
    session: Session,
    query: str,
    *,
    model: str,
    vector: Sequence[float] | None,
    source: str | None = None,
    status: StatusFilter = "all",
    limit: int = 10,
) -> list[Hit]:
    """The best `limit` items for `query`, best first.

    `vector` is the embedding of `query_text(model, clean_query(query))`; None searches by words
    only (the embedding model could not be loaded).
    """
    query = clean_query(query)
    if not query:
        return []
    where = _filters(source, status)
    meaning = by_meaning(session, model, vector, where) if vector is not None else []
    return fuse(meaning, by_words(session, query, where), limit)
