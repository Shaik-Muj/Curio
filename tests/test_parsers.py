"""Pure parser tests (no database). Fixtures in tests/fixtures/ are synthetic."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from backlog_brain.importers import (
    ImportRecord,
    Skipped,
    parse_chrome_bookmarks,
    parse_takeout_playlist,
    parse_timestamp,
    parse_url_list,
)
from backlog_brain.importers.chrome import all_folders, folder_matches, read_bookmarks
from backlog_brain.importers.urllist import find_url


def ts(epoch: int) -> datetime:
    return datetime.fromtimestamp(epoch, UTC)


def records(items: list[ImportRecord | Skipped]) -> list[ImportRecord]:
    return [r for r in items if isinstance(r, ImportRecord)]


def skipped(items: list[ImportRecord | Skipped]) -> list[Skipped]:
    return [r for r in items if isinstance(r, Skipped)]


# --------------------------------------------------------------------------- Chrome


def test_chrome_reads_every_bookmark_with_its_folder_path(fixtures_dir: Path) -> None:
    bookmarks = read_bookmarks(fixtures_dir / "chrome_bookmarks.html")
    assert [(b.title, "/".join(b.folder)) for b in bookmarks] == [
        ("Example start page", "Bookmarks bar"),
        ("My bookmarklet", "Bookmarks bar"),
        ("Attention variants & friends", "Bookmarks bar/Read later"),  # &amp; decoded
        ("A talk on YouTube", "Bookmarks bar/Read later"),
        ("Async Rust, explained", "Bookmarks bar/Read later/Deep"),
        ("Same talk, other link", "Other bookmarks"),
        ("Chrome settings", "Other bookmarks"),
        ("A thread", "Other bookmarks"),
    ]
    assert bookmarks[0].added_at == ts(1600000100)
    assert bookmarks[5].url == "https://www.youtube.com/watch?v=aaaaaaaaaa1&t=42s"


def test_chrome_records_carry_folder_meta_and_saved_at(fixtures_dir: Path) -> None:
    items = list(parse_chrome_bookmarks(fixtures_dir / "chrome_bookmarks.html"))
    assert len(records(items)) == 8  # non-http URLs are rejected later, by capture()
    paper = next(r for r in records(items) if "arxiv" in r.url)
    assert paper.meta == {"folder": "Bookmarks bar/Read later"}
    assert paper.saved_at == ts(1700000400)
    assert paper.title == "Attention variants & friends"


@pytest.mark.parametrize(
    ("folder", "expected_titles"),
    [
        (
            "Read later",
            ["Attention variants & friends", "A talk on YouTube", "Async Rust, explained"],
        ),
        (
            "read LATER",
            ["Attention variants & friends", "A talk on YouTube", "Async Rust, explained"],
        ),
        ("Bookmarks bar/Read later/Deep", ["Async Rust, explained"]),
        ("Deep", ["Async Rust, explained"]),
        ("Other bookmarks", ["Same talk, other link", "Chrome settings", "A thread"]),
        ("Nope", []),
        ("Bookmarks bar/Deep", []),  # must be contiguous
    ],
)
def test_chrome_folder_filter(fixtures_dir: Path, folder: str, expected_titles: list[str]) -> None:
    items = parse_chrome_bookmarks(fixtures_dir / "chrome_bookmarks.html", folder=folder)
    assert [r.title for r in records(list(items))] == expected_titles


def test_chrome_folder_helpers(fixtures_dir: Path) -> None:
    assert folder_matches(("A", "B", "C"), ["b", "c"])
    assert not folder_matches(("A", "B", "C"), ["a", "c"])
    assert all_folders(read_bookmarks(fixtures_dir / "chrome_bookmarks.html")) == [
        "Bookmarks bar",
        "Bookmarks bar/Read later",
        "Bookmarks bar/Read later/Deep",
        "Other bookmarks",
    ]


# --------------------------------------------------------------------------- YouTube


def test_youtube_legacy_layout(fixtures_dir: Path) -> None:
    items = list(parse_takeout_playlist(fixtures_dir / "youtube_legacy" / "Watch later.csv"))
    recs = records(items)
    assert [r.url for r in recs] == [
        "https://www.youtube.com/watch?v=aaaaaaaaaa1",
        "https://www.youtube.com/watch?v=bbbbbbbbbb2",
        "https://www.youtube.com/watch?v=cccccccccc3",
    ]
    assert recs[0].saved_at == datetime(2021, 3, 4, 5, 6, 7, tzinfo=UTC)
    assert recs[2].saved_at is None  # empty "Time Added"
    assert recs[0].meta == {"playlist": "Watch later", "video_id": "aaaaaaaaaa1"}
    assert [s.raw for s in skipped(items)] == ["not-a-video-id"]


def test_youtube_current_layout(fixtures_dir: Path) -> None:
    path = fixtures_dir / "youtube_current" / "Watch later-videos.csv"
    recs = records(list(parse_takeout_playlist(path)))
    assert [r.meta["video_id"] for r in recs] == ["aaaaaaaaaa1", "dddddddddd4", "eeeeeeeeee5"]
    assert all(r.meta["playlist"] == "Watch later" for r in recs)  # from the file name
    assert recs[1].saved_at == datetime(2024, 1, 15, 8, 0, 0, 123456, tzinfo=UTC)
    assert recs[2].saved_at == datetime(2024, 2, 20, 21, 15, tzinfo=UTC)


def test_youtube_rejects_files_without_a_video_header(tmp_path: Path) -> None:
    path = tmp_path / "random.csv"
    path.write_text("a,b\n1,2\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Video ID"):
        list(parse_takeout_playlist(path))


# --------------------------------------------------------------------------- URL lists


def test_txt_url_list(fixtures_dir: Path) -> None:
    items = list(parse_url_list(fixtures_dir / "urls.txt"))
    assert [(r.url, r.title) for r in records(items)] == [
        ("https://example.com/a?utm_campaign=x", None),
        ("https://Example.com/a/", None),
        ("https://en.wikipedia.org/wiki/Python_(programming_language)", None),
        ("https://doc.rust-lang.org/book/", "The Rust book"),
        ("www.example.net/page", None),
    ]
    assert [s.raw for s in skipped(items)] == [
        "not a url at all",
        "mailto:someone@example.com",
    ]


def test_csv_with_header_maps_columns(fixtures_dir: Path) -> None:
    items = list(parse_url_list(fixtures_dir / "x_bookmarks.csv"))
    recs = records(items)
    assert [r.url for r in recs] == [
        "https://twitter.com/alice/status/1111111111111111111?s=20",
        "https://x.com/Bob/status/2222222222222222222/photo/1",
        "https://x.com/alice/status/1111111111111111111",
    ]
    assert recs[0].raw_content == "A thread about agents, with commas"
    assert recs[0].saved_at == datetime(2024, 5, 1, 10, tzinfo=UTC)
    assert recs[1].note == "check this"
    assert len(skipped(items)) == 1


def test_csv_without_header_uses_first_url_cell(tmp_path: Path) -> None:
    path = tmp_path / "plain.csv"
    path.write_text("first,https://a.example/1\nhttps://a.example/2,second\n", encoding="utf-8")
    assert [r.url for r in records(list(parse_url_list(path)))] == [
        "https://a.example/1",
        "https://a.example/2",
    ]


def test_tsv_and_unknown_url_column(tmp_path: Path) -> None:
    path = tmp_path / "list.tsv"
    path.write_text("where\twhat\nhttps://a.example/x\tthing\n", encoding="utf-8")
    assert [r.url for r in records(list(parse_url_list(path)))] == ["https://a.example/x"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("see https://example.com/a.", "https://example.com/a"),
        ("(https://example.com/a)", "https://example.com/a"),
        ("https://en.wikipedia.org/wiki/X_(y)", "https://en.wikipedia.org/wiki/X_(y)"),
        ("'https://example.com/q?x=1',", "https://example.com/q?x=1"),
        ("go to www.example.com/now!", "www.example.com/now"),
        ("nothing here", None),
    ],
)
def test_find_url(text: str, expected: str | None) -> None:
    assert find_url(text) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2021-03-04 05:06:07 UTC", datetime(2021, 3, 4, 5, 6, 7, tzinfo=UTC)),
        ("2024-02-20T21:15:00Z", datetime(2024, 2, 20, 21, 15, tzinfo=UTC)),
        ("2024-02-20T23:15:00+02:00", datetime(2024, 2, 20, 21, 15, tzinfo=UTC)),
        ("2024-05-01", datetime(2024, 5, 1, tzinfo=UTC)),
        ("1700000000", ts(1700000000)),
        ("1700000000000", ts(1700000000)),
        ("1700000000000000", ts(1700000000)),
        ("garbage", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_timestamp(value: str | None, expected: datetime | None) -> None:
    assert parse_timestamp(value) == expected
