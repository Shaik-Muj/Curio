"""The local web page and the API behind it (docs/SPEC.md §12, D39)."""

from __future__ import annotations

from collections.abc import Iterator, Sequence

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from backlog_brain import jobs, library
from backlog_brain.api import create_app
from backlog_brain.briefs import write_briefs
from backlog_brain.capture import CaptureRequest, capture
from backlog_brain.config import PROJECT_ROOT, Settings
from backlog_brain.models import Embedding, Source
from tests.conftest import LOCAL, scalar
from tests.fakes import FakeLLM

MODEL = "fake-embed"


def test_search_words_are_capped() -> None:
    assert library._words(None) == []
    assert library._words("  local   llm ") == ["local", "llm"]
    assert len(library._words("w " * 20)) == library.MAX_WORDS
    assert library._words("x" * 100) == ["x" * library.MAX_WORD_LENGTH]


def test_site_drops_www() -> None:
    assert library._site("https://www.example.com/a?b=1") == "example.com"
    assert library._site("https://claude.ai/chat/1") == "claude.ai"


# ---------------------------------------------------------------------------- DB tests


@pytest.fixture
def web(db: Engine, db_url: str) -> Iterator[TestClient]:
    app = create_app(Settings(database_url=db_url, embedding_model=MODEL))
    with TestClient(app, base_url=LOCAL) as c:
        yield c


class Shelf:
    """Saves fake items in each state the page tells apart."""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        self.factory = factory
        self.n = 0

    def add(
        self,
        *,
        source: Source = Source.CHROME,
        title: str | None = None,
        content: str | None = "body text",
        enriched: bool = True,
        embedded: bool = True,
        queued: bool = False,
        summary: str = "A summary.",
        tags: Sequence[str] = ("tag",),
        minutes: int | None = 5,
        note: str | None = None,
        url: str | None = None,  # the same link twice is one thing saved twice
    ) -> tuple[int, int]:
        self.n += 1
        with self.factory.begin() as s:
            saved = capture(
                s,
                CaptureRequest(
                    url=url or f"https://www.example.com/{self.n}",
                    source=source,
                    title=title or f"Item {self.n}",
                    raw_content=content,
                    note=note,
                ),
                actor="test",
            )
            if enriched:
                s.execute(
                    text("UPDATE items SET summary = :s, tags = :t, est_minutes = :m, "
                         "enriched_at = now() WHERE id = :id"),
                    {"s": summary, "t": list(tags), "m": minutes, "id": saved.item_id},
                )  # fmt: skip
            has_vector = s.scalar(
                text("SELECT 1 FROM embeddings WHERE entity_id = :e"), {"e": saved.entity_id}
            )
            if embedded and not has_vector:
                s.add(Embedding(entity_id=saved.entity_id, model=MODEL, dim=3, vector=[1, 0, 0]))
            if not queued:
                s.execute(
                    text("UPDATE jobs SET status = 'done' WHERE dedupe_key = :k"),
                    {"k": f"{jobs.ENRICH}:item:{saved.item_id}"},
                )
        return saved.item_id, saved.entity_id

    def topic(self, label: str, entities: Sequence[int], description: str | None = None) -> int:
        with self.factory.begin() as s:
            cluster_id = s.execute(
                text("INSERT INTO clusters (label, description) VALUES (:l, :d) RETURNING id"),
                {"l": label, "d": description},
            ).scalar_one()
            for rank, entity_id in enumerate(entities):
                s.execute(
                    text("INSERT INTO cluster_members (cluster_id, entity_id, score) "
                         "VALUES (:c, :e, :s)"),
                    {"c": cluster_id, "e": entity_id, "s": 1.0 - rank / 10},
                )  # fmt: skip
        return cluster_id


@pytest.fixture
def shelf(session_factory: sessionmaker[Session]) -> Shelf:
    return Shelf(session_factory)


