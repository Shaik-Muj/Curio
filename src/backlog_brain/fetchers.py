"""Content fetchers for enrichment (SPEC §12). Only the worker calls these; capture never does.

Every fetcher degrades gracefully: on any failure it returns a FetchResult with ok=False plus
whatever it did learn (often a title), and the pipeline carries on with URL + title. The one
exception is FetchBlockedError: YouTube is refusing this connection, so every further video would
fail the same way. The worker then stops and keeps the videos waiting (D33).

* articles: GET the page, extract readable text with trafilatura
* YouTube:  oEmbed for title/channel, youtube-transcript-api for the transcript; duration from
            the last caption's end time, else `lengthSeconds` on the public watch page (D26)
* X posts:  api.fxtwitter.com, then publish.twitter.com oEmbed
* Claude chats: nothing to fetch; the imported transcript is the content

Links that point at this computer or a private network are refused (D44, SPEC §14 #8): every
request, including each redirect, is checked first (`refuse_private_addresses`).
"""

from __future__ import annotations

import html as html_lib
import ipaddress
import re
import socket
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any, Protocol
from urllib.parse import parse_qs, urlsplit

import httpx2
import trafilatura

USER_AGENT = "Mozilla/5.0 (compatible; kipple/0.1; personal read-later library)"
MIN_ARTICLE_CHARS = 50
MAX_AUTHOR_CHARS = 80
_TWEET_PATH_RE = re.compile(r"^/i/status/(\d+)$")
_LENGTH_SECONDS_RE = re.compile(r'"lengthSeconds"\s*:\s*"(\d+)"')
_TEXT_TYPES = ("text/html", "application/xhtml+xml", "text/plain")


@dataclass(slots=True)
class FetchResult:
    ok: bool
    fetcher: str  # article | youtube | x | chat
    kind: str  # article | video | post | chat
    text: str | None = None
    title: str | None = None
    author: str | None = None
    duration_seconds: int | None = None
    final_url: str | None = None
    error: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def meta(self) -> dict[str, Any]:
        """What goes into items.content_meta (never the text itself)."""
        data: dict[str, Any] = {
            "fetcher": self.fetcher,
            "kind": self.kind,
            "ok": self.ok,
            "fetched_at": datetime.now(UTC).isoformat(),
        }
        for key in ("author", "duration_seconds", "final_url", "error"):
            value = getattr(self, key)
            if value is not None:
                data[key] = value
        if self.text is not None:
            data["chars"] = len(self.text)
        return data | self.extra


@dataclass(frozen=True, slots=True)
class Snippet:
    text: str
    start: float
    duration: float


class TranscriptUnavailableError(Exception):
    """This one video has no usable captions (disabled, private, deleted...)."""


class FetchBlockedError(Exception):
    """The site is refusing this connection for now: stop and try again later."""


class PrivateAddressError(httpx2.RequestError):
    """The link points at this computer or a private network, so the worker won't open it."""


def _resolve(host: str) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return []  # the request itself will then fail with an ordinary network error
    return [str(info[4][0]) for info in infos]


def refuse_private_addresses(
    resolve: Callable[[str], list[str]] = _resolve,
) -> Callable[[httpx2.Request], None]:
    """A request hook that refuses hosts on this computer or a private network.

    httpx2 calls request hooks before every request it sends, redirects included. A host that
    resolves to any non-public address is refused. Known limit: the address is looked up again
    when connecting, so a host that changes its answer in between (DNS rebinding) gets through.
    """

    def check(request: httpx2.Request) -> None:
        host = request.url.host
        try:
            addresses = [ipaddress.ip_address(host)]
        except ValueError:
            addresses = [ipaddress.ip_address(a.split("%")[0]) for a in resolve(host)]
        if any(not address.is_global for address in addresses):
            raise PrivateAddressError(
                f"refused: {host} is on this computer or a private network", request=request
            )

    return check


