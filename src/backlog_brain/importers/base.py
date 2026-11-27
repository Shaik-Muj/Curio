"""Importer contract (docs/SPEC.md §7).

A *parser* is a pure function `path -> Iterator[ImportRecord | Skipped]` (no DB, no network).
`run_import()` feeds the records through `capture()`, the same write path as the API, inside the
caller's transaction, and writes one `import_run` event.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from backlog_brain.capture import IMPORT_JOB_PRIORITY, CaptureRequest, capture
from backlog_brain.events import EventType, record_event
from backlog_brain.models import Source
from backlog_brain.urls import InvalidURLError

_MAX_SKIP_EXAMPLES = 5


@dataclass(frozen=True, slots=True)
class ImportRecord:
    url: str
    title: str | None = None
    saved_at: datetime | None = None
    raw_content: str | None = None
    note: str | None = None
    meta: Mapping[str, Any] = field(default_factory=dict)
    source_updated_at: datetime | None = None  # see CaptureRequest.source_updated_at


@dataclass(frozen=True, slots=True)
class Skipped:
    """A row the parser could not turn into a record (counted, never fatal)."""

    reason: str
    raw: str = ""


@dataclass(slots=True)
class ImportReport:
    importer: str
    source: str
    path: str
    seen: int = 0
    created: int = 0
    existing: int = 0
    updated: int = 0
    skipped: int = 0
    skipped_examples: list[str] = field(default_factory=list)

    def counts(self) -> dict[str, int]:
        data = asdict(self)
        return {k: v for k, v in data.items() if isinstance(v, int)}

    def _skip(self, why: str) -> None:
        self.skipped += 1
        if len(self.skipped_examples) < _MAX_SKIP_EXAMPLES:
            self.skipped_examples.append(why)


def run_import(
    session: Session,
    *,
    importer: str,
    source: Source,
    path: str,
    records: Iterable[ImportRecord | Skipped],
    options: Mapping[str, Any] | None = None,
    refresh_from_source: bool = False,
) -> ImportReport:
    """Feed records through capture(). `refresh_from_source`: see capture() (SPEC D19)."""
    actor = f"import:{importer}"
    report = ImportReport(importer=importer, source=str(source), path=path)
    for record in records:
        report.seen += 1
        if isinstance(record, Skipped):
            report._skip(f"{record.reason}: {record.raw[:120]}" if record.raw else record.reason)
            continue
        try:
            result = capture(
                session,
                CaptureRequest(
                    url=record.url,
                    source=source,
                    title=record.title,
                    note=record.note,
                    saved_at=record.saved_at,
                    raw_content=record.raw_content,
                    meta=record.meta,
                    source_updated_at=record.source_updated_at,
                ),
                actor=actor,
                job_priority=IMPORT_JOB_PRIORITY,
                refresh_from_source=refresh_from_source,
            )
        except InvalidURLError as exc:
            report._skip(f"{exc}: {record.url[:120]}")
            continue
        if result.created:
            report.created += 1
        elif result.changed:
            report.updated += 1
        else:
            report.existing += 1

    record_event(
        session,
        EventType.IMPORT_RUN,
        actor=actor,
        payload={"importer": importer, "path": path, "options": dict(options or {}),
                 "counts": report.counts()},
    )  # fmt: skip
    return report


_UTC_SUFFIX_RE = re.compile(r"\s*(?:UTC|GMT|Z)$", re.IGNORECASE)


def parse_timestamp(value: str | None) -> datetime | None:
    """Lenient timestamp parsing for exports: ISO 8601, '... UTC', or Unix epoch (s/ms/µs).

    Naive values are taken as UTC. Returns None if the value can't be parsed.
    """
    if value is None:
        return None
    v = value.strip()
    if not v:
        return None
    if re.fullmatch(r"\d{9,17}(?:\.\d+)?", v):
        return epoch_to_datetime(float(v))
    try:
        dt = datetime.fromisoformat(_UTC_SUFFIX_RE.sub("+00:00", v))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def epoch_to_datetime(value: float) -> datetime | None:
    """Unix epoch in seconds, milliseconds or microseconds (guessed by magnitude)."""
    if value <= 0:
        return None
    if value > 1e14:
        value /= 1_000_000
    elif value > 1e11:
        value /= 1_000
    try:
        return datetime.fromtimestamp(value, UTC)
    except (OverflowError, OSError, ValueError):
        return None
