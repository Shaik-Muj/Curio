"""Saves from the "Save to Kipple" Chrome extension: POST /api/save (Phase 6, D46, D47)."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from backlog_brain.config import EXTENSION_ID
from backlog_brain.db import make_session_factory
from backlog_brain.extension import ExtensionSave, build_request, classify, clean_title
from backlog_brain.importers.base import run_import
from backlog_brain.importers.claude import conversation_to_record
from backlog_brain.models import Source
from backlog_brain.urls import InvalidURLError, canonicalize
from tests.conftest import LOCAL, scalar

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = {"origin": f"chrome-extension://{EXTENSION_ID}"}
CHAT_ID = "0b1c2d3e-1111-2222-3333-444455556666"
CHAT_URL = f"https://claude.ai/chat/{CHAT_ID}"
NOW = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)


def conversation(updated_at: str = "2026-12-02T09:00:00Z", reply: str = "Here is a plan") -> dict:
    """A claude.ai chat as the extension sends it (synthetic)."""
    return {
        "uuid": CHAT_ID,
        "name": "Planning a trip",
        "created_at": "2026-12-01T09:00:00Z",
        "updated_at": updated_at,
        "current_leaf_message_uuid": "m2",
        "chat_messages": [
            {
                "uuid": "m1",
                "parent_message_uuid": None,
                "sender": "human",
                "created_at": "2026-12-01T09:00:00Z",
                "text": "Help me plan",
                "content": [{"type": "text", "text": "Help me plan"}],
                "attachments": [{"file_name": "notes.txt"}],
            },
            {
                "uuid": "m2",
                "parent_message_uuid": "m1",
                "sender": "assistant",
                "created_at": "2026-12-01T09:01:00Z",
                "content": [
                    {"type": "tool_use", "name": "web_search"},
                    {"type": "tool_result"},
                    {"type": "text", "text": reply},
                ],
            },
        ],
    }


# --- what kind of save a link is ---------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "source"),
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=10", Source.YOUTUBE),
        ("https://youtu.be/dQw4w9WgXcQ", Source.YOUTUBE),
        ("https://youtube.com/shorts/dQw4w9WgXcQ", Source.YOUTUBE),
        ("https://www.youtube.com/@somechannel", Source.CHROME),
        ("https://twitter.com/someone/status/1234567890?s=20", Source.X),
        ("https://x.com/someone/status/1234567890/photo/1", Source.X),
        ("https://x.com/home", Source.CHROME),
        (CHAT_URL, Source.CLAUDE),
        ("https://claude.ai/new", Source.CHROME),
        ("https://example.com/post?utm_source=feed", Source.CHROME),
    ],
)
def test_classify(url: str, source: Source) -> None:
    assert classify(canonicalize(url)) == source


@pytest.mark.parametrize(
    ("title", "source", "expected"),
    [
        ("(3) Never Gonna Give You Up - YouTube", Source.YOUTUBE, "Never Gonna Give You Up"),
        ('Someone on X: "hello" / X', Source.X, 'Someone on X: "hello"'),
        ("Planning a trip - Claude", Source.CLAUDE, "Planning a trip"),
        ("A page - YouTube", Source.CHROME, "A page - YouTube"),  # only the site's own suffix
        (" - YouTube", Source.YOUTUBE, "- YouTube"),  # never left empty
        ("  spaced \n title ", Source.CHROME, "spaced title"),
        ("   ", Source.CHROME, None),
        (None, Source.CHROME, None),
    ],
)
def test_clean_title(title: str | None, source: Source, expected: str | None) -> None:
    assert clean_title(title, source) == expected


# --- building the capture request ----------------------------------------------------------


def test_a_chat_is_read_like_a_data_export() -> None:
    save = ExtensionSave(
        url=CHAT_URL, title="ignored - Claude", note="for the trip", chat=conversation()
    )
    request, refresh = build_request(save, now=NOW)
    assert refresh is True  # a newer copy replaces an older one (D19)
    assert request.source == Source.CLAUDE
    assert request.title == "Planning a trip"  # the chat's own name
    assert request.note == "for the trip"
    assert request.raw_content == (
        "User:\nHelp me plan\n[attached: notes.txt]\n\nClaude:\n[Claude used: web_search x1]\n"
        "Here is a plan"
    )
    assert request.source_updated_at == datetime(2026, 12, 2, 9, 0, tzinfo=UTC)
    assert request.saved_at == NOW
    assert request.meta["via"] == "extension"
    assert request.meta["read_from"] == "claude.ai"
    assert request.meta["conversation_uuid"] == CHAT_ID


def test_a_chat_for_another_page_is_not_used() -> None:
    other = conversation() | {"uuid": "99999999-1111-2222-3333-444455556666"}
    save = ExtensionSave(url=CHAT_URL, title="Planning - Claude", chat=other, page_text="on screen")
    request, refresh = build_request(save, now=NOW)
    assert refresh is False
    assert request.title == "Planning"
    assert request.raw_content == "on screen"
    assert request.meta == {"via": "extension", "read_from": "screen"}


def test_a_chat_that_could_not_be_read_keeps_its_link() -> None:
    request, refresh = build_request(ExtensionSave(url=CHAT_URL, page_text="  "), now=NOW)
    assert (request.raw_content, refresh, request.meta) == (None, False, {"via": "extension"})


def test_other_pages_are_read_later_by_the_worker() -> None:
    save = ExtensionSave(
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        title="(1) Song - YouTube",
        page_text="not used outside claude.ai",
        chat=conversation(),
    )
    request, refresh = build_request(save, now=NOW)
    assert (request.source, request.title, request.raw_content, refresh) == (
        Source.YOUTUBE,
        "Song",
        None,
        False,
    )
    assert request.url == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"  # the original link


def test_saved_at_is_when_the_button_was_pressed() -> None:
    earlier = NOW - timedelta(days=2)  # waited offline
    request, _ = build_request(ExtensionSave(url="https://example.com", saved_at=earlier), now=NOW)
    assert request.saved_at == earlier
    later = NOW + timedelta(hours=1)  # a clock running fast can't save in the future
    request, _ = build_request(ExtensionSave(url="https://example.com", saved_at=later), now=NOW)
    assert request.saved_at == NOW


def test_browser_pages_are_refused() -> None:
    with pytest.raises(InvalidURLError):
        build_request(ExtensionSave(url="chrome://newtab/"), now=NOW)


def test_manifest_key_pins_the_extension_id() -> None:
    """Chrome derives the ID from the manifest's key; Kipple only accepts that ID (D47)."""
    manifest = json.loads((ROOT / "extension" / "manifest.json").read_text(encoding="utf-8"))
    digest = hashlib.sha256(base64.b64decode(manifest["key"])).hexdigest()[:32]
    assert "".join(chr(ord("a") + int(c, 16)) for c in digest) == EXTENSION_ID
    assert manifest["host_permissions"] == ["http://127.0.0.1/*"]  # it only talks to Kipple


