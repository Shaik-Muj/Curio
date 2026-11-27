"""URL canonicalization: the dedupe key for items and entities (docs/SPEC.md §5).

`canonicalize()` is pure (no network I/O) and idempotent: canonicalize(canonicalize(u)) ==
canonicalize(u). The output is a *key*, not necessarily the nicest link to show; the original
URL is always stored separately.
"""

from __future__ import annotations

import contextlib
import re
import string
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, quote, urlsplit, urlunsplit


class InvalidURLError(ValueError):
    """The input is not a usable http(s) URL."""


# --------------------------------------------------------------------------- tables

# Query parameters dropped on every host (compared lowercase).
_TRACKING_PARAMS = frozenset(
    {
        "fbclid", "gclid", "gclsrc", "dclid", "gbraid", "wbraid", "msclkid", "yclid", "twclid",
        "ttclid", "li_fat_id", "igshid", "igsh", "mkt_tok", "_ga", "_gl", "srsltid", "spm", "scm",
        "ref_src", "ref_url", "ref", "cmpid", "ncid", "s_cid", "sc_cid", "rb_clickid",
        "_branch_match_id", "_branch_referrer", "wickedid", "soc_src", "soc_trk",
    }
)  # fmt: skip
_TRACKING_PREFIXES = ("utm_", "mc_", "pk_", "mtm_", "hsa_", "_hs", "__hs", "oly_", "vero_")
# Hosts where a generic tracking name is meaningful and must be kept.
_KEEP_ON_HOST = {"ref": frozenset({"github.com", "gitlab.com"})}
_LINKEDIN_TRACKING = frozenset(
    {
        "trk", "trackingid", "lipi", "lici", "refid", "midtoken", "midsig", "trkemail", "eid",
        "otptoken", "original_referer", "rcm",
    }
)  # fmt: skip

# Host-specific tracking params: (host predicate, params).
_HOST_TRACKING: list[tuple[Callable[[str], bool], frozenset[str]]] = [
    (lambda h: h == "x.com", frozenset({"s", "t", "src", "cn"})),
    (lambda h: h == "medium.com" or h.endswith(".medium.com"), frozenset({"source"})),
    (
        lambda h: h.endswith(".substack.com"),
        frozenset({"r", "s", "showwelcome", "triedredirect"}),
    ),
    (
        lambda h: h == "linkedin.com" or h.endswith(".linkedin.com"),
        _LINKEDIN_TRACKING,
    ),
    (lambda h: h == "spotify.com" or h.endswith(".spotify.com"), frozenset({"si"})),
    (lambda h: h == "reddit.com", frozenset({"share_id", "rdt", "ref_source"})),
]

_HOST_ALIASES = {
    "m.youtube.com": "youtube.com",
    "music.youtube.com": "youtube.com",
    "youtube-nocookie.com": "youtube.com",
    "twitter.com": "x.com",
    "mobile.twitter.com": "x.com",
    "m.twitter.com": "x.com",
    "mobile.x.com": "x.com",
    "fxtwitter.com": "x.com",
    "vxtwitter.com": "x.com",
    "fixupx.com": "x.com",
    "fixvx.com": "x.com",
    "nitter.net": "x.com",
    "old.reddit.com": "reddit.com",
    "new.reddit.com": "reddit.com",
    "np.reddit.com": "reddit.com",
    "m.reddit.com": "reddit.com",
    "i.reddit.com": "reddit.com",
    "amp.reddit.com": "reddit.com",
    "m.facebook.com": "facebook.com",
    "mbasic.facebook.com": "facebook.com",
    "export.arxiv.org": "arxiv.org",
}
_WIKI_MOBILE_RE = re.compile(
    r"^([a-z0-9-]+)\.m\.(wikipedia|wiktionary|wikibooks|wikiquote|wikivoyage|wikinews|"
    r"wikisource|wikiversity)\.org$"
)
_GOOGLE_HOST_RE = re.compile(r"^google(?:\.[a-z]{2,3}){1,2}$")
_AMAZON_HOST_RE = re.compile(r"^(?:smile\.)?(amazon(?:\.[a-z]{2,3}){1,2})$")

