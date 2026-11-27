"""Google Takeout YouTube playlist CSV (e.g. Watch Later).

Two layouts exist in the wild:

* legacy (`Watch later.csv`): a playlist metadata block
  (`Playlist Id,Channel Id,Time Created,Time Updated,Title,Description,Visibility` + one row),
  a blank line, then `Video Id,Time Added` rows (`2021-03-04 05:06:07 UTC`).
* current (`Watch later-videos.csv`): just `Video ID,Playlist Video Creation Timestamp` rows
  (ISO 8601); playlist metadata lives in a separate playlists.csv.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Iterator
from pathlib import Path

from backlog_brain.importers.base import ImportRecord, Skipped, parse_timestamp

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_FILENAME_SUFFIX_RE = re.compile(r"[-_ ]*videos$", re.IGNORECASE)


def parse_takeout_playlist(path: Path) -> Iterator[ImportRecord | Skipped]:
    rows = list(csv.reader(io.StringIO(path.read_text(encoding="utf-8-sig"))))
    header_index = next(
        (i for i, row in enumerate(rows) if row and _norm(row[0]) == "video id"), None
    )
    if header_index is None:
        raise ValueError(f"{path.name}: not a YouTube Takeout playlist CSV (no 'Video ID' header)")

    header = [_norm(cell) for cell in rows[header_index]]
    time_col = next(
        (i for i, h in enumerate(header) if i > 0 and ("time" in h or "added" in h)), None
    )
    playlist = _playlist_name(rows[:header_index], path)

    for row in rows[header_index + 1 :]:
        if not row or not row[0].strip():
            continue
        video_id = row[0].strip()
        if not _VIDEO_ID_RE.match(video_id):
            yield Skipped("not a YouTube video id", video_id)
            continue
        added = row[time_col] if time_col is not None and len(row) > time_col else None
        yield ImportRecord(
            url=f"https://www.youtube.com/watch?v={video_id}",
            saved_at=parse_timestamp(added),
            meta={"playlist": playlist, "video_id": video_id},
        )


def _playlist_name(metadata_rows: list[list[str]], path: Path) -> str:
    """Title from the legacy metadata block, else derived from the file name."""
    for i, row in enumerate(metadata_rows[:-1]):
        header = [_norm(cell) for cell in row]
        if "title" in header and "playlist id" in header:
            values = metadata_rows[i + 1]
            index = header.index("title")
            if index < len(values) and values[index].strip():
                return values[index].strip()
    return _FILENAME_SUFFIX_RE.sub("", path.stem).strip() or path.stem


def _norm(cell: str) -> str:
    return cell.strip().lower()
