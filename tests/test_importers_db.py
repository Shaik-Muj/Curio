"""Importers end to end against the database: counts and idempotency (docs/SPEC.md §7)."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from backlog_brain.importers import (
    ImportReport,
    parse_chrome_bookmarks,
    parse_takeout_playlist,
    parse_url_list,
    run_import,
)
from backlog_brain.models import Source
from tests.conftest import scalar

pytestmark = pytest.mark.db


def run(factory: sessionmaker[Session], importer: str, source: Source, path: Path, records):
    with factory.begin() as s:
        return run_import(
            s, importer=importer, source=source, path=str(path), records=records(path)
        )


def counts(report: ImportReport) -> tuple[int, int, int, int, int]:
    return (report.seen, report.created, report.existing, report.updated, report.skipped)


def test_chrome_import_is_idempotent(session_factory, db: Engine, fixtures_dir: Path) -> None:
    path = fixtures_dir / "chrome_bookmarks.html"
    first = run(session_factory, "chrome", Source.CHROME, path, parse_chrome_bookmarks)
    # 8 rows: 5 new, the second YouTube link is the same video (earlier date -> "updated"),
    # javascript: and chrome:// are skipped
    assert counts(first) == (8, 5, 0, 1, 2)
    assert any("javascript" in e for e in first.skipped_examples)

    second = run(session_factory, "chrome", Source.CHROME, path, parse_chrome_bookmarks)
    assert counts(second) == (8, 0, 6, 0, 2)

    assert scalar(db, "SELECT count(*) FROM items") == 5
    assert scalar(db, "SELECT count(*) FROM jobs") == 5
    assert scalar(db, "SELECT count(*) FROM events WHERE type = 'captured'") == 5
    assert scalar(db, "SELECT count(*) FROM events WHERE type = 'import_run'") == 2
    assert (
        scalar(
            db, "SELECT payload->'meta'->>'folder' FROM events WHERE payload->>'url' LIKE '%arxiv%'"
        )
        == "Bookmarks bar/Read later"
    )
    # the video was saved twice in the file; the earliest ADD_DATE wins
    assert str(
        scalar(db, "SELECT saved_at FROM items WHERE canonical_url LIKE '%aaaaaaaaaa1'")
    ).startswith("2022-04-15")


def test_chrome_folder_import(session_factory, db: Engine, fixtures_dir: Path) -> None:
    path = fixtures_dir / "chrome_bookmarks.html"
    report = run(
        session_factory,
        "chrome",
        Source.CHROME,
        path,
        lambda p: parse_chrome_bookmarks(p, folder="Read later"),
    )
    assert counts(report) == (3, 3, 0, 0, 0)


def test_youtube_imports_share_entities_with_other_sources(
    session_factory, db: Engine, fixtures_dir: Path
) -> None:
    legacy = fixtures_dir / "youtube_legacy" / "Watch later.csv"
    current = fixtures_dir / "youtube_current" / "Watch later-videos.csv"
    first = run(session_factory, "youtube", Source.YOUTUBE, legacy, parse_takeout_playlist)
    assert counts(first) == (4, 3, 0, 0, 1)
    # aaaaaaaaaa1 is in both exports; the later timestamp doesn't change anything
    second = run(session_factory, "youtube", Source.YOUTUBE, current, parse_takeout_playlist)
    assert counts(second) == (3, 2, 1, 0, 0)

    run(
        session_factory,
        "chrome",
        Source.CHROME,
        fixtures_dir / "chrome_bookmarks.html",
        parse_chrome_bookmarks,
    )
    video = "https://youtube.com/watch?v=aaaaaaaaaa1"
    assert scalar(db, "SELECT count(*) FROM items WHERE canonical_url = :u", u=video) == 2
    assert (
        scalar(db, "SELECT count(DISTINCT entity_id) FROM items WHERE canonical_url = :u", u=video)
        == 1
    )


def test_url_list_import(session_factory, db: Engine, fixtures_dir: Path) -> None:
    report = run(session_factory, "urls", Source.MANUAL, fixtures_dir / "urls.txt", parse_url_list)
    # example.com/a appears twice (tracking param / trailing slash variants)
    assert counts(report) == (7, 4, 1, 0, 2)
    assert scalar(db, "SELECT title FROM items WHERE canonical_url LIKE '%rust-lang%'") == (
        "The Rust book"
    )


def test_x_bookmarks_csv_as_source_x(session_factory, db: Engine, fixtures_dir: Path) -> None:
    report = run(
        session_factory, "urls", Source.X, fixtures_dir / "x_bookmarks.csv", parse_url_list
    )
    assert counts(report) == (4, 2, 0, 1, 1)
    assert scalar(db, "SELECT count(*) FROM items WHERE source = 'x'") == 2
    assert (
        scalar(
            db,
            "SELECT raw_content FROM items WHERE canonical_url = 'https://x.com/i/status/1111111111111111111'",
        )
        == "A thread about agents, with commas"
    )
    assert scalar(db, "SELECT why_saved FROM items WHERE why_saved IS NOT NULL") == "check this"
