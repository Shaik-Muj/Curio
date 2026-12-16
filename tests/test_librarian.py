"""Phase 6, the librarian: saves that lead to the same page are one thing (SPEC D46, D48, D49, D52).

Pure tests of which page a save stands for, then DB tests of merging, of the worker merging as it
reads, of one card per thing on the page and in Claude's tools, and of `kipple merge`.
"""

from __future__ import annotations

from collections.abc import Iterator

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker
from typer.testing import CliRunner

from backlog_brain import cli, librarian
from backlog_brain.capture import CaptureRequest, capture
from backlog_brain.config import Settings, get_settings
from backlog_brain.enrich import enrich_item
from backlog_brain.librarian import is_dead_end, landing_page
from backlog_brain.mcp_server import build_server
from backlog_brain.models import Source
from tests.conftest import scalar
from tests.fakes import ARTICLE_HTML, FakeWeb, html, make_services
from tests.test_mcp import KeyedEmbedder, call, data
from tests.test_web import MODEL, Shelf, ids_of

PAGE = "https://blog.example.org/posts/queues"


# ---------------------------------------------------------------------------- pure


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/",
        "https://example.com/en",
        "https://example.com/en-us/",
        "https://example.com/home",
        "https://example.com/index.html",
        "https://example.com/?p=12",  # a front page with a query is still the front page
        "https://linkedin.com/authwall",
        "https://example.com/login",
        "https://medium.com/m/signin.html",
        "https://example.com/account/subscribe",
        "https://accounts.google.com/ServiceLogin",
        "https://consent.youtube.com/m",
    ],
)
def test_dead_ends(url: str) -> None:
    assert is_dead_end(url)


@pytest.mark.parametrize(
    "url",
    [
        PAGE,
        "https://example.com/blog/cookie-consent-explained",
        "https://example.com/posts/login-flows",
        "https://youtube.com/watch?v=abc",
        "https://example.com/a",
    ],
)
def test_real_pages(url: str) -> None:
    assert not is_dead_end(url)


@pytest.mark.parametrize(
    ("canonical", "meta", "page"),
    [
        ("https://bit.ly/x", {}, "https://bit.ly/x"),  # not read yet: its own link
        ("https://bit.ly/x", {"final_url": f"{PAGE}?utm_source=t"}, PAGE),  # cleaned like a save
        ("https://bit.ly/x", {"final_url": PAGE, "error": "HTTP 404"}, "https://bit.ly/x"),
        ("https://bit.ly/x", {"final_url": PAGE, "error": "no readable text on the page"}, PAGE),
        ("https://bit.ly/x", {"final_url": "https://blog.example.org/"}, "https://bit.ly/x"),
        ("https://bit.ly/x", {"final_url": "https://x.com/login"}, "https://bit.ly/x"),
        ("https://bit.ly/x", {"final_url": "mailto:someone"}, "https://bit.ly/x"),
        # a front page saved as such may follow its own redirect
        ("https://example.com/", {"final_url": "https://example.com/en"}, "https://example.com/en"),
    ],
)
def test_landing_page(canonical: str, meta: dict, page: str) -> None:
    assert landing_page(canonical, meta) == page


# ---------------------------------------------------------------------------- DB


def save(
    factory: sessionmaker[Session],
    url: str,
    source: Source = Source.CHROME,
    *,
    final_url: str | None = None,
    **kw,
) -> tuple[int, int]:
    with factory.begin() as s:
        saved = capture(s, CaptureRequest(url=url, source=source, **kw), actor="test")
        if final_url:
            s.execute(
                text("UPDATE items SET content_meta = "
                     "jsonb_build_object('final_url', CAST(:f AS text)) WHERE id = :id"),
                {"f": final_url, "id": saved.item_id},
            )  # fmt: skip
        return saved.item_id, saved.entity_id


def entity_of(db: Engine, item_id: int) -> int:
    return int(scalar(db, "SELECT entity_id FROM items WHERE id = :i", i=item_id))  # type: ignore[arg-type]