class Pacer:
    """Spaces requests out: at least `gap` seconds apart, and `pause` after every `every`."""

    def __init__(
        self,
        gap: float,
        every: int,
        pause: float,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.gap = gap
        self.every = every
        self.pause = pause
        self.on_pause: Callable[[float], None] | None = None  # told about the long pauses
        self._sleep = sleep
        self._clock = clock
        self._count = 0
        self._last: float | None = None

    def wait(self) -> None:
        if self._last is not None:
            long_pause = self.every > 0 and self._count % self.every == 0
            remaining = (self.pause if long_pause else self.gap) - (self._clock() - self._last)
            if remaining > 0:
                if long_pause and self.on_pause:
                    self.on_pause(remaining)
                self._sleep(remaining)
        self._count += 1
        self._last = self._clock()


class TranscriptSource(Protocol):
    def fetch(self, video_id: str) -> Sequence[Snippet]: ...


class YouTubeTranscriptSource:
    """youtube-transcript-api: English if available, else the first transcript offered."""

    def __init__(self) -> None:
        from youtube_transcript_api import YouTubeTranscriptApi

        self._api = YouTubeTranscriptApi()

    def fetch(self, video_id: str) -> Sequence[Snippet]:
        from youtube_transcript_api import (
            NoTranscriptFound,
            RequestBlocked,
            YouTubeRequestFailed,
            YouTubeTranscriptApiException,
        )

        try:
            try:
                fetched = self._api.fetch(video_id, languages=("en", "en-US", "en-GB"))
            except NoTranscriptFound:
                first = next(iter(self._api.list(video_id)), None)
                if first is None:
                    raise TranscriptUnavailableError("no transcripts") from None
                fetched = first.fetch()
        except YouTubeTranscriptApiException as exc:
            # IpBlocked is a RequestBlocked; a plain HTTP 429 means the same thing.
            too_many = isinstance(exc, YouTubeRequestFailed) and "429" in exc.reason
            if too_many or isinstance(exc, RequestBlocked):
                raise FetchBlockedError(
                    f"YouTube is refusing caption downloads for now ({type(exc).__name__})"
                ) from exc
            raise TranscriptUnavailableError(type(exc).__name__) from exc
        return [Snippet(s.text, float(s.start), float(s.duration)) for s in fetched]


class Fetchers:
    def __init__(
        self,
        http: httpx2.Client,
        transcripts: TranscriptSource | None = None,
        max_bytes: int = 5_000_000,
        youtube_pacer: Pacer | None = None,
    ) -> None:
        self.http = http
        self.transcripts = transcripts
        self.max_bytes = max_bytes
        self.youtube_pacer = youtube_pacer

    @classmethod
    def create(cls, timeout: float, max_bytes: int, youtube_pacer: Pacer | None = None) -> Fetchers:
        client = httpx2.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
            event_hooks={"request": [refuse_private_addresses()]},
        )
        try:
            transcripts: TranscriptSource | None = YouTubeTranscriptSource()
        except ImportError:  # pragma: no cover - dependency is declared
            transcripts = None
        return cls(client, transcripts, max_bytes, youtube_pacer)

    def close(self) -> None:
        self.http.close()

    # ------------------------------------------------------------------ dispatch

    def fetch(self, url: str, canonical_url: str, source: str) -> FetchResult:
        if source == "claude":
            return FetchResult(ok=True, fetcher="chat", kind="chat")
        parts = urlsplit(canonical_url)
        if parts.netloc == "youtube.com" and parts.path == "/watch":
            video_id = parse_qs(parts.query).get("v", [""])[0]
            if video_id:
                return self.fetch_youtube(video_id)
        if parts.netloc == "x.com":
            match = _TWEET_PATH_RE.match(parts.path)
            if match:
                return self.fetch_x(match.group(1))
        return self.fetch_article(url)

    # ------------------------------------------------------------------ articles

    def fetch_article(self, url: str) -> FetchResult:
        result = FetchResult(ok=False, fetcher="article", kind="article")
        try:
            status, content_type, body, final_url, cut = self._get(url)
        except httpx2.HTTPError as exc:
            result.error = f"{type(exc).__name__}: {exc}"[:300]
            return result
        result.final_url = final_url if final_url != url else None
        if status >= 400:
            result.error = f"HTTP {status}"
            return result
        if not content_type.startswith(_TEXT_TYPES):
            result.error = f"unsupported content type: {content_type or 'unknown'}"
            return result
        if cut:
            result.extra["truncated_download"] = True
        if content_type.startswith("text/plain"):
            result.text = body.strip() or None
        else:
            result.text = trafilatura.extract(
                body, url=final_url, include_comments=False, include_tables=True, favor_recall=True
            )
            metadata = trafilatura.extract_metadata(body, default_url=final_url)
            if metadata is not None:
                result.title = metadata.title or None
                author = (metadata.author or "").strip()
                # Extractors sometimes pick up a navigation box as the "author"; drop those.
                result.author = author if 0 < len(author) <= MAX_AUTHOR_CHARS else None
                if metadata.sitename:
                    result.extra["site"] = metadata.sitename
        if result.text is not None and len(result.text.strip()) < MIN_ARTICLE_CHARS:
            result.text = None  # a stray word or two is not an article
        result.ok = bool(result.text)
        if not result.ok:
            result.error = "no readable text on the page"
        return result

    # ------------------------------------------------------------------ YouTube

    def fetch_youtube(self, video_id: str) -> FetchResult:
        if self.youtube_pacer is not None:
            self.youtube_pacer.wait()
        watch_url = f"https://www.youtube.com/watch?v={video_id}"
        result = FetchResult(ok=False, fetcher="youtube", kind="video")
        errors: list[str] = []

        oembed = self._get_json(
            "https://www.youtube.com/oembed", {"url": watch_url, "format": "json"}
        )
        if isinstance(oembed, dict):
            result.title = oembed.get("title") or None
            result.author = oembed.get("author_name") or None
        else:
            errors.append(f"oembed: {oembed}")

        if self.transcripts is not None:
            try:
                snippets = self.transcripts.fetch(video_id)
                result.text = " ".join(s.text.strip() for s in snippets if s.text.strip()) or None
                if snippets:
                    end = max(s.start + s.duration for s in snippets)
                    result.duration_seconds = round(end)
                    result.extra["duration_from"] = "captions"
            except TranscriptUnavailableError as exc:
                errors.append(f"transcript: {exc}")

        if result.duration_seconds is None:
            try:
                status, _, body, _, _ = self._get(watch_url)
                match = _LENGTH_SECONDS_RE.search(body) if status < 400 else None
                if match:
                    result.duration_seconds = int(match.group(1))
                    result.extra["duration_from"] = "watch_page"
            except httpx2.HTTPError as exc:
                errors.append(f"watch page: {type(exc).__name__}")

        result.ok = bool(result.text or result.title)
        if errors:
            result.error = "; ".join(errors)[:300]
        return result

    # ------------------------------------------------------------------ X

    def fetch_x(self, tweet_id: str) -> FetchResult:
        result = FetchResult(ok=False, fetcher="x", kind="post")
        errors: list[str] = []

        data = self._get_json(f"https://api.fxtwitter.com/status/{tweet_id}")
        tweet = data.get("tweet") if isinstance(data, dict) else None
        if isinstance(tweet, dict) and tweet.get("text"):
            text = str(tweet["text"]).strip()
            quote = tweet.get("quote")
            if isinstance(quote, dict) and quote.get("text"):
                text += f"\n\n[Quoted post] {quote['text']}"
            author = tweet.get("author") or {}
            result.text = text
            result.author = _x_author(author.get("name"), author.get("screen_name"))
            result.extra["via"] = "fxtwitter"
        else:
            errors.append(f"fxtwitter: {data if not isinstance(data, dict) else 'no tweet'}")
            oembed = self._get_json(
                "https://publish.twitter.com/oembed",
                {"url": f"https://twitter.com/i/status/{tweet_id}", "omit_script": "true"},
            )
            if isinstance(oembed, dict) and oembed.get("html"):
                result.text = _blockquote_text(str(oembed["html"])) or None
                result.author = oembed.get("author_name") or None
                result.extra["via"] = "oembed"
            else:
                errors.append(f"oembed: {oembed}")

        if result.text:
            result.title = _snippet(result.text, 80)
        result.ok = bool(result.text)
        if errors and not result.ok:
            result.error = "; ".join(errors)[:300]
        return result

    # ------------------------------------------------------------------ HTTP helpers

    def _get(self, url: str, params: dict[str, str] | None = None):
        """GET with a size cap. Returns (status, content_type, text, final_url, truncated)."""
        with self.http.stream("GET", url, params=params) as response:
            chunks: list[bytes] = []
            size = 0
            truncated = False
            for chunk in response.iter_bytes():
                chunks.append(chunk)
                size += len(chunk)
                if size >= self.max_bytes:
                    truncated = True
                    break
            raw = b"".join(chunks)[: self.max_bytes]
            encoding = response.encoding or "utf-8"
            content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
            text = raw.decode(encoding, errors="replace")
            return response.status_code, content_type, text, str(response.url), truncated

    def _get_json(self, url: str, params: dict[str, str] | None = None) -> dict[str, Any] | str:
        """Parsed JSON object, or a short error string."""
        try:
            response = self.http.get(url, params=params)
        except httpx2.HTTPError as exc:
            return type(exc).__name__
        if response.status_code >= 400:
            return f"HTTP {response.status_code}"
        try:
            data = response.json()
        except ValueError:
            return "invalid JSON"
        return data if isinstance(data, dict) else "unexpected JSON"


class _TextCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._in_p = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "p":
            self._in_p += 1
        elif tag == "br" and self._in_p:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "p" and self._in_p:
            self._in_p -= 1
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_p:
            self.parts.append(data)


def _blockquote_text(markup: str) -> str:
    """Tweet text from an oEmbed blockquote (the <p> part, without the author/date line)."""
    collector = _TextCollector()
    collector.feed(markup)
    text = "".join(collector.parts).strip()
    return html_lib.unescape(text)


def _x_author(name: Any, handle: Any) -> str | None:
    if name and handle:
        return f"{name} (@{handle})"
    return str(name or handle) if (name or handle) else None


def _snippet(text: str, limit: int) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1].rsplit(" ", 1)[0] + "…"
