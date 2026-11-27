"""URL canonicalization (docs/SPEC.md §5). One case per rule; add a case for every new rule."""

from __future__ import annotations

import pytest

from backlog_brain.urls import InvalidURLError, canonicalize, is_http_url

VIDEO = "https://youtube.com/watch?v=dQw4w9WgXcQ"
TWEET = "https://x.com/i/status/1234567890123456789"
PAPER = "https://arxiv.org/abs/2401.01234"
POST = "https://reddit.com/comments/abc123"

CASES = [
    # --- general -------------------------------------------------------------------------
    ("https://example.com", "https://example.com/"),
    ("HTTP://Example.COM/Path/", "https://example.com/Path"),  # path case is preserved
    ("https://www.example.com/a/b/", "https://example.com/a/b"),
    ("https://example.com:443/x", "https://example.com/x"),
    ("http://example.com:80/x", "https://example.com/x"),
    ("https://example.com:8443/x", "https://example.com:8443/x"),
    ("https://user:secret@example.com/x", "https://example.com/x"),
    ("https://example.com/a//b/./c/../d", "https://example.com/a/b/d"),
    ("https://example.com/%7Euser/caf%c3%a9", "https://example.com/~user/caf%C3%A9"),
    ("https://example.com/café", "https://example.com/caf%C3%A9"),
    ("https://example.com/a b", "https://example.com/a%20b"),
    ("https://example.com/100%", "https://example.com/100%25"),
    ("https://EXAMPLE.com./x", "https://example.com/x"),
    ("https://bücher.example/x", "https://xn--bcher-kva.example/x"),
    ("  https://example.com/x  ", "https://example.com/x"),
    ("example.com/foo", "https://example.com/foo"),
    ("www.example.com/foo", "https://example.com/foo"),
    ("example.com:8080/foo", "https://example.com:8080/foo"),
    ("//example.com/foo", "https://example.com/foo"),
    ("https://www.com/", "https://www.com/"),  # "www." is only stripped from a real subdomain
    # --- query ---------------------------------------------------------------------------
    ("https://example.com/?b=2&a=1&utm_source=x&fbclid=y", "https://example.com/?a=1&b=2"),
    ("https://example.com/page?utm_medium=email&UTM_Campaign=Q", "https://example.com/page"),
    ("https://example.com/p?ref=hn&gclid=1&mc_cid=2&_hsenc=3&__hstc=4", "https://example.com/p"),
    ("https://example.com/search?q=a+b", "https://example.com/search?q=a%20b"),
    ("https://example.com/?tag=b&tag=a&x=1", "https://example.com/?tag=b&tag=a&x=1"),
    ("https://example.com/x?", "https://example.com/x"),
    ("https://example.com/x?flag", "https://example.com/x?flag="),
    ("https://news.ycombinator.com/item?id=123", "https://news.ycombinator.com/item?id=123"),
    ("https://example.com/next?url=/a/b", "https://example.com/next?url=/a/b"),
    # --- fragment ------------------------------------------------------------------------
    ("https://example.com/doc#section-2", "https://example.com/doc"),
    ("https://example.com/doc#:~:text=hello", "https://example.com/doc"),
    ("https://app.example.com/#/inbox/42", "https://app.example.com/#/inbox/42"),
    ("https://app.example.com/#!/page", "https://app.example.com/#!/page"),
    # --- redirect wrappers -------------------------------------------------------------------
    (
        "https://www.google.com/url?q=https://example.com/article?utm_source=google&sa=D",
        "https://example.com/article",
    ),
    (
        "https://www.google.co.uk/url?sa=t&url=https%3A%2F%2Fexample.com%2Fa%3Fref%3Dg&q=",
        "https://example.com/a",
    ),
    ("https://www.google.com/url?q=/search", "https://google.com/url?q=/search"),  # not http
    (
        "https://l.facebook.com/l.php?u=https%3A%2F%2Fexample.com%2Fx%3Ffbclid%3D123&h=AT0",
        "https://example.com/x",
    ),
    (
        "https://www.google.com/amp/s/www.example.com/news/story.amp",
        "https://example.com/news/story.amp",
    ),
    (
        "https://www.linkedin.com/safety/go?url=https%3A%2F%2Fexample.com%2Fpost&trk=flagship",
        "https://example.com/post",
    ),
    (
        "https://www.youtube.com/redirect?q=https%3A%2F%2Fexample.com%2Fpaper%3Futm_source%3Dyt",
        "https://example.com/paper",
    ),
    # --- YouTube -------------------------------------------------------------------------
    ("https://youtu.be/dQw4w9WgXcQ?si=abc", VIDEO),
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ&t=42s&list=PLx&index=3&pp=ygU", VIDEO),
    ("https://m.youtube.com/watch?feature=share&v=dQw4w9WgXcQ", VIDEO),
    ("https://music.youtube.com/watch?v=dQw4w9WgXcQ&si=x", VIDEO),
    ("https://www.youtube.com/shorts/dQw4w9WgXcQ", VIDEO),
    ("https://www.youtube.com/embed/dQw4w9WgXcQ?start=10", VIDEO),
    ("https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ", VIDEO),
    ("https://www.youtube.com/live/dQw4w9WgXcQ?si=x", VIDEO),
    ("youtube.com/watch?v=dQw4w9WgXcQ", VIDEO),
    (
        "https://www.youtube.com/playlist?list=PLabc123&si=xyz",
        "https://youtube.com/playlist?list=PLabc123",
    ),
    ("https://www.youtube.com/@SomeChannel/videos", "https://youtube.com/@somechannel"),
    ("https://www.youtube.com/@SomeChannel", "https://youtube.com/@somechannel"),
    (
        "https://www.youtube.com/channel/UCabcDEF123/featured",
        "https://youtube.com/channel/UCabcDEF123",  # channel ids are case-sensitive
    ),
    (
        "https://www.youtube.com/embed/videoseries?list=PLabc",
        "https://youtube.com/embed/videoseries?list=PLabc",
    ),
    # --- X / Twitter ---------------------------------------------------------------------
    ("https://twitter.com/SomeUser/status/1234567890123456789?s=20&t=abc", TWEET),
    ("https://x.com/someuser/status/1234567890123456789/photo/1", TWEET),
    ("https://mobile.twitter.com/SomeUser/status/1234567890123456789", TWEET),
    ("https://x.com/i/web/status/1234567890123456789", TWEET),
    ("https://x.com/i/status/1234567890123456789", TWEET),
    ("https://fxtwitter.com/u/status/1234567890123456789", TWEET),
    ("https://twitter.com/SomeUser/statuses/1234567890123456789", TWEET),
    ("https://twitter.com/SomeUser", "https://x.com/someuser"),
    ("https://x.com/SomeUser/with_replies?s=09", "https://x.com/someuser/with_replies"),
    (
        "https://x.com/search?q=AI%20agents&src=typed_query",
        "https://x.com/search?q=AI%20agents",
    ),
    ("https://t.co/AbCdEf123", "https://t.co/AbCdEf123"),  # resolving needs the network
    # --- arXiv ---------------------------------------------------------------------------
    ("https://arxiv.org/abs/2401.01234v3", PAPER),
    ("http://arxiv.org/pdf/2401.01234v2.pdf", PAPER),
    ("https://arxiv.org/pdf/2401.01234", PAPER),
    ("https://www.arxiv.org/html/2401.01234v1", PAPER),
    ("https://export.arxiv.org/abs/hep-th/9901001v2", "https://arxiv.org/abs/hep-th/9901001"),
    ("https://arxiv.org/abs/math.GT/0309136", "https://arxiv.org/abs/math.GT/0309136"),
    ("https://arxiv.org/list/cs.AI/recent", "https://arxiv.org/list/cs.AI/recent"),
    # --- GitHub --------------------------------------------------------------------------
    ("https://github.com/Astral-SH/UV.git", "https://github.com/astral-sh/uv"),
    ("https://github.com/owner/repo/", "https://github.com/owner/repo"),
    (
        "https://github.com/Owner/Repo/tree/Main/src?ref=readme",  # `ref` is kept on GitHub
        "https://github.com/owner/repo/tree/Main/src?ref=readme",
    ),
    # --- Reddit --------------------------------------------------------------------------
    (
        "https://old.reddit.com/r/Python/comments/abc123/some_title/?share_id=x&utm_source=share",
        POST,
    ),
    ("https://www.reddit.com/r/python/comments/abc123/", POST),
    ("https://redd.it/abc123", POST),
    ("https://www.reddit.com/r/Python/", "https://reddit.com/r/python"),
    (
        "https://www.reddit.com/r/Python/comments/abc123/some_title/def456/?context=3",
        "https://reddit.com/r/python/comments/abc123/some_title/def456?context=3",
    ),
    # --- other sites ---------------------------------------------------------------------
    (
        "https://en.m.wikipedia.org/wiki/Python_(programming_language)",
        "https://en.wikipedia.org/wiki/Python_(programming_language)",
    ),
    (
        "https://medium.com/@author/title-abc123?source=rss----",
        "https://medium.com/@author/title-abc123",
    ),
    (
        "https://someone.substack.com/p/post-title?r=abc&utm_campaign=post&showWelcome=true",
        "https://someone.substack.com/p/post-title",
    ),
    (
        "https://www.linkedin.com/posts/someone_activity-123?utm_source=share&trk=public_post",
        "https://linkedin.com/posts/someone_activity-123",
    ),
    (
        "https://open.spotify.com/episode/4abcDEF?si=123abc",
        "https://open.spotify.com/episode/4abcDEF",
    ),
    (
        "https://www.amazon.com/Some-Book-Title/dp/0123456789/ref=sr_1_1?keywords=x&qid=1",
        "https://amazon.com/dp/0123456789",
    ),
    (
        "https://smile.amazon.co.uk/gp/product/B000000001?psc=1",
        "https://amazon.co.uk/dp/B000000001",
    ),
    (
        "https://claude.ai/chat/2f6e4b1a-1234-4cde-9abc-0123456789ab",
        "https://claude.ai/chat/2f6e4b1a-1234-4cde-9abc-0123456789ab",
    ),
]