@pytest.mark.db
def test_merge_moves_the_saves_and_leaves_a_tombstone(session_factory, db: Engine) -> None:
    keep, keep_e = save(session_factory, PAGE, title="Queues")
    short, short_e = save(session_factory, "https://bit.ly/q", Source.X)
    old, old_e = save(session_factory, "https://t.co/q", Source.MANUAL)
    with session_factory.begin() as s:  # an older merge into the short link's entity
        s.execute(text("UPDATE items SET entity_id = :s WHERE id = :o"), {"s": short_e, "o": old})
        s.execute(
            text("UPDATE entities SET merged_into_id = :s WHERE id = :o"),
            {"s": short_e, "o": old_e},
        )
        s.execute(
            text("INSERT INTO embeddings (entity_id, model, dim, vector) "
                 "VALUES (:e, 'm', 3, '[1,0,0]')"),
            {"e": short_e},
        )  # fmt: skip
        s.execute(text("INSERT INTO clusters (label) VALUES ('Queues')"))
        s.execute(
            text("INSERT INTO cluster_members (cluster_id, entity_id, score) VALUES (1, :e, 0.9)"),
            {"e": short_e},
        )

    with session_factory.begin() as s:
        merged = librarian.merge(s, keep_e, short_e, page=PAGE, actor="test", item_id=short)
    assert merged == librarian.Merge(keep_e, short_e, PAGE, (short, old))
    assert {entity_of(db, i) for i in (keep, short, old)} == {keep_e}
    assert scalar(db, "SELECT merged_into_id FROM entities WHERE id = :e", e=short_e) == keep_e
    assert scalar(db, "SELECT merged_into_id FROM entities WHERE id = :e", e=old_e) == keep_e
    # the survivor had no embedding or topic: it takes the merged one's
    assert scalar(db, "SELECT entity_id FROM embeddings") == keep_e
    assert scalar(db, "SELECT entity_id FROM cluster_members") == keep_e
    payload = scalar(db, "SELECT payload FROM events WHERE type = 'entity_merged'")
    assert payload == {"merged": short_e, "into": keep_e, "page": PAGE, "items": [short, old]}

    # saving the short link again, from somewhere new, lands on the survivor
    _, again_e = save(session_factory, "https://bit.ly/q", Source.YOUTUBE)
    assert again_e == keep_e

    with session_factory.begin() as s, pytest.raises(ValueError, match="must both exist"):
        librarian.merge(s, keep_e, short_e, page=PAGE, actor="test")
    with session_factory.begin() as s, pytest.raises(ValueError, match="itself"):
        librarian.merge(s, keep_e, keep_e, page=PAGE, actor="test")


@pytest.mark.db
def test_merge_keeps_the_survivors_own_embedding_and_topic(session_factory, db: Engine) -> None:
    _, keep_e = save(session_factory, PAGE)
    _, short_e = save(session_factory, "https://bit.ly/q")
    with session_factory.begin() as s:
        for entity_id, vector in ((keep_e, "[1,0,0]"), (short_e, "[0,1,0]")):
            s.execute(
                text("INSERT INTO embeddings (entity_id, model, dim, vector) "
                     "VALUES (:e, 'm', 3, :v)"),
                {"e": entity_id, "v": vector},
            )  # fmt: skip
        s.execute(text("INSERT INTO clusters (label) VALUES ('A'), ('B')"))
        s.execute(
            text("INSERT INTO cluster_members (cluster_id, entity_id) VALUES (1, :k), (2, :s)"),
            {"k": keep_e, "s": short_e},
        )
    with session_factory.begin() as s:
        librarian.merge(s, keep_e, short_e, page=PAGE, actor="test")
    assert scalar(db, "SELECT count(*) FROM embeddings") == 1
    assert scalar(db, "SELECT vector::text FROM embeddings WHERE entity_id = :e", e=keep_e) == (
        "[1,0,0]"
    )
    assert scalar(db, "SELECT cluster_id FROM cluster_members WHERE entity_id = :e", e=keep_e) == 1
    assert scalar(db, "SELECT count(*) FROM cluster_members") == 1


@pytest.mark.db
def test_find_merges_groups_saves_that_reach_the_same_page(session_factory, db: Engine) -> None:
    _, page_e = save(session_factory, PAGE)
    _, short_e = save(session_factory, "https://bit.ly/q", final_url=PAGE)
    _, tco_e = save(session_factory, "https://t.co/q", Source.X, final_url=f"{PAGE}?utm_source=x")
    # two short links to a page that was never saved itself: the older one is kept
    _, a_e = save(session_factory, "https://bit.ly/a", final_url="https://news.example/story")
    _, b_e = save(session_factory, "https://bit.ly/b", final_url="https://news.example/story")
    # dead links that both end on the same front page, or a sign-in page, stay apart
    save(session_factory, "https://site.example/gone-1", final_url="https://site.example/")
    save(session_factory, "https://site.example/gone-2", final_url="https://site.example/")
    save(session_factory, "https://lnkd.in/p1", final_url="https://linkedin.com/authwall?x=1")
    save(session_factory, "https://lnkd.in/p2", final_url="https://linkedin.com/authwall?x=2")
    # an error page is not the page
    save(session_factory, "https://bit.ly/dead", final_url=PAGE)
    with session_factory.begin() as s:
        s.execute(
            text("UPDATE items SET content_meta = content_meta || '{\"error\": \"HTTP 404\"}' "
                 "WHERE url = 'https://bit.ly/dead'")
        )  # fmt: skip

    with session_factory() as s:
        planned = librarian.find_merges(s)
    assert planned == [
        librarian.Planned(page_e, (short_e, tco_e), PAGE),
        librarian.Planned(a_e, (b_e,), "https://news.example/story"),
    ]

    with session_factory.begin() as s:
        merges = librarian.apply(s, planned)
    assert [(m.survivor, m.merged) for m in merges] == [
        (page_e, short_e),
        (page_e, tco_e),
        (a_e, b_e),
    ]
    assert scalar(db, "SELECT count(*) FROM items WHERE entity_id = :e", e=page_e) == 3
    with session_factory() as s:
        assert librarian.find_merges(s) == []  # nothing left to do
        assert librarian.counts(s) == (2, 3)


