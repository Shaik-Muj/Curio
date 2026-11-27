"""Chrome bookmarks HTML export (Netscape Bookmark File Format).

Structure: folders are `<DT><H3>Name</H3>` followed by a `<DL>` holding their children; links are
`<DT><A HREF=... ADD_DATE=...>Title</A>`. The HTML is not well-formed (unclosed DT/p), so this
uses a small state machine over the stdlib HTMLParser rather than a DOM.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path

from backlog_brain.importers.base import ImportRecord, Skipped, epoch_to_datetime


@dataclass(frozen=True, slots=True)
class Bookmark:
    url: str
    title: str | None
    added_at: datetime | None
    folder: tuple[str, ...]


class _BookmarkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.bookmarks: list[Bookmark] = []
        self._stack: list[str | None] = []  # one entry per open <DL>; None = unnamed (root)
        self._pending_folder: str | None = None
        self._h3: list[str] | None = None
        self._link: dict[str, str | None] | None = None
        self._link_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "h3":
            self._h3 = []
        elif tag == "dl":
            self._stack.append(self._pending_folder)
            self._pending_folder = None
        elif tag == "a":
            self._pending_folder = None
            self._link = dict(attrs)
            self._link_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "h3" and self._h3 is not None:
            self._pending_folder = "".join(self._h3).strip()
            self._h3 = None
        elif tag == "dl":
            if self._stack:
                self._stack.pop()
        elif tag == "a" and self._link is not None:
            add_date = self._link.get("add_date")
            self.bookmarks.append(
                Bookmark(
                    url=(self._link.get("href") or "").strip(),
                    title="".join(self._link_text).strip() or None,
                    added_at=_parse_add_date(add_date),
                    folder=tuple(name for name in self._stack if name),
                )
            )
            self._link = None

    def handle_data(self, data: str) -> None:
        if self._h3 is not None:
            self._h3.append(data)
        elif self._link is not None:
            self._link_text.append(data)


def _parse_add_date(value: str | None) -> datetime | None:
    if not value or not value.strip().isdigit():
        return None
    return epoch_to_datetime(float(value))


def read_bookmarks(path: Path) -> list[Bookmark]:
    parser = _BookmarkParser()
    parser.feed(path.read_text(encoding="utf-8", errors="replace"))
    parser.close()
    return parser.bookmarks


def folder_matches(folder: Sequence[str], wanted: Sequence[str]) -> bool:
    """True if `wanted` appears as a contiguous run of folder names (case-insensitive)."""
    path = [name.casefold() for name in folder]
    want = [name.casefold() for name in wanted]
    if not want:
        return True
    return any(path[i : i + len(want)] == want for i in range(len(path) - len(want) + 1))


def split_folder_arg(folder: str) -> list[str]:
    return [part.strip() for part in folder.split("/") if part.strip()]


def all_folders(bookmarks: Sequence[Bookmark]) -> list[str]:
    return sorted({"/".join(b.folder) for b in bookmarks if b.folder})


def parse_chrome_bookmarks(
    path: Path, folder: str | None = None
) -> Iterator[ImportRecord | Skipped]:
    wanted = split_folder_arg(folder) if folder else []
    for bookmark in read_bookmarks(path):
        if wanted and not folder_matches(bookmark.folder, wanted):
            continue
        if not bookmark.url:
            yield Skipped("bookmark without HREF", bookmark.title or "")
            continue
        yield ImportRecord(
            url=bookmark.url,
            title=bookmark.title,
            saved_at=bookmark.added_at,
            meta={"folder": "/".join(bookmark.folder)},
        )
