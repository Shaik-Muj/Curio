"""Generic list of URLs: `.txt` (one per line) or `.csv`/`.tsv` with a detectable URL column.

Also the stopgap for X bookmarks (`--source x`) until a real X importer exists.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterator, Sequence
from pathlib import Path

from backlog_brain.importers.base import ImportRecord, Skipped, parse_timestamp

_URL_RE = re.compile(r"""(?i)\b(?:https?://|www\.)[^\s<>"'`]+""")
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\(\s*(https?://[^)\s]+)\s*\)")
_TRAILING_PUNCT = ".,;:!?\"'"

URL_COLUMNS = ("url", "link", "href", "uri", "tweet url", "tweet_url", "tweet link", "tweet_link",
               "permalink")  # fmt: skip
TITLE_COLUMNS = ("title", "name")
TEXT_COLUMNS = ("text", "content", "full_text", "full text", "tweet text", "tweet_text", "body",
                "description")  # fmt: skip
NOTE_COLUMNS = ("note", "notes", "why", "why_saved", "comment")
SAVED_AT_COLUMNS = ("saved_at", "saved at", "bookmarked_at", "bookmarked at", "date_added",
                    "date added", "added_at", "added at", "added", "saved")  # fmt: skip


def parse_url_list(path: Path) -> Iterator[ImportRecord | Skipped]:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    suffix = path.suffix.lower()
    if suffix in (".csv", ".tsv"):
        yield from _parse_table(text, delimiter="\t" if suffix == ".tsv" else None)
    else:
        yield from _parse_lines(text)


def find_url(text: str) -> str | None:
    """First URL-looking substring, with trailing punctuation and unbalanced brackets removed."""
    match = _URL_RE.search(text)
    if not match:
        return None
    url = match.group(0)
    while url and (
        url[-1] in _TRAILING_PUNCT
        or (url[-1] == ")" and url.count("(") < url.count(")"))
        or (url[-1] == "]" and url.count("[") < url.count("]"))
    ):
        url = url[:-1]
    return url or None


def _parse_lines(text: str) -> Iterator[ImportRecord | Skipped]:
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        markdown = _MARKDOWN_LINK_RE.search(stripped)
        if markdown:
            yield ImportRecord(url=markdown.group(2), title=markdown.group(1).strip())
            continue
        url = find_url(stripped)
        if url is None:
            yield Skipped("no URL on line", stripped)
        else:
            yield ImportRecord(url=url)


def _parse_table(text: str, delimiter: str | None) -> Iterator[ImportRecord | Skipped]:
    if delimiter is None:  # the most frequent candidate on the first line (csv.Sniffer is flaky)
        first_line = text.split("\n", 1)[0]
        delimiter = max((",", ";", "\t"), key=first_line.count)
    rows = [row for row in csv.reader(io.StringIO(text), delimiter=delimiter) if any(row)]
    if not rows:
        return

    first = rows[0]
    has_header = not any(_looks_like_url(cell) for cell in first)
    header = [cell.strip().lower() for cell in first] if has_header else []
    url_col = _pick(header, URL_COLUMNS) if header else None
    if header and url_col is None:
        url_col = next((i for i, h in enumerate(header) if "url" in h or "link" in h), None)
    title_col = _pick(header, TITLE_COLUMNS)
    text_col = _pick(header, TEXT_COLUMNS)
    note_col = _pick(header, NOTE_COLUMNS)
    date_col = _pick(header, SAVED_AT_COLUMNS)

    for row in rows[1:] if has_header else rows:
        if url_col is not None:
            url = find_url(_cell(row, url_col) or "")
        else:  # no recognisable column: first URL-looking cell in the row
            url = next((u for u in (find_url(c) for c in row) if u), None)
        if url is None:
            yield Skipped("no URL in row", delimiter.join(row))
            continue
        yield ImportRecord(
            url=url,
            title=_cell(row, title_col),
            raw_content=_cell(row, text_col),
            note=_cell(row, note_col),
            saved_at=parse_timestamp(_cell(row, date_col)),
        )


def _looks_like_url(cell: str) -> bool:
    return bool(re.match(r"(?i)\s*(?:https?://|www\.)", cell))


def _pick(header: Sequence[str], candidates: Sequence[str]) -> int | None:
    for name in candidates:
        if name in header:
            return header.index(name)
    return None


def _cell(row: Sequence[str], index: int | None) -> str | None:
    if index is None or index >= len(row):
        return None
    value = row[index].strip()
    return value or None