@pytest.fixture
def stocked(shelf: Shelf) -> dict[str, int]:
    """Three items in one topic, one loose, and three waiting for different reasons."""
    a1, a1e = shelf.add(title="Agents one", minutes=10)
    a2, a2e = shelf.add(title="Agents two", minutes=20, tags=("mcp", "agents"))
    v1, v1e = shelf.add(source=Source.YOUTUBE, title="Agents video", minutes=30)
    loose, _ = shelf.add(title="Loose one", note="for the blog post")
    queued, _ = shelf.add(title="Queued one", enriched=False, embedded=False, queued=True)
    title_only, _ = shelf.add(title="Title only", content=None)
    stuck, _ = shelf.add(title="Stuck one", enriched=False, embedded=False)
    topic = shelf.topic("Agents", [a2e, a1e, v1e], "About agents.")
    return {
        "topic": topic, "a1": a1, "a2": a2, "v1": v1, "loose": loose,
        "queued": queued, "title_only": title_only, "stuck": stuck,
    }  # fmt: skip


def ids_of(page: dict) -> list[int]:
    return [card["id"] for card in page["items"]]


@pytest.mark.db
def test_page_and_its_files_are_served(web: TestClient) -> None:
    page = web.get("/")
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert "default-src 'self'" in page.headers["content-security-policy"]
    assert "/static/app.js" in page.text
    files = [
        ("app.js", "javascript"),
        ("app.css", "text/css"),
        ("favicon.svg", "svg"),
        ("fonts/bricolage-grotesque-latin.woff2", "font/woff2"),
        ("fonts/jetbrains-mono-latin.woff2", "font/woff2"),
    ]
    for name, kind in files:
        response = web.get(f"/static/{name}")
        assert response.status_code == 200
        assert kind in response.headers["content-type"]
        assert response.headers["cache-control"] == "no-cache"


@pytest.mark.db
def test_other_host_names_are_refused(web: TestClient) -> None:
    assert web.get("/api/overview", headers={"host": "rebound.example"}).status_code == 400
    assert web.get("/api/overview", headers={"host": "localhost:8000"}).status_code == 200


@pytest.mark.db
def test_writes_from_other_websites_are_refused(web: TestClient, db: Engine) -> None:
    body = {"url": "https://example.com/a", "source": "manual"}
    for origin in ("https://evil.example", "null", "http://127.0.0.1:9999"):
        response = web.post("/capture", json=body, headers={"origin": origin})
        assert response.status_code == 403
    assert scalar(db, "SELECT count(*) FROM items") == 0
    # The page itself (same origin) and scripts (no Origin at all) may write
    assert web.post("/capture", json=body, headers={"origin": LOCAL}).status_code == 201
    assert web.post("/capture", json=body).status_code == 200


@pytest.mark.db
def test_overview_puts_every_item_in_one_place(web: TestClient, stocked: dict[str, int]) -> None:
    web.post(f"/api/items/{stocked['a1']}/status", json={"status": "consumed"})
    o = web.get("/api/overview").json()
    assert (o["total"], o["ready"], o["done"]) == (7, 4, 1)
    assert o["sources"] == {"chrome": 6, "youtube": 1}
    assert o["topics"] == [
        {
            "id": stocked["topic"], "number": 1, "label": "Agents", "description": "About agents.",
            "count": 3, "done": 1, "minutes_left": 50, "sources": {"chrome": 2, "youtube": 1},
            "parts": [  # by source and status, so the page can filter its topic tiles
                {"source": "chrome", "status": "consumed", "count": 1, "minutes": 10},
                {"source": "chrome", "status": "saved", "count": 1, "minutes": 20},
                {"source": "youtube", "status": "saved", "count": 1, "minutes": 30},
            ],
        }
    ]  # fmt: skip
    assert o["loose"]["count"] == 1
    assert [c["title"] for c in o["loose"]["preview"]] == ["Loose one"]
    assert o["waiting"] == {
        "count": 3, "queued": 1, "title_only": 1, "not_read": 1, "sources": {"chrome": 3},
    }  # fmt: skip


