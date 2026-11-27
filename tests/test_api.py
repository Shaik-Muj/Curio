"""POST /capture and GET /healthz (docs/SPEC.md §6)."""

from __future__ import annotations

import statistics
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from tests.conftest import scalar

pytestmark = pytest.mark.db


def test_capture_creates_then_is_idempotent(client: TestClient, db: Engine) -> None:
    body = {"url": "https://youtu.be/dQw4w9WgXcQ?si=abc", "source": "manual", "title": "Song"}
    first = client.post("/capture", json=body)
    assert first.status_code == 201
    data = first.json()
    assert data == {
        "item_id": data["item_id"],
        "entity_id": data["entity_id"],
        "canonical_url": "https://youtube.com/watch?v=dQw4w9WgXcQ",
        "created": True,
        "status": "saved",
    }

    again = client.post(
        "/capture",
        json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=5", "source": "manual"},
    )
    assert again.status_code == 200
    assert again.json() | {"created": True} == data
    assert scalar(db, "SELECT count(*) FROM items") == 1
    assert scalar(db, "SELECT count(*) FROM jobs WHERE kind = 'enrich' AND priority = 10") == 1
    # API repeats are logged as an interest signal
    assert scalar(db, "SELECT count(*) FROM events WHERE type = 'recaptured'") == 1


def test_capture_stores_note_as_why_saved(client: TestClient, db: Engine) -> None:
    client.post(
        "/capture",
        json={"url": "https://example.com/x", "source": "x", "note": "for the agents post"},
    )
    assert scalar(db, "SELECT why_saved FROM items") == "for the agents post"
    assert scalar(db, "SELECT source FROM items") == "x"


@pytest.mark.parametrize(
    "body",
    [
        {"url": "javascript:alert(1)", "source": "manual"},
        {"url": "not a url", "source": "manual"},
        {"url": "", "source": "manual"},
        {"url": "https://example.com", "source": "pocket"},
        {"url": "https://example.com"},
        {"url": "https://example.com", "source": "manual", "unexpected": 1},
    ],
)
def test_capture_rejects_bad_input(client: TestClient, db: Engine, body: dict) -> None:
    response = client.post("/capture", json=body)
    assert response.status_code == 422
    assert scalar(db, "SELECT count(*) FROM items") == 0


def test_invalid_url_error_names_the_field(client: TestClient) -> None:
    response = client.post("/capture", json={"url": "chrome://settings", "source": "manual"})
    assert response.json()["detail"][0]["loc"] == ["body", "url"]


def test_healthz(client: TestClient) -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_capture_is_fast(client: TestClient, db: Engine) -> None:
    """Spec: POST /capture returns in < 100 ms (median of fresh saves, warm pool)."""
    for i in range(3):  # warm up the connection pool
        client.post("/capture", json={"url": f"https://warmup.example/{i}", "source": "manual"})
    timings = []
    for i in range(30):
        start = time.perf_counter()
        response = client.post(
            "/capture", json={"url": f"https://example.com/post/{i}", "source": "manual"}
        )
        timings.append((time.perf_counter() - start) * 1000)
        assert response.status_code == 201
    median = statistics.median(timings)
    p95 = sorted(timings)[int(len(timings) * 0.95) - 1]
    print(f"capture latency: median {median:.1f} ms, p95 {p95:.1f} ms, max {max(timings):.1f} ms")
    assert median < 100
    assert p95 < 100
