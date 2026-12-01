"""Phase 3: grouping math, stable ids, naming, incremental joins, and the CLI commands."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import numpy as np
import pytest
from pydantic import BaseModel
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from typer.testing import CliRunner

from backlog_brain import cli
from backlog_brain.capture import CaptureRequest, capture
from backlog_brain.clustering import (
    ClusterError,
    Params,
    RebuildReport,
    find_groups,
    join_new,
    list_clusters,
    match_groups,
    preview,
    rebuild,
)
from backlog_brain.config import PROJECT_ROOT, get_settings
from backlog_brain.llm import ClusterName, LLMAuthError, TemporaryLLMError
from backlog_brain.models import Embedding, Source
from backlog_brain.prompts import CLUSTER, PromptTemplates
from tests.conftest import scalar
from tests.fakes import FakeLLM

MODEL = "fake-embed"
DIM = 16
PARAMS = Params(min_size=3)
PROMPTS = PROJECT_ROOT / "prompts"


def near(axis: int, rng: np.random.Generator, spread: float = 0.15) -> list[float]:
    """A unit vector close to one axis: same axis = same topic."""
    vector = np.zeros(DIM)
    vector[axis] = 1.0
    vector += rng.normal(0, spread / np.sqrt(DIM), DIM)
    return (vector / np.linalg.norm(vector)).tolist()


# ---------------------------------------------------------------------------- pure


def test_find_groups_by_direction_largest_first_and_outliers_left_out() -> None:
    rng = np.random.default_rng(0)
    rows = [near(0, rng) for _ in range(4)] + [near(1, rng) for _ in range(7)]
    rows += [near(2, rng) for _ in range(5)] + [near(9, rng)]  # the last one is on its own
    groups, ungrouped = find_groups(np.array(rows), PARAMS)
    assert [set(g.members) for g in groups] == [
        set(range(4, 11)),
        set(range(11, 16)),
        set(range(4)),
    ]
    assert ungrouped == [16]
    for g in groups:
        assert g.similarities == sorted(g.similarities, reverse=True)  # most central first
        assert np.linalg.norm(g.centroid) == pytest.approx(1.0)
        assert g.similarities[-1] <= g.join_similarity <= g.similarities[0]


def test_length_of_a_vector_does_not_matter() -> None:
    rng = np.random.default_rng(1)
    rows = np.array([near(0, rng) for _ in range(5)] + [near(1, rng) for _ in range(5)])
    plain = find_groups(rows, PARAMS)[0]
    scaled = find_groups(rows * np.arange(1, 11)[:, None], PARAMS)[0]
    assert [sorted(g.members) for g in plain] == [sorted(g.members) for g in scaled]


@pytest.mark.parametrize("count", [0, 1, 5])
def test_too_few_rows_means_no_groups(count: int) -> None:
    rng = np.random.default_rng(2)
    rows = np.array([near(0, rng) for _ in range(count)]).reshape(count, DIM)
    assert find_groups(rows, PARAMS) == ([], list(range(count)))


def test_umap_is_repeatable_and_is_skipped_when_there_is_too_little_data() -> None:
    rng = np.random.default_rng(3)
    rows = np.array([near(axis, rng) for axis in range(3) for _ in range(12)])
    params = Params(min_size=5, selection="eom", umap_dims=5, umap_neighbors=8)
    first = find_groups(rows, params)
    assert first == find_groups(rows, params)
    assert [sorted(g.members) for g in first[0]] == [
        list(range(12)), list(range(12, 24)), list(range(24, 36)),
    ]  # fmt: skip
    few = np.array([near(axis, rng) for axis in range(2) for _ in range(5)])
    assert len(find_groups(few, Params(min_size=3, umap_dims=10))[0]) == 2


def test_describe() -> None:
    assert Params(min_size=4).describe() == "hdbscan(leaf, min_size=4, min_samples=1)"
    assert Params(4, 2, "eom", 10, 15, 7).describe() == (
        "umap(dims=10, neighbors=15, seed=7) + hdbscan(eom, min_size=4, min_samples=2)"
    )


@pytest.mark.parametrize(
    ("new", "old", "expected"),
    [
        ([{1, 2, 3}], {}, {}),  # nothing before
        ([{1, 2, 3}, {4, 5, 6}], {7: {4, 5, 6}, 9: {1, 2, 3}}, {0: 9, 1: 7}),  # order is free
        ([{1, 2, 4, 5}], {7: {1, 2, 3, 4}}, {0: 7}),  # 5 is new: 3 of 4 known stayed
        ([set(range(80))], {7: set(range(14))}, {0: 7}),  # grew a lot, nobody left
        ([set(range(12)), set(range(12, 20))], {7: set(range(20))}, {0: 7}),  # split: bigger half
        ([set(range(10)), set(range(10, 20))], {7: set(range(20))}, {0: 7}),  # even split: first
        ([set(range(20))], {7: set(range(6)), 8: set(range(6, 20))}, {0: 8}),  # merge: bigger one
        ([{1, 2, 10, 11, 12}], {7: {1, 2, 3, 4, 5}, 8: {10, 11, 13, 14}}, {}),  # a real mixture
        ([{50, 51}], {7: {1, 2}}, {}),  # entirely new topic
    ],
)
def test_match_groups(new: list, old: dict, expected: dict) -> None:
    assert match_groups(new, old) == expected


def test_cluster_prompt_files_use_every_placeholder() -> None:
    rendered = PromptTemplates.load(PROMPTS, CLUSTER).render_user(
        count="4", current_name="NOW", taken_names="TAKEN", members="MEMBERS $count"
    )
    for part in ("4", "NOW", "TAKEN", "<items>\nMEMBERS $count\n</items>"):
        assert part in rendered
    assert "$taken_names" not in rendered


# ---------------------------------------------------------------------------- database


class Library:
    """Saves fake items whose topic is a direction in space."""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        self.factory = factory
        self.rng = np.random.default_rng(42)
        self.n = 0

    def add(
        self, axis: int, count: int = 1, *, content: str | None = "text", **kw: Any
    ) -> list[int]:
        return [self._add(axis, content, **kw) for _ in range(count)]

    def _add(
        self,
        axis: int,
        content: str | None,
        title: str | None = None,
        model: str = MODEL,
        enriched: bool = True,
    ) -> int:
        self.n += 1
        with self.factory.begin() as s:
            saved = capture(
                s,
                CaptureRequest(
                    url=f"https://example.com/{self.n}",
                    source=Source.CHROME,
                    title=title or f"Topic{axis} item {self.n}",
                    raw_content=content,
                ),
                actor="test",
            )
            s.execute(
                text("UPDATE items SET summary = :s, tags = :t, "
                     "enriched_at = CASE WHEN :e THEN now() END WHERE id = :id"),
                {"s": f"Line one about {axis}.\nLine two.", "t": [f"tag{axis}"],
                 "e": enriched, "id": saved.item_id},
            )  # fmt: skip
            s.add(
                Embedding(
                    entity_id=saved.entity_id, model=model, dim=DIM, vector=near(axis, self.rng)
                )
            )
            return saved.entity_id


@pytest.fixture
def library(session_factory: sessionmaker[Session]) -> Library:
    return Library(session_factory)


def run(
    factory: sessionmaker[Session], llm: FakeLLM | None = None, params: Params = PARAMS
) -> RebuildReport:
    return rebuild(factory, llm or FakeLLM(), PROMPTS, MODEL, params, actor="test")


def members(db: Engine) -> dict[int, set[int]]:
    out: dict[int, set[int]] = {}
    with db.connect() as conn:
        for cluster_id, entity_id in conn.execute(
            text("SELECT cluster_id, entity_id FROM cluster_members")
        ):
            out.setdefault(cluster_id, set()).add(entity_id)
    return out


def labels(db: Engine) -> dict[int, str | None]:
    with db.connect() as conn:
        return dict(conn.execute(text("SELECT id, label FROM clusters")).all())


@pytest.mark.db
def test_rebuild_groups_names_and_saves(session_factory, db: Engine, library: Library) -> None:
    a = library.add(0, 5)
    b = library.add(1, 4)
    lonely = library.add(9)
    llm = FakeLLM()
    llm.cluster_names = [
        ClusterName(label="  Job\nqueues ", description="Background jobs."),
        ClusterName(label="Cooking", description="Recipes."),
    ]
    report = run(session_factory, llm)

    assert (report.kept, report.created, report.removed) == (0, 2, [])
    assert [g.label for g in report.groups] == ["Job queues", "Cooking"]
    assert members(db) == {1: set(a), 2: set(b)}
    assert [d.entity_id for d in report.ungrouped] == lonely
    with db.connect() as conn:
        row = conn.execute(text("SELECT * FROM clusters WHERE id = 1")).mappings().one()
    assert (row["label"], row["description"]) == ("Job queues", "Background jobs.")
    assert row["method"] == "hdbscan(leaf, min_size=3, min_samples=1)"
    assert row["embedding_model"] == MODEL
    assert 0 < row["join_similarity"] <= 1
    assert (report.naming_calls, report.input_tokens, report.output_tokens) == (2, 1600, 80)

    # what Haiku was shown: members as data, and the names already used
    first, second = (user for _, user in llm.calls)
    assert "Summary: Line one about 0. Line two." in first
    assert "Tags: tag0" in first
    assert "about 1" not in first
    assert "Names other groups already have: (none yet)" in first
    assert "Names other groups already have: Job queues" in second

    payload = scalar(db, "SELECT payload FROM events WHERE type = 'clusters_rebuilt'")
    assert isinstance(payload, dict)
    assert payload["clusters"] == [
        {"id": 1, "label": "Job queues", "size": 5},
        {"id": 2, "label": "Cooking", "size": 4},
    ]
    assert payload["ungrouped"] == lonely
    assert payload["naming"]["calls"] == 2


@pytest.mark.db
def test_only_items_with_real_content_take_part(session_factory, db: Engine, library) -> None:
    good = library.add(0, 4) + library.add(1, 4)
    library.add(0, 3, content=None)  # title-only card
    library.add(0, 3, content=" \n\t ")
    library.add(0, 3, enriched=False)
    library.add(0, 3, model="another-model")
    merged = library.add(0)[0]
    with db.begin() as conn:
        conn.execute(
            text("UPDATE entities SET merged_into_id = :to WHERE id = :id"),
            {"to": good[0], "id": merged},
        )
    run(session_factory)
    assert set().union(*members(db).values()) == set(good)
    with session_factory() as s:
        assert list_clusters(s, MODEL).not_ready == 12


@pytest.mark.db
def test_rebuilding_unchanged_data_changes_nothing_and_costs_nothing(
    session_factory, db: Engine, library
) -> None:
    library.add(0, 5)
    library.add(1, 4)
    run(session_factory)
    before = (members(db), labels(db))
    added = scalar(db, "SELECT min(added_at) FROM cluster_members")
    llm = FakeLLM()
    report = run(session_factory, llm)
    assert llm.calls == []
    assert (report.kept, report.created, report.removed, report.naming_calls) == (2, 0, [], 0)
    assert (members(db), labels(db)) == before
    assert scalar(db, "SELECT max(added_at) FROM cluster_members") == added


@pytest.mark.db
def test_a_growing_group_keeps_its_id_and_a_vanished_one_goes(
    session_factory, db: Engine, library
) -> None:
    a = library.add(0, 4)
    b = library.add(1, 4)
    run(session_factory)
    with db.begin() as conn:
        conn.execute(text("UPDATE clusters SET label = 'Old A' WHERE id = 1"))
        conn.execute(
            text("INSERT INTO briefs (cluster_id, model, content) VALUES (2, 'm', 'brief of B')")
        )
        conn.execute(  # group B's items lose their text
            text("UPDATE items SET raw_content = NULL WHERE entity_id = ANY(:ids)"), {"ids": b}
        )
        old_added = dict(
            conn.execute(text("SELECT entity_id, added_at FROM cluster_members")).all()
        )
    more = library.add(0, 20)
    c = library.add(2, 5)
    llm = FakeLLM()
    report = run(session_factory, llm)

    assert members(db) == {1: set(a) | set(more), 3: set(c)}
    assert (report.kept, report.created, len(report.removed)) == (1, 1, 1)
    assert "Its current name: Old A" in llm.calls[0][1]
    assert "Its current name: (none yet)" in llm.calls[1][1]
    assert scalar(db, "SELECT content FROM briefs WHERE cluster_id IS NULL") == "brief of B"
    with db.connect() as conn:
        now_added = dict(
            conn.execute(text("SELECT entity_id, added_at FROM cluster_members")).all()
        )
    assert all(now_added[e] == old_added[e] for e in a)  # old members keep their join date
    payload = scalar(db, "SELECT payload FROM events ORDER BY id DESC LIMIT 1")
    assert isinstance(payload, dict)
    assert [r["id"] for r in payload["removed"]] == [2]


@pytest.mark.db
def test_naming_problems_never_lose_the_groups(session_factory, db: Engine, library) -> None:
    library.add(0, 5)
    library.add(1, 4)
    broken = FakeLLM(error=TemporaryLLMError("overloaded"))
    report = run(session_factory, broken)
    assert report.naming_error == "overloaded"
    assert len(broken.calls) == 2  # each group was tried
    assert labels(db) == {1: None, 2: None}
    assert len(members(db)) == 2

    no_key = FakeLLM(error=LLMAuthError("no key"))
    assert run(session_factory, no_key).naming_error == "no key"
    assert len(no_key.calls) == 1  # pointless to try the rest

    report = run(session_factory)
    assert report.naming_error is None
    assert None not in labels(db).values()
    assert report.kept == 2


@pytest.mark.db
def test_naming_answers_are_cached(session_factory, db: Engine, library) -> None:
    library.add(0, 5)
    library.add(1, 4)
    run(session_factory)
    with db.begin() as conn:
        conn.execute(text("DELETE FROM clusters"))  # start over: same groups, same questions
    llm = FakeLLM()
    report = run(session_factory, llm)
    assert llm.calls == []
    assert report.naming_calls == 0
    assert None not in labels(db).values()


@pytest.mark.db
def test_no_groups_leaves_the_saved_ones_alone(session_factory, db: Engine, library) -> None:
    library.add(0, 5)
    library.add(1, 4)
    run(session_factory)
    before = members(db)
    with pytest.raises(ClusterError, match="no groups found"):
        run(session_factory, params=Params(min_size=50))
    with pytest.raises(ClusterError, match="no groups found"):
        rebuild(session_factory, FakeLLM(), PROMPTS, "a-new-model", PARAMS)
    assert members(db) == before


@pytest.mark.db
def test_a_change_during_the_run_is_not_overwritten(session_factory, db: Engine, library) -> None:
    library.add(0, 5)
    library.add(1, 4)

    class Meddling(FakeLLM):
        def complete(self, system: str, user: str, schema: type[BaseModel]) -> Any:
            with db.begin() as conn:
                conn.execute(text("INSERT INTO clusters (label) VALUES ('someone else')"))
            return super().complete(system, user, schema)

    with pytest.raises(ClusterError, match="run it again"):
        run(session_factory, Meddling())
    assert set(labels(db).values()) == {"someone else"}
    assert members(db) == {}


@pytest.mark.db
def test_preview_saves_nothing(session_factory, db: Engine, library) -> None:
    library.add(0, 5)
    library.add(1, 4)
    report = preview(session_factory, MODEL, PARAMS)
    assert [len(g.docs) for g in report.groups] == [5, 4]
    assert scalar(db, "SELECT count(*) FROM clusters") == 0
    assert scalar(db, "SELECT count(*) FROM events WHERE type = 'clusters_rebuilt'") == 0


@pytest.mark.db
def test_an_entity_is_in_one_cluster_at_most(session_factory, db: Engine, library) -> None:
    library.add(0, 5)
    library.add(1, 4)
    run(session_factory)
    with pytest.raises(IntegrityError), db.begin() as conn:
        conn.execute(text("INSERT INTO cluster_members (cluster_id, entity_id) VALUES (2, 1)"))


# ---------------------------------------------------------------------------- incremental


@pytest.mark.db
def test_new_items_join_the_nearest_group_or_wait(session_factory, db: Engine, library) -> None:
    a = library.add(0, 12)
    library.add(1, 12)
    left_out = library.add(9)[0]
    run(session_factory)

    with db.connect() as conn:
        centroid = conn.execute(text("SELECT centroid::text FROM clusters WHERE id = 1")).scalar()
    twin = library.add(0)[0]  # exactly at the centre, so certainly near enough
    far = library.add(5)[0]
    with db.begin() as conn:
        conn.execute(
            text("UPDATE embeddings SET vector = CAST(:v AS vector) WHERE entity_id = :e"),
            {"v": centroid, "e": twin},
        )
        # even if the one that was left out would now fit, it waits for the next rebuild
        conn.execute(
            text("UPDATE embeddings SET vector = CAST(:v AS vector) WHERE entity_id = :e"),
            {"v": centroid, "e": left_out},
        )

    report = join_new(session_factory, MODEL, actor="test")
    assert [(j.doc.entity_id, j.cluster_id) for j in report.joined] == [(twin, 1)]
    assert report.joined[0].similarity == pytest.approx(1.0, abs=1e-5)
    assert [d.entity_id for d in report.waiting] == [far]
    assert members(db)[1] == {*a, twin}
    payload = scalar(db, "SELECT payload FROM events WHERE type = 'cluster_joined'")
    assert isinstance(payload, dict)
    assert payload["cluster_id"] == 1
    assert payload["similarity"] >= payload["needed"]

    again = join_new(session_factory, MODEL)
    assert again.joined == []  # already in
    assert [d.entity_id for d in again.waiting] == [far]

    # the next full rebuild looks at everything again
    report = run(session_factory)
    assert {*a, twin, left_out} == members(db)[1]


@pytest.mark.db
def test_join_needs_groups_made_with_the_same_embedding_model(session_factory, library) -> None:
    assert not join_new(session_factory, MODEL).has_clusters
    library.add(0, 5)
    library.add(1, 4)
    run(session_factory)
    assert join_new(session_factory, MODEL).has_clusters
    assert not join_new(session_factory, "another-model").has_clusters


# ---------------------------------------------------------------------------- CLI


@pytest.fixture
def runner(db: Engine, db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[CliRunner]:
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("EMBEDDING_MODEL", MODEL)
    for name, value in {
        "MIN_SIZE": "3", "MIN_SAMPLES": "1", "SELECTION": "leaf", "UMAP_DIMS": "0",
    }.items():  # fmt: skip
        monkeypatch.setenv(f"CLUSTER_{name}", value)
    get_settings.cache_clear()
    yield CliRunner()
    get_settings.cache_clear()


def flat(output: str) -> str:
    return " ".join(output.split())


@pytest.mark.db
def test_cli_cluster_and_clusters(runner, db: Engine, library, monkeypatch) -> None:
    llm = FakeLLM()
    monkeypatch.setattr(cli, "build_llm", lambda settings: llm)
    out = runner.invoke(cli.app, ["clusters"]).output
    assert "no groups yet" in out
    library.add(1, 4)
    library.add(0, 6, title="Queues [red]in Postgres")
    library.add(9, title="Lonely page")

    result = runner.invoke(cli.app, ["cluster", "--dry-run"])
    assert result.exit_code == 0, result.output
    out = flat(result.output)
    assert "Group 1 (6 items)" in out
    assert "Queues [red]in Postgres" in out  # printed as it is, not as a colour
    assert "2 groups (0 kept, 2 new), 1 ungrouped preview only, nothing saved" in out
    assert llm.calls == []
    assert scalar(db, "SELECT count(*) FROM clusters") == 0

    llm.cluster_names = [
        ClusterName(label="Job queues", description="Queues in Postgres."),
        ClusterName(label="Cooking", description="Recipes."),
    ]
    result = runner.invoke(cli.app, ["cluster"])
    assert result.exit_code == 0, result.output
    out = flat(result.output)
    assert "#1 Job queues (6 items) Queues in Postgres." in out
    assert "2 groups (0 kept, 2 new), 1 ungrouped" in out
    assert "naming: 2 paid call(s), 1600+80 tokens" in out

    out = flat(runner.invoke(cli.app, ["clusters"]).output)
    assert out.index("Job queues") < out.index("Cooking")  # largest first
    assert "ungrouped: 1" in out
    assert "Lonely page" not in out
    out = flat(runner.invoke(cli.app, ["clusters", "--items"]).output)
    assert "#1 Job queues (6 items)" in out
    assert "Lonely page" in out

    out = flat(runner.invoke(cli.app, ["cluster", "--incremental"]).output)
    assert "0 joined, 0 not close enough" in out


@pytest.mark.db
def test_cli_options_and_errors(runner, db: Engine, library, monkeypatch) -> None:
    monkeypatch.setattr(cli, "build_llm", lambda settings: FakeLLM(error=LLMAuthError("no key")))
    assert runner.invoke(cli.app, ["cluster", "--incremental", "--dry-run"]).exit_code == 2
    assert "no groups yet" in runner.invoke(cli.app, ["cluster", "--incremental"]).output

    result = runner.invoke(cli.app, ["cluster"])
    assert result.exit_code == 1
    assert "Nothing was saved" in result.output

    library.add(0, 5)
    library.add(1, 4)
    out = flat(runner.invoke(cli.app, ["cluster", "--dry-run", "--min-size", "5"]).output)
    assert "min_size=5" in out
    assert "No groups found" in out
    out = flat(runner.invoke(cli.app, ["cluster", "--dry-run", "--selection", "eom"]).output)
    assert "hdbscan(eom" in out

    result = runner.invoke(cli.app, ["cluster"])
    assert result.exit_code == 0, result.output
    assert "Some groups could not be named: no key" in flat(result.output)
    assert scalar(db, "SELECT count(*) FROM clusters") == 2
