"""Phase 5 extras: the worker refuses links to this computer or a private network (D44, SPEC
§14 #8), and a note without a link is carded from its own text."""

from __future__ import annotations

import httpx2
import pytest
from sqlalchemy.orm import Session, sessionmaker

from backlog_brain.capture import CaptureRequest, InvalidNoteError, capture
from backlog_brain.enrich import enrich_item
from backlog_brain.fetchers import Fetchers, PrivateAddressError, refuse_private_addresses
from backlog_brain.models import Source
from tests.fakes import FakeLLM, FakeWeb, html, make_services

ARTICLE = (
    "<html><head><title>T</title></head><body><p>" + "Words here. " * 20 + "</p></body></html>"
)
PUBLIC = {"example.com": ["93.184.215.14"]}


def fetchers_for(web: FakeWeb, names: dict[str, list[str]]) -> Fetchers:
    client = httpx2.Client(
        transport=httpx2.MockTransport(web),
        follow_redirects=True,
        event_hooks={"request": [refuse_private_addresses(lambda host: names.get(host, []))]},
    )
    return Fetchers(client, None)


@pytest.mark.parametrize(
    "host", ["127.0.0.1", "10.0.0.5", "192.168.1.20", "169.254.169.254", "0.0.0.0", "[::1]"]
)
def test_private_addresses_are_refused(host: str) -> None:
    web = FakeWeb({f"{host.strip('[]')}/page": html(ARTICLE)})
    result = fetchers_for(web, {}).fetch_article(f"http://{host}/page")
    assert not result.ok
    assert "PrivateAddressError" in (result.error or "")
    assert web.requests == []


@pytest.mark.parametrize(
    ("host", "addresses"),
    [
        ("localhost", ["127.0.0.1", "::1"]),
        ("nas.home", ["192.168.0.10"]),
        ("mixed.example", ["93.184.215.14", "10.1.1.1"]),
    ],
)
def test_names_that_lead_inside_are_refused(host: str, addresses: list[str]) -> None:
    web = FakeWeb({f"{host}/page": html(ARTICLE)})
    result = fetchers_for(web, {host: addresses}).fetch_article(f"http://{host}/page")
    assert "PrivateAddressError" in (result.error or "")
    assert web.requests == []


def test_public_sites_are_read() -> None:
    web = FakeWeb({"example.com/page": html(ARTICLE)})
    assert fetchers_for(web, PUBLIC).fetch_article("https://example.com/page").ok


def test_a_redirect_into_the_private_network_is_refused() -> None:
    web = FakeWeb(
        {
            "example.com/go": httpx2.Response(302, headers={"location": "http://127.0.0.1/admin"}),
            "127.0.0.1/admin": html(ARTICLE),
        }
    )
    result = fetchers_for(web, PUBLIC).fetch_article("https://example.com/go")
    assert "PrivateAddressError" in (result.error or "")
    assert [str(r.url) for r in web.requests] == ["https://example.com/go"]


def test_a_name_that_does_not_resolve_fails_the_ordinary_way() -> None:
    refuse_private_addresses(lambda host: [])(httpx2.Request("GET", "https://nowhere.invalid/"))


def test_the_workers_client_checks_every_request() -> None:
    fetchers = Fetchers.create(timeout=5, max_bytes=1000)
    try:
        (check,) = fetchers.http.event_hooks["request"]
        with pytest.raises(PrivateAddressError):
            check(httpx2.Request("GET", "http://127.0.0.1:5433/"))
    finally:
        fetchers.close()


# ---------------------------------------------------------------------------- notes


@pytest.mark.db
def test_a_note_is_carded_from_its_own_text_without_fetching(
    session_factory: sessionmaker[Session], db_url: str
) -> None:
    with session_factory.begin() as s:
        saved = capture(
            s,
            CaptureRequest(
                url=None,
                source=Source.MANUAL,
                title="RAG chat",
                raw_content="We compared chunk sizes.",
                note="revisit",
            ),
            actor="mcp",
        )
    web, llm = FakeWeb(), FakeLLM()
    outcome = enrich_item(session_factory, make_services(db_url, web=web, llm=llm), saved.item_id)
    assert outcome.fetch == "not needed"
    assert web.requests == []
    _, prompt = llm.calls[0]
    assert "- URL: (none: a note)" in prompt
    assert "a note saved without a link" in prompt
    assert "We compared chunk sizes." in prompt


@pytest.mark.db
@pytest.mark.parametrize(
    ("request_", "message"),
    [
        (CaptureRequest(url=None, source=Source.CHROME, title="T", raw_content="x"), "manual"),
        (CaptureRequest(url=None, source=Source.MANUAL, raw_content="x"), "title"),
        (CaptureRequest(url=None, source=Source.MANUAL, title="T", raw_content=" "), "text"),
    ],
)
def test_a_note_needs_a_manual_source_a_title_and_text(
    session_factory: sessionmaker[Session], request_: CaptureRequest, message: str
) -> None:
    with pytest.raises(InvalidNoteError, match=message), session_factory.begin() as s:
        capture(s, request_, actor="test")
