"""Fetchers against a fake web (httpx2.MockTransport). No network."""

from __future__ import annotations

import httpx2
import pytest
import youtube_transcript_api as yta

from backlog_brain.fetchers import (
    FetchBlockedError,
    Pacer,
    Snippet,
    TranscriptUnavailableError,
    YouTubeTranscriptSource,
)
from tests.fakes import ARTICLE_HTML, FakeTranscripts, FakeWeb, html, json_response

VIDEO = "https://youtube.com/watch?v=aaaaaaaaaa1"
TWEET = "https://x.com/i/status/1234567890"


def test_article_text_and_metadata() -> None:
    web = FakeWeb({"blog.example.org/posts/queues": html(ARTICLE_HTML)})
    result = web.fetchers().fetch(
        "https://blog.example.org/posts/queues", "https://blog.example.org/posts/queues", "chrome"
    )
    assert result.ok
    assert (result.fetcher, result.kind) == ("article", "article")
    assert result.text is not None
    assert "SKIP LOCKED" in result.text
    assert "Subscribe" not in result.text  # navigation boilerplate removed
    assert result.title == "Running job queues on Postgres"
    meta = result.meta()
    assert "text" not in meta
    assert meta["chars"] == len(result.text)


def test_article_follows_redirects_and_records_final_url() -> None:
    web = FakeWeb(
        {
            "t.co/abc": httpx2.Response(301, headers={"location": "https://blog.example.org/p"}),
            "blog.example.org/p": html(ARTICLE_HTML),
        }
    )
    result = web.fetchers().fetch("https://t.co/abc", "https://t.co/abc", "x")
    assert result.ok
    assert result.final_url == "https://blog.example.org/p"


