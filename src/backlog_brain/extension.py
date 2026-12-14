"""Saves from the "Save to Kipple" Chrome extension (Phase 6, D46, D47).

The extension sends what the user is looking at: the link, the tab's title, their own note and,
on a claude.ai chat, the chat itself as claude.ai's page loads it. This module decides what kind
of save that is and builds the capture request, so the rules live here (tested) and not in the
extension's JavaScript.

Kinds come from the canonical link, so the same video saved from the extension and from Watch
Later is one item: a YouTube video is `youtube`, an X post `x`, a claude.ai chat `claude`, and
any other web page `chrome` (shown as a bookmark). A chat is read with the Claude importer's own
code, so it looks exactly like a chat from a data export, and a newer copy of it replaces an
older one (D19); when the chat could not be read, the text that was on the screen is kept.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from backlog_brain.capture import CaptureRequest
from backlog_brain.importers.claude import conversation_to_record
from backlog_brain.models import Source
from backlog_brain.urls import canonicalize

ACTOR = "extension"
VIA = "extension"
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
CLAUDE_CHAT_RE = re.compile(rf"^https://claude\.ai/chat/({_UUID})$")
YOUTUBE_VIDEO_RE = re.compile(r"^https://youtube\.com/watch\?v=[\w-]+$")
X_POST_RE = re.compile(r"^https://x\.com/i/status/\d+$")
# What each site adds to its tab titles. "(3) " in front is YouTube's unread-notification count.
_TITLE_SUFFIXES = {Source.YOUTUBE: " - YouTube", Source.X: " / X", Source.CLAUDE: " - Claude"}
_COUNT_PREFIX = re.compile(r"^\(\d+\+?\)\s+")
_WS = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class ExtensionSave:
    url: str
    title: str | None = None
    note: str | None = None  # the user's own words: becomes why_saved
    saved_at: datetime | None = None  # when the button was pressed (a save may wait offline)
    chat: Mapping[str, Any] | None = None  # a claude.ai conversation, as its page loads it
    page_text: str | None = None  # a chat's text from the screen, when it couldn't be read


def classify(canonical: str) -> Source:
    """What kind of save a canonical link is."""
    if CLAUDE_CHAT_RE.match(canonical):
        return Source.CLAUDE
    if YOUTUBE_VIDEO_RE.match(canonical):
        return Source.YOUTUBE
    if X_POST_RE.match(canonical):
        return Source.X
    return Source.CHROME


def clean_title(title: str | None, source: Source) -> str | None:
    """The tab's title without what the site adds to it ("(3) ... - YouTube")."""
    if title is None:
        return None
    text = _WS.sub(" ", title).strip()
    suffix = _TITLE_SUFFIXES.get(source)
    if suffix:
        text = _COUNT_PREFIX.sub("", text)
        if text.endswith(suffix) and len(text) > len(suffix):
            text = text[: -len(suffix)].rstrip()
    return text or None


def build_request(
    save: ExtensionSave, *, now: datetime | None = None
) -> tuple[CaptureRequest, bool]:
    """The capture request for this save, and whether to refresh a saved chat (D19).

    Raises InvalidURLError for anything that isn't a web link (a chrome:// page, say).
    """
    now = now or datetime.now(UTC)
    canonical = canonicalize(save.url)
    source = classify(canonical)
    saved_at = min(save.saved_at, now) if save.saved_at else now
    meta: dict[str, Any] = {"via": VIA}

    if source == Source.CLAUDE:
        chat_id = CLAUDE_CHAT_RE.match(canonical)
        assert chat_id is not None
        chat = save.chat
        if isinstance(chat, Mapping) and str(chat.get("uuid") or "") == chat_id.group(1):
            record = conversation_to_record(chat)
            return (
                CaptureRequest(
                    url=record.url,
                    source=source,
                    title=record.title,
                    note=save.note,
                    saved_at=saved_at,
                    raw_content=record.raw_content,
                    meta={**record.meta, **meta, "read_from": "claude.ai"},
                    source_updated_at=record.source_updated_at,
                ),
                True,
            )
        if save.page_text and save.page_text.strip():
            meta["read_from"] = "screen"  # may miss messages claude.ai hadn't drawn
        return (
            CaptureRequest(
                url=save.url,
                source=source,
                title=clean_title(save.title, source),
                note=save.note,
                saved_at=saved_at,
                raw_content=save.page_text if meta.get("read_from") else None,
                meta=meta,
            ),
            False,
        )

    # Other pages: the worker reads them later, as with every other save.
    return (
        CaptureRequest(
            url=save.url,
            source=source,
            title=clean_title(save.title, source),
            note=save.note,
            saved_at=saved_at,
            meta=meta,
        ),
        False,
    )