_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YT_VIDEO_PREFIXES = frozenset({"shorts", "embed", "v", "live", "e"})
_YT_CHANNEL_TABS = frozenset(
    {"featured", "videos", "shorts", "streams", "playlists", "community", "about", "podcasts",
     "releases", "store"}
)  # fmt: skip
_X_STATUS_SEGMENTS = frozenset({"status", "statuses"})
_ARXIV_ID_RE = re.compile(r"^(?P<id>\d{4}\.\d{4,5}|[a-zA-Z][a-zA-Z.-]*/\d{7})(?:v\d+)?$")
_AMAZON_ASIN_RE = re.compile(
    r"/(?:dp|gp/product|gp/aw/d|exec/obidos/ASIN)/([A-Z0-9]{10})(?:[/?]|$)"
)

# "example.com/x", "www.x.com", "example.com:8080/y" (no scheme, but clearly a domain)
_DOMAINISH_RE = re.compile(r"^[^\s/:?#@]+\.[^\s/:?#@]+(?::\d+)?(?:[/?#]|$)")
_UNRESERVED = frozenset(string.ascii_letters + string.digits + "-._~")
_PCT_RE = re.compile(r"%([0-9A-Fa-f]{2})")
_STRAY_PCT_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_PATH_SAFE = "/:@!$&'()*+,;="
_QUERY_SAFE = "/:@!$'()*,;"
_MAX_UNWRAP_DEPTH = 5


# --------------------------------------------------------------------------- model


@dataclass
class _Url:
    host: str
    port: int | None
    path: str  # percent-normalized, dot segments resolved, starts with "/"
    query: list[tuple[str, str]] = field(default_factory=list)
    fragment: str = ""

    @property
    def segments(self) -> list[str]:
        return [s for s in self.path.split("/") if s]

    def set_segments(self, segments: list[str]) -> None:
        self.path = "/" + "/".join(segments)

    def first(self, key: str) -> str | None:
        return next((v for k, v in self.query if k == key), None)


# --------------------------------------------------------------------------- public API


def canonicalize(url: str) -> str:
    """Return the canonical form of `url`, or raise InvalidURLError."""
    return _canonicalize(url, depth=0)


def is_http_url(value: str) -> bool:
    try:
        canonicalize(value)
    except InvalidURLError:
        return False
    return True


# --------------------------------------------------------------------------- pipeline


def _canonicalize(raw: str, depth: int) -> str:
    if not isinstance(raw, str):
        raise InvalidURLError(f"expected a string, got {type(raw).__name__}")
    s = raw.strip()
    if not s:
        raise InvalidURLError("empty URL")
    if s.startswith("//"):
        s = "https:" + s
    elif _DOMAINISH_RE.match(s):
        s = "https://" + s

    try:
        parts = urlsplit(s)
        port = parts.port
    except ValueError as exc:
        raise InvalidURLError(f"malformed URL: {exc}") from exc

    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise InvalidURLError(f"unsupported scheme {scheme or '(none)'!r}")
    host = _normalize_host(parts.hostname or "")
    if not host:
        raise InvalidURLError("URL has no host")
    if port in (80, 443):
        port = None

    host = _HOST_ALIASES.get(host, host)
    host = _WIKI_MOBILE_RE.sub(r"\1.\2.org", host)

    raw_query = parse_qsl(parts.query, keep_blank_values=True)
    target = _unwrap_redirect(host, parts.path, raw_query)
    if target is not None:
        if depth >= _MAX_UNWRAP_DEPTH:
            raise InvalidURLError("too many nested redirect wrappers")
        return _canonicalize(target, depth + 1)

    u = _Url(
        host=host,
        port=port,
        path=_clean_path(_normalize_pct(parts.path, _PATH_SAFE)),
        query=[(k, v) for k, v in raw_query if not _is_tracking(host, k)],
        fragment=_keep_fragment(parts.fragment),
    )
    for matches, rule in _SITE_RULES:
        if matches(u.host):
            rule(u)
            break
    return _render(u)