# --- POST /api/save --------------------------------------------------------------------


def post(client: TestClient, body: dict[str, Any], headers: dict[str, str] = ORIGIN) -> Any:
    return client.post("/api/save", json=body, headers=headers)


@pytest.mark.db
def test_save_a_video_then_again(client: TestClient, db: Engine) -> None:
    body = {
        "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=5",
        "title": "(2) Song - YouTube",
        "note": "for the playlist",
        "saved_at": "2026-12-14T09:00:00Z",
    }
    first = post(client, body)
    assert first.status_code == 201
    assert first.json() == {
        "item_id": first.json()["item_id"],
        "created": True,
        "source": "youtube",
        "title": "Song",
        "status": "saved",
        "read_from": None,
    }
    # the same video from Watch Later (or the extension again) is the same item
    again = post(client, {"url": "https://youtu.be/dQw4w9WgXcQ"})
    assert again.status_code == 200
    assert again.json()["created"] is False
    assert again.json()["title"] == "Song"
    assert scalar(db, "SELECT count(*) FROM items") == 1
    assert scalar(db, "SELECT why_saved FROM items") == "for the playlist"
    assert scalar(db, "SELECT saved_at FROM items") == datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
    assert scalar(db, "SELECT count(*) FROM jobs WHERE kind = 'enrich'") == 1
    assert scalar(db, "SELECT count(*) FROM events WHERE actor = 'extension'") == 2
    assert scalar(db, "SELECT payload->'meta'->>'via' FROM events WHERE type = 'captured'") == (
        "extension"
    )