@pytest.mark.parametrize(("raw", "expected"), CASES)
def test_canonicalize(raw: str, expected: str) -> None:
    assert canonicalize(raw) == expected


@pytest.mark.parametrize("expected", sorted({expected for _, expected in CASES}))
def test_canonicalize_is_idempotent(expected: str) -> None:
    assert canonicalize(expected) == expected


@pytest.mark.parametrize(
    "variants",
    [
        [
            "https://youtu.be/dQw4w9WgXcQ",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ&feature=youtu.be",
            "https://m.youtube.com/shorts/dQw4w9WgXcQ?si=1",
        ],
        [
            "https://twitter.com/A/status/42",
            "https://x.com/a/status/42?s=46&t=xyz",
            "https://vxtwitter.com/someone_else/status/42/video/1",
        ],
        [
            "http://www.example.com/post/?utm_source=a#comments",
            "https://example.com/post",
            "example.com/post/",
        ],
    ],
)
def test_variants_share_one_canonical_url(variants: list[str]) -> None:
    assert len({canonicalize(v) for v in variants}) == 1


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "not a url",
        "just-words",
        "javascript:alert(1)",
        "chrome://settings/",
        "file:///C:/notes.txt",
        "mailto:someone@example.com",
        "ftp://example.com/file",
        "data:text/html,hello",
        "https://",
        "http://:80/",
        "https://example.com:99999/",
    ],
)
def test_invalid_urls_are_rejected(raw: str) -> None:
    with pytest.raises(InvalidURLError):
        canonicalize(raw)
    assert not is_http_url(raw)


def test_redirect_loops_are_bounded() -> None:
    url = "https://example.com/end"
    for _ in range(10):  # each layer wraps the previous URL in a Google redirect
        url = "https://www.google.com/url?q=" + url.replace("%", "%25").replace("&", "%26")
    with pytest.raises(InvalidURLError, match="nested redirect"):
        canonicalize(url)