def _normalize_host(hostname: str) -> str:
    host = hostname.strip().rstrip(".").lower()
    # Unusual hosts (empty or over-long labels) stay as plain lowercase.
    with contextlib.suppress(UnicodeError):
        host = host.encode("idna").decode("ascii")
    if host.startswith("www.") and "." in host[4:]:
        host = host[4:]
    return host


def _normalize_pct(value: str, safe: str) -> str:
    """Percent-encode what must be encoded; decode unreserved escapes; uppercase the rest."""
    value = _STRAY_PCT_RE.sub("%25", value)
    value = quote(value, safe=safe + "%")

    def fix(match: re.Match[str]) -> str:
        char = chr(int(match.group(1), 16))
        return char if char in _UNRESERVED else "%" + match.group(1).upper()

    return _PCT_RE.sub(fix, value)


def _clean_path(path: str) -> str:
    """Resolve '.'/'..', collapse empty segments (so no '//' and no trailing slash)."""
    segments: list[str] = []
    for segment in path.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            if segments:
                segments.pop()
            continue
        segments.append(segment)
    return "/" + "/".join(segments)


def _is_tracking(host: str, key: str) -> bool:
    k = key.lower()
    if k in _KEEP_ON_HOST and host in _KEEP_ON_HOST[k]:
        return False
    if k in _TRACKING_PARAMS or k.startswith(_TRACKING_PREFIXES):
        return True
    return any(matches(host) and k in params for matches, params in _HOST_TRACKING)


def _keep_fragment(fragment: str) -> str:
    # SPA routes ("#/inbox", "#!/page") identify content; everything else is navigation.
    if fragment.startswith(("/", "!")):
        return _normalize_pct(fragment, _PATH_SAFE + "?!")
    return ""


def _unwrap_redirect(host: str, path: str, query: list[tuple[str, str]]) -> str | None:
    def param(*names: str) -> str | None:
        return next((v for k, v in query if k in names and v), None)

    target: str | None = None
    if _GOOGLE_HOST_RE.match(host):
        if path == "/url":
            target = param("q", "url")
        elif path.startswith("/amp/s/"):
            target = "https://" + path[len("/amp/s/") :]
    elif host in ("l.facebook.com", "lm.facebook.com") and path == "/l.php":
        target = param("u")
    elif host == "youtube.com" and path == "/redirect":
        target = param("q")
    elif host == "linkedin.com" and path == "/safety/go":
        target = param("url")
    if target and re.match(r"(?i)^https?://", target):
        return target
    return None


def _render(u: _Url) -> str:
    host = f"[{u.host}]" if ":" in u.host else u.host
    netloc = host if u.port is None else f"{host}:{u.port}"
    ordered = sorted(u.query, key=lambda kv: kv[0])  # stable: repeated keys keep their order
    query = "&".join(
        f"{quote(k, safe=_QUERY_SAFE)}={quote(v, safe=_QUERY_SAFE)}" for k, v in ordered
    )
    return urlunsplit(("https", netloc, u.path, query, u.fragment))


# --------------------------------------------------------------------------- site rules