@pytest.mark.db
def test_topic_list(web: TestClient, stocked: dict[str, int]) -> None:
    page = web.get("/api/items", params={"topic": stocked["topic"]}).json()
    assert [c["id"] for c in page["items"]] == [stocked["a2"], stocked["a1"], stocked["v1"]]
    assert page["topic"]["label"] == "Agents"
    assert page["total"] == 3
    assert page["statuses"] == {"open": 3, "done": 0, "all": 3}
    assert page["minutes_left"] == 60
    first = page["items"][0]
    assert first["site"] == "example.com"
    assert first["topic_label"] == "Agents"
    assert first["tags"] == ["mcp", "agents"]
    assert first["reading"] == "ready"

    videos = web.get("/api/items", params={"topic": stocked["topic"], "source": "youtube"}).json()
    assert ids_of(videos) == [stocked["v1"]]
    assert videos["sources"] == {"chrome": 2, "youtube": 1}  # the pills still show the rest
    assert videos["statuses"] == {"open": 1, "done": 0, "all": 1}  # the tabs follow the pill
    assert videos["minutes_left"] == 30

    assert web.get("/api/items", params={"topic": 999}).status_code == 404


@pytest.mark.db
def test_loose_and_waiting_lists(web: TestClient, stocked: dict[str, int]) -> None:
    loose = web.get("/api/items", params={"place": "loose"}).json()
    assert ids_of(loose) == [stocked["loose"]]
    assert loose["items"][0]["notes"] == ["for the blog post"]
    waiting = web.get("/api/items", params={"place": "waiting"}).json()
    assert {c["id"]: c["reading"] for c in waiting["items"]} == {
        stocked["queued"]: "queued",
        stocked["title_only"]: "title_only",
        stocked["stuck"]: "not_read",
    }
    assert web.get("/api/items", params={"place": "nowhere"}).status_code == 422


@pytest.mark.db
def test_status_filter(web: TestClient, stocked: dict[str, int]) -> None:
    web.post(f"/api/items/{stocked['a1']}/status", json={"status": "consumed"})
    web.post(f"/api/items/{stocked['a2']}/status", json={"status": "archived"})
    params = {"topic": stocked["topic"]}
    assert ids_of(web.get("/api/items", params=params).json()) == [stocked["v1"]]
    done = web.get("/api/items", params={**params, "status": "done"}).json()
    assert ids_of(done) == [stocked["a1"]]
    everything = web.get("/api/items", params={**params, "status": "all"}).json()
    assert everything["total"] == 3
    # Archived counts under "all" only; minutes left are for what is not done yet
    assert everything["statuses"] == done["statuses"] == {"open": 1, "done": 1, "all": 3}
    assert everything["minutes_left"] == 30


@pytest.mark.db
def test_search_matches_every_word_anywhere(web: TestClient, shelf: Shelf) -> None:
    hit, _ = shelf.add(title="Running models", summary="On a laptop.", tags=("local-llm",))
    note, _ = shelf.add(title="Other", note="laptop shopping")
    shelf.add(title="Save 100% of it")
    shelf.add(title="Unrelated", summary="Nothing to see.")

    def search(q: str) -> list[int]:
        return ids_of(web.get("/api/items", params={"q": q, "status": "all"}).json())

    assert search("laptop") == [note, hit]  # newest first
    assert search("LAPTOP local-llm") == [hit]
    assert search("laptop missing") == []
    assert len(search("%")) == 1  # % and _ are plain characters, not wildcards
    assert search("_") == []
    assert search("www.example.com/1") == [hit]


