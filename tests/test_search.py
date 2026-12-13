"""Phase 5 search: by meaning and by words, merged by rank (docs/SPEC.md §12, D45)."""

from __future__ import annotations

from collections.abc import Sequence

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from backlog_brain.capture import CaptureRequest, capture
from backlog_brain.models import Embedding, Source
from backlog_brain.search import (
    BGE_QUERY_PREFIX,
    MAX_QUERY_CHARS,
    clean_query,
    fuse,
    query_text,
    search,
)

MODEL = "fake-embed"


def test_fuse_puts_items_found_both_ways_first() -> None:
    meaning = [(1, 10, 0.9), (2, 20, 0.8)]
    words = [(3, 30, 0.5), (2, 20, 0.4)]
    hits = fuse(meaning, words, 10)
    assert [h.item_id for h in hits] == [2, 1, 3]
    assert [h.matched for h in hits] == ["both", "meaning", "words"]
    assert (hits[0].similarity, hits[2].similarity) == (0.8, None)


def test_fuse_keeps_one_item_per_thing_and_the_limit() -> None:
    meaning = [(1, 10, 0.9), (2, 10, 0.9), (3, 30, 0.7)]  # items 1 and 2: one thing, two saves
    assert [h.item_id for h in fuse(meaning, [], 10)] == [1, 3]
    assert [h.item_id for h in fuse(meaning, [], 1)] == [1]
    assert fuse([], [], 10) == []


def test_fuse_breaks_ties_by_item_id() -> None:
    assert [h.item_id for h in fuse([(5, 50, 0.9)], [(4, 40, 1.0)], 10)] == [4, 5]


def test_query_text_prefixes_bge_english_models_only() -> None:
    assert query_text("BAAI/bge-small-en-v1.5", "agents") == BGE_QUERY_PREFIX + "agents"
    assert query_text("fake-embed", "agents") == "agents"


def test_clean_query_folds_spaces_and_caps_length() -> None:
    assert clean_query("  local \n  llm ") == "local llm"
    assert len(clean_query("x" * 2000)) == MAX_QUERY_CHARS


# ---------------------------------------------------------------------------- DB tests


class Library:
    def __init__(self, factory: sessionmaker[Session]) -> None:
        self.factory = factory
        self.n = 0

    def save(
        self,
        title: str,
        *,
        summary: str = "A summary.",
        tags: Sequence[str] = (),
        vector: Sequence[float] = (0, 0, 1),
        source: Source = Source.CHROME,
        note: str | None = None,
        status: str | None = None,
    ) -> int:
        self.n += 1
        with self.factory.begin() as s:
            saved = capture(
                s,
                CaptureRequest(
                    url=f"https://example.com/{self.n}",
                    source=source,
                    title=title,
                    note=note,
                    raw_content="text",
                ),
                actor="test",
            )
            s.execute(
                text("UPDATE items SET summary = :s, tags = :t, status = COALESCE(:st, status) "
                     "WHERE id = :id"),
                {"s": summary, "t": list(tags), "st": status, "id": saved.item_id},
            )  # fmt: skip
            s.add(Embedding(entity_id=saved.entity_id, model=MODEL, dim=3, vector=list(vector)))
        return saved.item_id

    def find(self, query: str, vector: Sequence[float] | None = None, **filters) -> list[int]:
        with self.factory() as s:
            return [h.item_id for h in search(s, query, model=MODEL, vector=vector, **filters)]


@pytest.fixture
def lib(session_factory: sessionmaker[Session]) -> Library:
    return Library(session_factory)


@pytest.mark.db
def test_words_match_stemmed_words_in_titles_summaries_tags_and_notes(lib: Library) -> None:
    agents = lib.save("Running agents", summary="How agents plan their work.")
    noted = lib.save("Pasta at home", summary="Recipes.", note="for the agent workshop")
    tagged = lib.save("Weekend reading", tags=("planning",))
    lib.save("Gardening", summary="Tomatoes and beans.")

    assert set(lib.find("agent")) == {agents, noted}
    assert set(lib.find("plans")) == {agents, tagged}
    assert lib.find("submarine") == []
    assert lib.find("   ") == []


@pytest.mark.db
def test_meaning_keeps_close_matches_only(lib: Library) -> None:
    close = lib.save("Close", vector=(1, 0, 0))
    near = lib.save("Near", vector=(0.8, 0.6, 0))  # similarity 0.8
    lib.save("Far", vector=(0, 1, 0))  # similarity 0
    assert lib.find("words that match nothing", vector=(1, 0, 0)) == [close, near]


@pytest.mark.db
def test_an_item_found_both_ways_ranks_first(lib: Library) -> None:
    by_meaning = lib.save("Vectors", vector=(1, 0, 0))
    both = lib.save("Agents and tools", vector=(0.9, 0.1, 0))
    by_words = lib.save("More agents", vector=(0, 1, 0))
    assert lib.find("agents", vector=(1, 0, 0)) == [both, by_meaning, by_words]


@pytest.mark.db
def test_filters_by_source_and_status(lib: Library) -> None:
    page = lib.save("Agents page")
    video = lib.save("Agents video", source=Source.YOUTUBE, status="consumed")
    assert lib.find("agents", source="youtube") == [video]
    assert lib.find("agents", status="open") == [page]
    assert lib.find("agents", status="done") == [video]
    assert set(lib.find("agents")) == {page, video}


@pytest.mark.db
def test_merged_things_are_not_found(lib: Library, session_factory) -> None:
    kept = lib.save("Agents kept")
    gone = lib.save("Agents merged away")
    with session_factory.begin() as s:
        s.execute(
            text("UPDATE entities SET merged_into_id = (SELECT entity_id FROM items WHERE id = :k) "
                 "WHERE id = (SELECT entity_id FROM items WHERE id = :g)"),
            {"k": kept, "g": gone},
        )  # fmt: skip
    assert lib.find("agents") == [kept]