def test_article_failures_degrade() -> None:
    def timeout(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectTimeout("timed out", request=request)

    web = FakeWeb(
        {
            "example.com/missing": html("gone", status=404),
            "example.com/paper.pdf": httpx2.Response(
                200, content=b"%PDF-1.7", headers={"content-type": "application/pdf"}
            ),
            "example.com/slow": timeout,
            "example.com/empty": html("<html><body><p>hi</p></body></html>"),
        }
    )
    fetchers = web.fetchers()
    cases = {
        "https://example.com/missing": "HTTP 404",
        "https://example.com/paper.pdf": "unsupported content type: application/pdf",
        "https://example.com/slow": "ConnectTimeout",
        "https://example.com/empty": "no readable text",
    }
    for url, expected in cases.items():
        result = fetchers.fetch(url, url, "manual")
        assert not result.ok, url
        assert result.error is not None
        assert expected in result.error, (url, result.error)


def test_youtube_transcript_title_and_duration_from_captions() -> None:
    web = FakeWeb(
        {
            "www.youtube.com/oembed": json_response(
                {"title": "A talk about queues", "author_name": "Some Channel"}
            )
        }
    )
    transcripts = FakeTranscripts(
        [Snippet("Hello and welcome.", 0.0, 2.5), Snippet("Today: queues.", 118.0, 7.0)]
    )
    result = web.fetchers(transcripts).fetch("https://youtu.be/aaaaaaaaaa1", VIDEO, "youtube")
    assert result.ok
    assert (result.kind, result.title, result.author) == (
        "video",
        "A talk about queues",
        "Some Channel",
    )
    assert result.text == "Hello and welcome. Today: queues."
    assert result.duration_seconds == 125
    assert result.extra["duration_from"] == "captions"
    assert not any("watch" in r.url.path for r in web.requests)  # page not needed


def test_youtube_without_captions_reads_length_from_watch_page() -> None:
    web = FakeWeb(
        {
            "www.youtube.com/oembed": json_response({"title": "Silent film", "author_name": "C"}),
            "www.youtube.com/watch": html('<script>var x = {"lengthSeconds":"754","a":1}</script>'),
        }
    )
    result = web.fetchers(FakeTranscripts(None)).fetch(VIDEO, VIDEO, "youtube")
    assert result.ok  # title alone is enough to make a card
    assert result.text is None
    assert result.duration_seconds == 754
    assert result.extra["duration_from"] == "watch_page"
    assert result.error is not None
    assert "transcript" in result.error


def test_x_post_via_fxtwitter() -> None:
    web = FakeWeb(
        {
            "api.fxtwitter.com/status/1234567890": json_response(
                {
                    "code": 200,
                    "tweet": {
                        "text": "Postgres is a fine job queue. Thread below.",
                        "author": {"name": "Alice", "screen_name": "alice"},
                        "quote": {"text": "Do you really need Redis?"},
                    },
                }
            )
        }
    )
    result = web.fetchers().fetch("https://twitter.com/alice/status/1234567890", TWEET, "x")
    assert result.ok
    assert result.author == "Alice (@alice)"
    assert result.text is not None
    assert result.text.startswith("Postgres is a fine job queue.")
    assert "[Quoted post] Do you really need Redis?" in result.text
    assert (
        result.title
        == "Postgres is a fine job queue. Thread below. [Quoted post] Do you really need…"
    )


def test_x_post_falls_back_to_oembed_then_degrades() -> None:
    blockquote = (
        '<blockquote class="twitter-tweet"><p lang="en">Hello &amp; welcome<br>to the thread</p>'
        '&mdash; Bob (@bob) <a href="https://twitter.com/bob/status/1">May 1, 2024</a>'
        "</blockquote>"
    )
    web = FakeWeb(
        {
            "api.fxtwitter.com/status/1234567890": json_response({"code": 403}, status=403),
            "publish.twitter.com/oembed": json_response({"html": blockquote, "author_name": "Bob"}),
        }
    )
    result = web.fetchers().fetch(TWEET, TWEET, "x")
    assert result.ok
    assert result.text == "Hello & welcome\nto the thread"
    assert result.extra["via"] == "oembed"

    blocked = FakeWeb().fetchers().fetch(TWEET, TWEET, "x")  # every endpoint 404s
    assert not blocked.ok
    assert blocked.error is not None
    assert "fxtwitter" in blocked.error


def test_claude_chats_are_never_fetched() -> None:
    web = FakeWeb()
    result = web.fetchers().fetch("https://claude.ai/chat/x", "https://claude.ai/chat/x", "claude")
    assert (result.ok, result.kind) == (True, "chat")
    assert web.requests == []


def test_downloads_are_size_capped() -> None:
    big = "<html><body>" + "<p>word </p>" * 50_000 + "</body></html>"
    web = FakeWeb({"example.com/big": html(big)})
    fetchers = web.fetchers()
    fetchers.max_bytes = 10_000
    result = fetchers.fetch("https://example.com/big", "https://example.com/big", "manual")
    assert result.extra.get("truncated_download") is True


def test_a_youtube_block_is_raised_not_turned_into_a_title_only_result() -> None:
    web = FakeWeb(
        {"www.youtube.com/oembed": json_response({"title": "A talk", "author_name": "C"})}
    )
    blocked = FakeTranscripts(error=FetchBlockedError("YouTube is refusing"))
    with pytest.raises(FetchBlockedError):
        web.fetchers(blocked).fetch(VIDEO, VIDEO, "youtube")
    assert not any(r.url.path == "/watch" for r in web.requests)  # no further requests


class _FailingApi:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def fetch(self, video_id: str, languages: tuple[str, ...]) -> None:
        raise self.error


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (yta.IpBlocked("v"), FetchBlockedError),
        (yta.RequestBlocked("v"), FetchBlockedError),
        (yta.YouTubeRequestFailed("v", Exception("429 Client Error")), FetchBlockedError),
        (yta.YouTubeRequestFailed("v", Exception("500 Server Error")), TranscriptUnavailableError),
        (yta.TranscriptsDisabled("v"), TranscriptUnavailableError),
        (yta.VideoUnavailable("v"), TranscriptUnavailableError),
    ],
)
def test_only_real_blocks_count_as_blocked(error: Exception, expected: type[Exception]) -> None:
    source = YouTubeTranscriptSource()
    source._api = _FailingApi(error)  # type: ignore[assignment]
    with pytest.raises(expected):
        source.fetch("aaaaaaaaaa1")


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def test_pacer_leaves_gaps_and_takes_long_breaks() -> None:
    clock = _Clock()
    pacer = Pacer(30, 3, 600, sleep=clock.sleep, clock=clock)
    announced: list[float] = []
    pacer.on_pause = announced.append
    for _ in range(7):
        pacer.wait()
    # none before the 1st; a long break after every 3 videos
    assert clock.slept == [30, 30, 600, 30, 30, 600]
    assert announced == [600, 600]  # only the long breaks are announced


def test_pacer_counts_time_already_spent_and_can_be_turned_off() -> None:
    clock = _Clock()
    pacer = Pacer(30, 0, 600, sleep=clock.sleep, clock=clock)
    pacer.wait()
    clock.now += 12  # writing the card took 12 s
    pacer.wait()
    clock.now += 45
    pacer.wait()
    assert clock.slept == [18]

    off = Pacer(0, 0, 0, sleep=clock.sleep, clock=clock)
    off.wait()
    off.wait()
    assert clock.slept == [18]


def test_only_youtube_is_paced() -> None:
    clock = _Clock()
    web = FakeWeb({"blog.example.org/p": html(ARTICLE_HTML)})
    fetchers = web.fetchers(FakeTranscripts([Snippet("hi", 0, 2)]))
    fetchers.youtube_pacer = Pacer(30, 10, 600, sleep=clock.sleep, clock=clock)
    for _ in range(3):
        fetchers.fetch("https://blog.example.org/p", "https://blog.example.org/p", "chrome")
    assert clock.slept == []
    fetchers.fetch(VIDEO, VIDEO, "youtube")
    fetchers.fetch(VIDEO, VIDEO, "youtube")
    assert clock.slept == [30]