# ---------------------------------------------------------------------------- the worker


def redirect(to: str) -> httpx2.Response:
    return httpx2.Response(301, headers={"location": to})


@pytest.mark.db
def test_the_worker_merges_a_short_link_into_the_saved_page(
    session_factory, db_url: str, db: Engine
) -> None:
    web = FakeWeb(
        {
            "blog.example.org/posts/queues": html(ARTICLE_HTML),
            "bit.ly/q": redirect(f"{PAGE}?utm_source=bitly"),
        }
    )
    services = make_services(db_url, web=web)
    page, page_e = save(session_factory, PAGE, Source.CHROME, note="for the queue post")
    enrich_item(session_factory, services, page)
    short, short_e = save(session_factory, "https://bit.ly/q", Source.X, note="from a thread")
    assert short_e != page_e

    outcome = enrich_item(session_factory, services, short)

    assert outcome.fetch == "fetched"
    assert entity_of(db, short) == page_e
    assert scalar(db, "SELECT merged_into_id FROM entities WHERE id = :e", e=short_e) == page_e
    assert scalar(db, "SELECT count(*) FROM embeddings") == 1  # the survivor's, refreshed
    assert scalar(db, "SELECT actor FROM events WHERE type = 'entity_merged'") == "worker"


@pytest.mark.db
def test_the_worker_merges_when_the_page_is_saved_after_the_short_link(
    session_factory, db_url: str, db: Engine
) -> None:
    web = FakeWeb({"blog.example.org/posts/queues": html(ARTICLE_HTML), "bit.ly/q": redirect(PAGE)})
    services = make_services(db_url, web=web)
    short, _ = save(session_factory, "https://bit.ly/q", Source.X)
    enrich_item(session_factory, services, short)
    page, page_e = save(session_factory, PAGE)

    enrich_item(session_factory, services, page)

    assert entity_of(db, short) == entity_of(db, page) == page_e  # the page's own entity stays


@pytest.mark.db
def test_the_worker_leaves_dead_links_apart(session_factory, db_url: str, db: Engine) -> None:
    front = html(ARTICLE_HTML)
    web = FakeWeb(
        {
            "site.example/": front,
            "site.example/gone-1": redirect("https://site.example/"),
            "site.example/gone-2": redirect("https://site.example/"),
        }
    )
    services = make_services(db_url, web=web)
    one, _ = save(session_factory, "https://site.example/gone-1")
    two, _ = save(session_factory, "https://site.example/gone-2")
    enrich_item(session_factory, services, one)
    enrich_item(session_factory, services, two)
    assert entity_of(db, one) != entity_of(db, two)
    assert scalar(db, "SELECT count(*) FROM events WHERE type = 'entity_merged'") == 0


# ---------------------------------------------------------------------------- one card per thing


@pytest.fixture
def web(db: Engine, db_url: str) -> Iterator[TestClient]:
    from backlog_brain.api import create_app
    from tests.conftest import LOCAL

    app = create_app(Settings(database_url=db_url, embedding_model=MODEL))
    with TestClient(app, base_url=LOCAL) as c:
        yield c


@pytest.fixture
def shelf(session_factory: sessionmaker[Session]) -> Shelf:
    return Shelf(session_factory)


