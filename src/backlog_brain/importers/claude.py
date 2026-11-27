"""Claude data export: `conversations.json` (or the `conversations-*.zip` it is delivered in).

Structure (inspected from a real export, 2026-11): a JSON list of conversations
`{uuid, name, summary, created_at, updated_at, account, chat_messages[]}`. Each message has
`{uuid, text, content[], sender: human|assistant, created_at, parent_message_uuid,
attachments[], files[]}`. `content` blocks are typed: text, thinking, tool_use, tool_result,
image, injected_prompt_block. Messages form a tree via parent_message_uuid (edits/retries
create branches); older exports have no `content` and no parent pointers.

Mapping (SPEC §7, decisions D18-D21):
* every conversation becomes one item (even empty ones), url = https://claude.ai/chat/{uuid}
* raw_content = the visible conversation only: user/assistant text; runs of tool calls are
  collapsed to one line ("[Claude used: Bash x2, Read x1]"); thinking, tool inputs/outputs and
  system-injected blocks are dropped; images and attachments become markers
* only the current branch is rendered (the conversation's current leaf, else the newest leaf)
* title = name, else a snippet of the first user message, else "Untitled chat (date)"
* saved_at = created_at; source_updated_at = updated_at (drives re-import refresh)
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from backlog_brain.importers.base import ImportRecord, Skipped, parse_timestamp

CHAT_URL = "https://claude.ai/chat/{uuid}"
TITLE_MAX = 80
_SENDER_LABELS = {"human": "User", "assistant": "Claude"}
_TOOL_BLOCKS = frozenset({"tool_use", "tool_result"})
_WS_RE = re.compile(r"\s+")


def parse_claude_conversations(path: Path) -> Iterator[ImportRecord | Skipped]:
    conversations = load_conversations(path)
    for conversation in conversations:
        if not isinstance(conversation, Mapping) or not conversation.get("uuid"):
            yield Skipped("conversation without uuid", str(conversation)[:80])
            continue
        yield conversation_to_record(conversation)


def load_conversations(path: Path) -> list[Any]:
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as archive:
            member = next(
                (n for n in archive.namelist() if n.rsplit("/", 1)[-1] == "conversations.json"),
                None,
            )
            if member is None:
                raise ValueError(f"{path.name}: no conversations.json inside the zip")
            data = json.load(io.TextIOWrapper(archive.open(member), encoding="utf-8"))
    else:
        with path.open(encoding="utf-8-sig") as f:
            data = json.load(f)
    if not isinstance(data, list):
        raise ValueError(f"{path.name}: not a Claude conversations export (expected a JSON list)")
    return data


def conversation_to_record(conversation: Mapping[str, Any]) -> ImportRecord:
    uuid = str(conversation["uuid"])
    messages = [m for m in conversation.get("chat_messages") or [] if isinstance(m, Mapping)]
    path, leaf_count = current_branch(messages, conversation.get("current_leaf_message_uuid"))
    created_at = parse_timestamp(conversation.get("created_at"))
    tools: Counter[str] = Counter()
    transcript = render_transcript(path, tools)
    return ImportRecord(
        url=CHAT_URL.format(uuid=uuid),
        title=_title(conversation, path, created_at),
        saved_at=created_at,
        raw_content=transcript or None,
        source_updated_at=parse_timestamp(conversation.get("updated_at")) or created_at,
        meta={
            "conversation_uuid": uuid,
            "messages": len(path),
            "branches": leaf_count,
            "tools": dict(tools),
            "updated_at": conversation.get("updated_at"),
        },
    )


def current_branch(
    messages: Sequence[Mapping[str, Any]], current_leaf: str | None = None
) -> tuple[list[Mapping[str, Any]], int]:
    """Messages on the current branch, root first, and the number of branches (leaves).

    Uses parent_message_uuid when every message has one; otherwise (older exports) falls back
    to the messages in created_at order.
    """
    if not messages:
        return [], 0
    by_uuid = {m.get("uuid"): m for m in messages}
    parents = [m.get("parent_message_uuid") for m in messages]
    if any(p is None for p in parents) or None in by_uuid:
        return sorted(messages, key=lambda m: m.get("created_at") or ""), 1

    has_children = {p for p in parents if p in by_uuid}
    leaves = [m for m in messages if m["uuid"] not in has_children]
    if current_leaf in by_uuid:
        leaf = by_uuid[current_leaf]
    else:
        leaf = max(leaves, key=lambda m: m.get("created_at") or "") if leaves else messages[-1]

    path: list[Mapping[str, Any]] = []
    seen: set[str] = set()
    node: Mapping[str, Any] | None = leaf
    while node is not None and node["uuid"] not in seen:  # `seen` guards against cycles
        seen.add(node["uuid"])
        path.append(node)
        node = by_uuid.get(node.get("parent_message_uuid"))
    path.reverse()
    return path, max(len(leaves), 1)


def render_transcript(messages: Sequence[Mapping[str, Any]], tools: Counter[str]) -> str:
    """Visible conversation as plain text. Adds every tool name used to `tools`."""
    parts = []
    for message in messages:
        lines = _render_message(message, tools)
        if lines:
            label = _SENDER_LABELS.get(str(message.get("sender")), str(message.get("sender")))
            parts.append(f"{label}:\n" + "\n".join(lines))
    return "\n\n".join(parts)


def _render_message(message: Mapping[str, Any], tools: Counter[str]) -> list[str]:
    lines: list[str] = []
    blocks = message.get("content")
    if not isinstance(blocks, list) or not blocks:  # older exports: plain text only
        text = str(message.get("text") or "").strip()
        if text:
            lines.append(text)
    else:
        run: Counter[str] = Counter()  # consecutive tool calls collapse into one line

        def flush() -> None:
            if run:
                used = ", ".join(f"{name} x{count}" for name, count in run.items())
                lines.append(f"[Claude used: {used}]")
                run.clear()

        for block in blocks:
            if not isinstance(block, Mapping):
                continue
            kind = block.get("type")
            if kind == "tool_use":
                name = _tool_name(block.get("name"))
                run[name] += 1
                tools[name] += 1
            elif kind in _TOOL_BLOCKS:
                continue  # tool_result: outputs are never stored (D19)
            elif kind == "text":
                text = str(block.get("text") or "").strip()
                if text:
                    flush()
                    lines.append(text)
            elif kind == "image":
                flush()
                lines.append("[image]")
            # thinking, injected_prompt_block and unknown block types are dropped
        flush()
    names = [
        str(a.get("file_name"))
        for a in message.get("attachments") or []
        if isinstance(a, Mapping) and a.get("file_name")
    ]
    if names:
        lines.append(f"[attached: {', '.join(names)}]")
    return lines


def _tool_name(name: Any) -> str:
    text = str(name or "").strip() or "tool"
    return text.rsplit("__", 1)[-1]  # "mcp__server__do_thing" -> "do_thing"


def _title(
    conversation: Mapping[str, Any], path: Sequence[Mapping[str, Any]], created_at: Any
) -> str:
    name = _WS_RE.sub(" ", str(conversation.get("name") or "")).strip()
    if name:
        return name
    for message in path:
        if message.get("sender") == "human":
            text = _first_text(message)
            if text:
                return _snippet(text, TITLE_MAX)
    day = created_at.date().isoformat() if created_at else "unknown date"
    return f"Untitled chat ({day})"


def _first_text(message: Mapping[str, Any]) -> str:
    blocks = message.get("content")
    if isinstance(blocks, list):
        for block in blocks:
            if isinstance(block, Mapping) and block.get("type") == "text" and block.get("text"):
                return str(block["text"])
    return str(message.get("text") or "")


def _snippet(text: str, limit: int) -> str:
    flat = _WS_RE.sub(" ", text).strip()
    if len(flat) <= limit:
        return flat
    cut = flat[: limit - 1]
    if " " in cut and not flat[len(cut)].isspace():  # don't end mid-word
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,.;:-") + "…"