@pytest.mark.db
def test_marking_done_is_logged_and_can_be_undone(
    web: TestClient, db: Engine, stocked: dict[str, int]
) -> None:
    item = stocked["loose"]
    url = f"/api/items/{item}/status"
    card = web.post(url, json={"status": "consumed"}).json()
    assert card["status"] == "consumed"
    assert card["id"] == item
    assert web.post(url, json={"status": "consumed"}).status_code == 200  # no change, no event
    assert web.post(url, json={"status": "saved"}).json()["status"] == "saved"

    with db.connect() as conn:
        rows = conn.execute(
            text("SELECT actor, item_id, payload FROM events WHERE type = 'status_changed' "
                 "ORDER BY id")
        ).all()  # fmt: skip
    assert rows == [
        ("ui", item, {"from": "saved", "to": "consumed"}),
        ("ui", item, {"from": "consumed", "to": "saved"}),
    ]


@pytest.mark.db
def test_status_change_rejects_bad_requests(web: TestClient, stocked: dict[str, int]) -> None:
    url = f"/api/items/{stocked['loose']}/status"
    assert web.post("/api/items/999/status", json={"status": "consumed"}).status_code == 404
    assert web.post(url, json={"status": "finished"}).status_code == 422
    assert web.post(url, json={"status": "consumed", "extra": 1}).status_code == 422
    # A plain-text body (what another website can send without asking) is not read as JSON
    plain = web.post(url, content='{"status": "consumed"}', headers={"content-type": "text/plain"})
    assert plain.status_code == 422


@pytest.mark.db
def test_topic_cards_keep_their_number_in_every_tab(
    web: TestClient, stocked: dict[str, int]
) -> None:
    topic = stocked["topic"]
    page = web.get("/api/items", params={"topic": topic, "status": "all"}).json()
    assert [c["rank"] for c in page["items"]] == [1, 2, 3]  # most typical first
    web.post(f"/api/items/{stocked['a2']}/status", json={"status": "consumed"})
    open_ = web.get("/api/items", params={"topic": topic, "status": "open"}).json()
    assert [(c["id"], c["rank"]) for c in open_["items"]] == [
        (stocked["a1"], 2),
        (stocked["v1"], 3),
    ]
    loose = web.get("/api/items", params={"place": "loose"}).json()
    assert [c["rank"] for c in loose["items"]] == [None]  # only topic items have a number


@pytest.mark.db
def test_topic_page_shows_its_latest_brief(
    web: TestClient, stocked: dict[str, int], shelf: Shelf, session_factory
) -> None:
    topic = stocked["topic"]
    assert web.get("/api/items", params={"topic": topic}).json()["brief"] is None
    write_briefs(session_factory, FakeLLM(), PROJECT_ROOT / "prompts", max_items=25, min_new=3)

    brief = web.get("/api/items", params={"topic": topic}).json()["brief"]
    assert brief["version"] == 1
    assert brief["model"] == "fake-haiku"
    assert (brief["count"], brief["new_since"]) == (3, 0)
    assert brief["overview"] == "These items explain how to run background jobs on Postgres."
    # [1] and [2] in the prompt are the topic's two most typical items: a2, then a1
    assert brief["key_ideas"][0]["items"] == [stocked["a2"], stocked["a1"]]
    assert brief["read_in_full"] == [
        {"item": stocked["a2"], "reason": "It has the full worked example."}
    ]
    assert [(r["item_id"], r["rank"], r["title"]) for r in brief["refs"]] == [
        (stocked["a2"], 1, "Agents two"),
        (stocked["a1"], 2, "Agents one"),
    ]
    assert web.get("/api/items", params={"place": "loose"}).json()["brief"] is None

    _, newcomer = shelf.add(title="Agents three")
    with shelf.factory.begin() as s:
        s.execute(
            text("INSERT INTO cluster_members (cluster_id, entity_id, score) VALUES (:c, :e, 0.1)"),
            {"c": topic, "e": newcomer},
        )
    later = web.get("/api/items", params={"topic": topic}).json()["brief"]
    assert later["new_since"] == 1