@pytest.mark.db
def test_one_card_per_thing_on_the_page(web: TestClient, shelf: Shelf, db: Engine) -> None:
    link = "https://www.example.com/talk"
    first, entity = shelf.add(title="The talk", url=link, note="for the team", minutes=40)
    second, same = shelf.add(
        source=Source.YOUTUBE, title="The talk (video)", url=link, note="watch on Sunday"
    )
    shelf.add(title="Something else")
    assert same == entity

    page = web.get("/api/items", params={"status": "all"}).json()
    assert page["total"] == 2
    talk = next(c for c in page["items"] if c["id"] == first)
    assert talk["sources"] == ["chrome", "youtube"]
    assert talk["notes"] == ["for the team", "watch on Sunday"]
    assert talk["item_ids"] == [first, second]
    assert (talk["title"], talk["minutes"]) == ("The talk", 40)  # from its main (first) save

    overview = web.get("/api/overview").json()
    assert (overview["total"], overview["sources"]) == (2, {"chrome": 2})
    # a word from any save's note finds the card
    assert ids_of(web.get("/api/items", params={"q": "sunday"}).json()) == [first]

    # one save done, one not: the card is still to do
    with db.begin() as conn:
        conn.execute(text("UPDATE items SET status = 'consumed' WHERE id = :i"), {"i": second})
    assert first in ids_of(web.get("/api/items").json())
    assert ids_of(web.get("/api/items", params={"status": "done"}).json()) == []

    # marking it done marks every save; a save that already was is left alone
    card = web.post(f"/api/items/{first}/status", json={"status": "consumed"}).json()
    assert (card["id"], card["status"]) == (first, "consumed")
    assert ids_of(web.get("/api/items", params={"status": "done"}).json()) == [first]
    assert scalar(db, "SELECT count(*) FROM events WHERE type = 'status_changed'") == 1
    # and to do again, from either save: the card is the same
    card = web.post(f"/api/items/{second}/status", json={"status": "saved"}).json()
    assert (card["id"], card["status"]) == (first, "saved")
    statuses = scalar(db, "SELECT array_agg(status ORDER BY id) FROM items WHERE entity_id = :e",
                      e=entity)  # fmt: skip
    assert statuses == ["saved", "saved"]
    assert scalar(db, "SELECT count(*) FROM events WHERE type = 'status_changed'") == 3


@pytest.mark.db
def test_a_topic_counts_a_thing_once(web: TestClient, shelf: Shelf) -> None:
    link = "https://www.example.com/talk"
    first, entity = shelf.add(title="The talk", url=link, minutes=40)
    shelf.add(source=Source.YOUTUBE, url=link, minutes=40)
    another, other = shelf.add(title="Another talk", minutes=10)
    topic = shelf.topic("Talks", [entity, other])

    page = web.get("/api/items", params={"topic": topic}).json()
    assert ids_of(page) == [first, another]
    assert [c["rank"] for c in page["items"]] == [1, 2]
    assert (page["topic"]["count"], page["topic"]["minutes_left"]) == (2, 50)


@pytest.mark.db
def test_claude_sees_one_card_and_marks_every_save(
    session_factory, db_url: str, shelf: Shelf, db: Engine
) -> None:
    server = build_server(
        session_factory, Settings(database_url=db_url, embedding_model=MODEL), KeyedEmbedder()
    )
    link = "https://www.example.com/agents"
    first, _ = shelf.add(title="Building agents", url=link)
    second, _ = shelf.add(source=Source.X, title="Building agents", url=link, note="thread")

    found = data(call(server, "search_backlog", {"query": "agents"}))["results"]
    assert len(found) == 1
    assert found[0]["saved_from"] == ["Chrome bookmark", "X post"]
    assert found[0]["your_notes"] == ["thread"]

    done = data(call(server, "mark_status", {"item_id": second, "status": "done"}))
    assert (done["item_id"], done["status"], done["changed"]) == (first, "done", True)
    assert scalar(db, "SELECT count(*) FROM items WHERE status = 'consumed'") == 2
    assert (
        data(call(server, "search_backlog", {"query": "agents", "status": "open"}))["results"] == []
    )


# ---------------------------------------------------------------------------- kipple merge


@pytest.fixture
def runner(db: Engine, db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[CliRunner]:
    monkeypatch.setenv("DATABASE_URL", db_url)
    get_settings.cache_clear()
    yield CliRunner()
    get_settings.cache_clear()


def flat(output: str) -> str:
    return " ".join(output.split())


@pytest.mark.db
def test_kipple_merge_previews_then_merges(runner: CliRunner, session_factory, db: Engine) -> None:
    assert "Nothing to merge" in flat(runner.invoke(cli.app, ["merge"]).output)

    page, _ = save(session_factory, PAGE, title="Queues on Postgres")
    short, _ = save(session_factory, "https://bit.ly/q", Source.X, final_url=PAGE)

    preview = runner.invoke(cli.app, ["merge", "--dry-run"])
    assert preview.exit_code == 0, preview.output
    shown = flat(preview.output)
    assert f"keep #{page} Queues on Postgres (chrome)" in shown
    assert f"join #{short} https://bit.ly/q (x)" in shown
    assert "preview only" in shown
    assert scalar(db, "SELECT count(*) FROM events WHERE type = 'entity_merged'") == 0

    done = runner.invoke(cli.app, ["merge"])
    assert done.exit_code == 0, done.output
    assert "1 merged" in flat(done.output)
    assert scalar(db, "SELECT actor FROM events WHERE type = 'entity_merged'") == "librarian"
    assert "Nothing to merge" in flat(runner.invoke(cli.app, ["merge"]).output)