def _youtube(u: _Url) -> None:
    segs = u.segments
    if u.host == "youtu.be":
        u.host = "youtube.com"
        if segs and _YT_ID_RE.match(segs[0]):
            _youtube_watch(u, segs[0])
        return
    if segs == ["watch"]:
        video = u.first("v")
        if video:
            _youtube_watch(u, video)
        return
    if (
        len(segs) >= 2
        and segs[0] in _YT_VIDEO_PREFIXES
        and _YT_ID_RE.match(segs[1])
        and segs[1] != "videoseries"
    ):
        _youtube_watch(u, segs[1])
        return
    if segs == ["playlist"]:
        playlist = u.first("list")
        u.query = [("list", playlist)] if playlist else []
        return
    if segs and segs[0].startswith("@"):
        handle = segs[0].lower()
        if len(segs) == 1 or segs[1] in _YT_CHANNEL_TABS:
            u.set_segments([handle])
            u.query = []
        else:
            u.set_segments([handle, *segs[1:]])
        return
    if (
        len(segs) >= 2
        and segs[0] in ("channel", "c", "user")
        and (len(segs) == 2 or segs[2] in _YT_CHANNEL_TABS)
    ):
        u.set_segments(segs[:2])
        u.query = []


def _youtube_watch(u: _Url, video_id: str) -> None:
    u.path = "/watch"
    u.query = [("v", video_id)]
    u.fragment = ""


def _x(u: _Url) -> None:
    segs = u.segments
    tweet_id = None
    if len(segs) >= 3 and segs[1] in _X_STATUS_SEGMENTS and segs[2].isdigit():
        tweet_id = segs[2]  # /{user}/status/{id}[/photo/1...]  (also /i/status/{id})
    elif len(segs) >= 4 and segs[:3] == ["i", "web", "status"] and segs[3].isdigit():
        tweet_id = segs[3]
    if tweet_id:
        u.path = f"/i/status/{tweet_id}"
        u.query = []
        u.fragment = ""
        return
    if segs and segs[0] != "i":
        u.set_segments([segs[0].lower(), *segs[1:]])  # handles are case-insensitive


def _arxiv(u: _Url) -> None:
    segs = u.segments
    if len(segs) < 2 or segs[0] not in ("abs", "pdf", "html", "format"):
        return
    rest = "/".join(segs[1:])
    rest = rest.removesuffix(".pdf")
    match = _ARXIV_ID_RE.match(rest)
    if match:
        u.path = f"/abs/{match.group('id')}"
        u.query = []
        u.fragment = ""


def _github(u: _Url) -> None:
    segs = u.segments
    if not segs:
        return
    segs[0] = segs[0].lower()
    if len(segs) >= 2:
        segs[1] = segs[1].lower().removesuffix(".git")
    u.set_segments(segs)


def _reddit(u: _Url) -> None:
    segs = u.segments
    if u.host == "redd.it":
        u.host = "reddit.com"
        if len(segs) == 1:
            u.path, u.query, u.fragment = f"/comments/{segs[0].lower()}", [], ""
        return
    if len(segs) >= 2 and segs[0] == "r":
        segs[1] = segs[1].lower()
    # /r/{sub}/comments/{id}[/{slug}]  or  /comments/{id}[/{slug}]  (no comment id) -> post key
    if len(segs) in (4, 5) and segs[0] == "r" and segs[2] == "comments":
        segs = ["comments", segs[3].lower()]
    elif len(segs) in (2, 3) and segs[0] == "comments":
        segs = ["comments", segs[1].lower()]
    if segs[:1] == ["comments"] and len(segs) == 2:
        u.query = []
        u.fragment = ""
    u.set_segments(segs)


def _amazon(u: _Url) -> None:
    match = _AMAZON_HOST_RE.match(u.host)
    if match:
        u.host = match.group(1)
    asin = _AMAZON_ASIN_RE.search(u.path)
    if asin:
        u.path = f"/dp/{asin.group(1)}"
        u.query = []
        u.fragment = ""


_SITE_RULES: list[tuple[Callable[[str], bool], Callable[[_Url], None]]] = [
    (lambda h: h in ("youtube.com", "youtu.be"), _youtube),
    (lambda h: h == "x.com", _x),
    (lambda h: h == "arxiv.org", _arxiv),
    (lambda h: h == "github.com", _github),
    (lambda h: h in ("reddit.com", "redd.it"), _reddit),
    (lambda h: bool(_AMAZON_HOST_RE.match(h)), _amazon),
]