@pytest.mark.db
def test_only_this_extension_may_save(client: TestClient, db: Engine) -> None:
    body = {"url": "https://example.com/a"}
    for origin in ("chrome-extension://abcdefghijklmnopabcdefghijklmnop", "https://evil.example"):
        assert post(client, body, {"origin": origin}).status_code == 403
    # the extension may use the save address only
    capture = {"url": "https://example.com/a", "source": "manual"}
    assert client.post("/capture", json=capture, headers=ORIGIN).status_code == 403
    assert scalar(db, "SELECT count(*) FROM items") == 0
    assert post(client, body).status_code == 201
    assert post(client, {"url": "https://example.com/b"}, {}).status_code == 201  # scripts
    assert post(client, {"url": "https://example.com/c"}, {"origin": LOCAL}).status_code == 201


@pytest.mark.db
def test_a_saved_chat_and_its_data_export_are_one_item(client: TestClient, db: Engine) -> None:
    assert post(client, {"url": CHAT_URL, "chat": conversation()}).status_code == 201
    later = conversation(updated_at="2026-12-05T09:00:00Z", reply="Plan, continued")
    with make_session_factory(db).begin() as session:
        report = run_import(
            session,
            importer="claude",
            source=Source.CLAUDE,
            path="conversations.json",
            records=[conversation_to_record(later)],
            refresh_from_source=True,
        )
    assert (report.created, report.updated) == (0, 1)
    assert scalar(db, "SELECT count(*) FROM items") == 1
    assert scalar(db, "SELECT raw_content FROM items").endswith("Plan, continued")


@pytest.mark.db
def test_a_newer_copy_of_a_chat_replaces_the_older(client: TestClient, db: Engine) -> None:
    old = post(client, {"url": CHAT_URL, "chat": conversation(reply="First answer")})
    assert old.status_code == 201
    assert old.json()["source"] == "claude"
    assert old.json()["read_from"] == "claude.ai"
    newer = conversation(updated_at="2026-12-03T09:00:00Z", reply="A better plan")
    again = post(client, {"url": CHAT_URL, "chat": newer, "note": "read before the trip"})
    assert again.status_code == 200
    assert scalar(db, "SELECT raw_content FROM items").endswith("A better plan")
    assert scalar(db, "SELECT why_saved FROM items") == "read before the trip"
    assert scalar(db, "SELECT count(*) FROM events WHERE type = 'source_updated'") == 1
    # an older copy (say, from an earlier data export) changes nothing
    post(client, {"url": CHAT_URL, "chat": conversation(reply="First answer")})
    assert scalar(db, "SELECT raw_content FROM items").endswith("A better plan")


@pytest.mark.db
def test_a_chat_from_the_screen(client: TestClient, db: Engine) -> None:
    response = post(
        client, {"url": CHAT_URL, "title": "Trip - Claude", "page_text": "User: hi\nClaude: hello"}
    )
    assert response.json()["read_from"] == "screen"
    assert response.json()["title"] == "Trip"
    assert scalar(db, "SELECT raw_content FROM items") == "User: hi\nClaude: hello"


@pytest.mark.db
def test_bad_saves_are_refused(client: TestClient, db: Engine) -> None:
    response = post(client, {"url": "chrome://newtab/"})
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "url"]
    assert post(client, {"url": "https://example.com", "extra": 1}).status_code == 422
    assert post(
        client, {"url": "https://example.com", "saved_at": "2026-12-14T09:00"}
    ).status_code == (
        422  # a time without a zone
    )
    assert scalar(db, "SELECT count(*) FROM items") == 0
