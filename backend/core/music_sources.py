"""Music sources: lossless add-ons the user chooses, asked in the user's order.

The SpotiFLAC relay openMemo used to depend on is gone for good (its hosts stopped
resolving, and upstream rewrote itself as Flacora, which ships no relay at all).
One hard-coded third-party endpoint was always going to end like that. So the
lossless half of the music feature now speaks an open protocol instead, and
openMemo itself ships no source:

    you paste an add-on URL in Settings → openMemo reads its manifest.json
    → per track: GET search?q=<title artist>  → strict identity match
    → GET stream/<id>                          → direct FLAC URL
    → read the first 42 bytes                  → FLAC STREAMINFO, duration check
    → download to <id>.flac.part, rename when whole

The protocol is BitChord's documented HTTP add-on contract
(github.com/kushagrasinghx/BitChord, GPL-3.0), the same one OpenTune and its
community add-ons use. The parsing, tier negotiation, identity rules and FLAC
header check are adapted from OpenTune's `core/data/addons` and
`core/data/lossless` (github.com/justshivv/Opentune, GPL-3.0, compatible with
openMemo's AGPL-3.0 under section 13 of both). No add-on code is ever run here:
only JSON is read, and only audio bytes are written.

What it refuses, on purpose:
  * a search result that is not the same recording: title, credited artists and
    a duration within three seconds must all agree, and an instrumental, karaoke
    or remix only wins when you asked for one;
  * anything that is not native FLAC whose header says the same length;
  * encrypted or segmented (HLS/DASH) audio, which cannot be kept as one file;
  * a source whose manifest says `allowDownloads: false`;
  * a media URL that is not HTTPS, or that points at a private address.

Failures are reported in fixed words. An add-on's reply can carry signed URLs and
the configured URL can carry a token, so neither ever reaches a log line or the
error shown on a memo.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import re
import secrets
import socket
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlunparse

import httpx

log = logging.getLogger("openmemo.music")
# httpx logs every request URL at INFO, and an add-on URL can carry its owner's
# token in the query. Nothing turns that logger on today; this keeps it so.
logging.getLogger("httpx").setLevel(logging.WARNING)

# An honest name. Add-ons see who is asking; nothing here poses as another client.
USER_AGENT = "openMemo (BitChord-compatible add-on client)"

_JSON_LIMIT = 2 * 1024 * 1024
_FLAC_HEADER_BYTES = 42  # "fLaC" + the STREAMINFO block, which always comes first
_MAX_DOWNLOAD_BYTES = 4 * 1024 * 1024 * 1024
_MAX_REDIRECTS = 5
_MAX_SOURCES = 20
_CANDIDATES_PER_SOURCE = 3

_MANIFEST_TTL_S = 600
_SEARCH_TTL_S = 600
_STREAM_TTL_S = 300
_RATE_LIMIT_MIN_S = 30
# Per source, for search + stream + header together. A slow source is not
# waited on past this; the others still answer.
_SOURCE_BUDGET_S = 30.0
_REQUEST_TIMEOUT = httpx.Timeout(15.0, connect=10.0)
# Whole-body deadlines. The per-read timeout alone lets a server that drips one
# byte every few seconds hold a memo in "processing" for ever.
_JSON_DEADLINE_S = 30.0
_DOWNLOAD_DEADLINE_S = 30 * 60.0

DURATION_TOLERANCE_MS = 3_000

_AUDIO_CODECS = {"flac", "alac", "wav", "pcm", "aac", "mp3", "opus"}
_LOSSLESS_CODECS = {"flac", "alac", "pcm", "wav"}


class SourceError(Exception):
    """A source could not provide this track. The message is fixed text, safe to show."""


class SourceHTTPError(SourceError):
    def __init__(self, status: int, retry_after: float | None = None):
        super().__init__(f"HTTP {status}")
        self.status = status
        self.retry_after = retry_after


# --------------------------------------------------------------------------- #
#  URLs
# --------------------------------------------------------------------------- #
def _is_loopback(host: str) -> bool:
    return host in ("localhost", "::1") or bool(re.fullmatch(r"127(\.\d{1,3}){3}", host))


def _is_private_literal(host: str) -> bool:
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return False


# Names that only mean something on your own network. Under Docker,
# `host.docker.internal` is how the container reaches an add-on on the host.
_LOCAL_SUFFIXES = (".local", ".lan", ".internal", ".home.arpa")


def _is_local_name(host: str) -> bool:
    return host == "host.docker.internal" or host.endswith(_LOCAL_SUFFIXES)


_BAD_URL = (
    "Enter an HTTPS add-on URL with no username, password or #fragment "
    "(plain http only for one on this machine or your own network)."
)


def check_source_url(raw: str) -> str:
    """Validate an add-on URL the user typed. Returns it stripped.

    HTTPS, with no username, password or fragment. Plain http is allowed only for
    an add-on on this machine or your own network (a private address, or a name
    like `nas.local` or `host.docker.internal`), where the traffic never crosses
    the internet.
    """
    url = (raw or "").strip()
    if any(ord(ch) < 33 or ord(ch) == 127 for ch in url):
        raise SourceError(_BAD_URL)
    try:
        p = urlparse(url)
        host = (p.hostname or "").lower()
        p.port  # noqa: B018 - raises ValueError on a malformed port
    except ValueError as e:  # "Invalid IPv6 URL", a non-numeric port
        raise SourceError(_BAD_URL) from e
    ok_scheme = p.scheme == "https" or (
        p.scheme == "http" and (_is_loopback(host) or _is_private_literal(host) or _is_local_name(host))
    )
    if not ok_scheme or not host or p.username or p.password or p.fragment:
        raise SourceError(_BAD_URL)
    return url


def normalize_base(raw: str) -> str:
    """The add-on's root: `…/manifest.json` and a trailing slash both drop to `…/`.

    Query parameters stay: a private add-on keeps its token there, and every
    request has to carry it.
    """
    p = urlparse(check_source_url(raw))
    segments = [s for s in p.path.split("/") if s]
    if segments and segments[-1].lower().endswith(".json"):
        segments.pop()
    path = "/" + "/".join(segments) + ("/" if segments else "")
    return urlunparse((p.scheme, p.netloc, path, "", p.query, ""))


def endpoint(base: str, segments: list[str], params: dict[str, str] | None = None,
             defaults: dict[str, str] | None = None) -> str:
    """`base` + path segments, with the query built in three layers.

    The manifest's defaults go under the user's own URL parameters, so a token
    the user pasted is never overwritten by a manifest's empty default, and a
    repeated parameter keeps every value. Only `params` (the request itself:
    `q`, `quality`) override the URL.
    """
    p = urlparse(base)
    path = p.path.rstrip("/") + "/" + "/".join(quote(s, safe="") for s in segments)
    params = params or {}
    own = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k not in params]
    own_keys = {k for k, _ in own}
    under = [(k, v) for k, v in (defaults or {}).items() if k not in own_keys and k not in params]
    return urlunparse((p.scheme, p.netloc, path, "", urlencode([*own, *under, *params.items()]), ""))


def _resolves_public(host: str) -> bool:
    """Every address the host resolves to is a public one."""
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    addresses = {info[4][0] for info in infos}
    try:
        return bool(addresses) and all(ipaddress.ip_address(a.split("%")[0]).is_global for a in addresses)
    except ValueError:
        return False


# Swappable in tests, which have no DNS for their made-up hosts.
resolves_public: Callable[[str], bool] = _resolves_public


def origin(url: str) -> str | None:
    """`scheme://host:port`, with the default port filled in, or None if malformed."""
    try:
        p = urlparse(url)
        port = p.port or {"https": 443, "http": 80}.get(p.scheme)
    except ValueError:
        return None
    host = (p.hostname or "").lower()
    return f"{p.scheme}://{host}:{port}" if host and port else None


def _allowed_hop(url: str, base_origin: str | None) -> bool:
    """May a request go to `url`? HTTPS to a public host, or the add-on's own origin.

    "Own origin" means the same scheme, host and port the user typed. A plain
    http add-on on your network may redirect within itself, but not to another
    port on that host, and an https one may not step down to http.
    """
    try:
        p = urlparse(url)
        host = (p.hostname or "").lower()
    except ValueError:
        return False
    if not host or p.username or p.password:
        return False
    if base_origin and origin(url) == base_origin:
        return True
    return p.scheme == "https" and resolves_public(host)


# --------------------------------------------------------------------------- #
#  HTTP: validated redirects, bounded bodies
# --------------------------------------------------------------------------- #
def _retry_after(resp: httpx.Response) -> float | None:
    raw = (resp.headers.get("Retry-After") or "").strip()
    return float(raw) if raw.isdigit() else None


def _open(client: httpx.Client, url: str, *, base_origin: str | None, headers: dict | None = None) -> httpx.Response:
    """Send a streamed GET, following at most five redirects, each one checked."""
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json, */*", **(headers or {})}
    current = url
    for _ in range(_MAX_REDIRECTS + 1):
        if not _allowed_hop(current, base_origin):
            raise SourceError("refused an address that is not a public HTTPS host")
        resp = client.send(client.build_request("GET", current, headers=hdrs), stream=True, follow_redirects=False)
        if resp.is_redirect:
            location = resp.headers.get("Location") or ""
            resp.close()
            current = str(httpx.URL(current).join(location))
            continue
        if resp.status_code == 429:
            retry = _retry_after(resp)
            resp.close()
            raise SourceHTTPError(429, retry)
        if resp.status_code >= 400:
            status = resp.status_code
            resp.close()
            raise SourceHTTPError(status)
        return resp
    raise SourceError("too many redirects")


def _read_bounded(resp: httpx.Response, limit: int, *, prefix: bool = False,
                  deadline_s: float = _JSON_DEADLINE_S) -> bytes:
    """Up to `limit` bytes. Over the limit is an error unless only a prefix was wanted."""
    buf = bytearray()
    deadline = time.monotonic() + deadline_s
    try:
        for chunk in resp.iter_bytes(64 * 1024):
            buf.extend(chunk)
            if len(buf) > limit:
                if prefix:
                    return bytes(buf[:limit])
                raise SourceError("the response was too large")
            if time.monotonic() > deadline:
                raise SourceError("the reply took too long")
    finally:
        resp.close()
    return bytes(buf)


def _get_text(client: httpx.Client, url: str, base_origin: str | None) -> str:
    return _read_bounded(_open(client, url, base_origin=base_origin), _JSON_LIMIT).decode("utf-8", "replace")


def _get_prefix(client: httpx.Client, url: str, size: int) -> bytes:
    resp = _open(client, url, base_origin=None, headers={"Range": f"bytes=0-{size - 1}", "Accept": "*/*"})
    return _read_bounded(resp, size, prefix=True)


def _loads(text: str):
    """json.loads, with absurd nesting treated like any other bad reply."""
    try:
        return json.loads(text)
    except (ValueError, RecursionError) as e:
        raise ValueError("invalid JSON") from e


# --------------------------------------------------------------------------- #
#  Protocol
# --------------------------------------------------------------------------- #
@dataclass
class Manifest:
    id: str
    name: str
    version: str = ""
    downloads: bool = True
    defaults: dict[str, str] = field(default_factory=dict)
    qualities: list[str] = field(default_factory=list)

    def quality(self, tier: str) -> dict[str, str]:
        """The request's own quality parameter; `defaults` go under the URL's."""
        return {"quality": match_tier(tier, self.qualities)}


@dataclass
class Candidate:
    id: str
    title: str
    artist: str
    album: str | None
    duration_ms: int
    stream_url: str | None = None
    format: str = ""
    # Qobuz and Tidal keep "Remastered 2009" or "Live" apart from the title. An
    # add-on that passes it on has it here; it is part of the recording's name.
    version: str = ""

    @property
    def full_title(self) -> str:
        return f"{self.title} ({self.version})" if self.version else self.title


@dataclass
class Stream:
    url: str
    codec: str
    transport: str | None = None  # "hls" | "dash" | None (a plain file)

    @property
    def lossless(self) -> bool:
        return self.codec in _LOSSLESS_CODECS


def _text(obj: dict, key: str) -> str:
    value = obj.get(key)
    return "" if value is None else str(value)


def _flag(value) -> bool | None:
    text = str(value).lower() if value is not None else ""
    return True if text in ("true", "1") else False if text in ("false", "0") else None


def parse_manifest(text: str) -> Manifest:
    try:
        root = _loads(text)
    except ValueError as e:
        raise SourceError("this URL did not return an add-on manifest") from e
    if not isinstance(root, dict):
        raise SourceError("this URL did not return an add-on manifest")
    mid = _text(root, "id").strip()[:200]
    if not mid:
        raise SourceError("this URL did not return an add-on manifest")
    resources = root.get("resources")
    if isinstance(resources, list) and resources and not any(str(r).lower() == "search" for r in resources):
        raise SourceError("this add-on does not support searching for music")
    defaults: dict[str, str] = {}
    qualities: list[str] = []
    settings = root.get("settings")
    for setting in (settings if isinstance(settings, list) else [])[:32]:
        if not isinstance(setting, dict):
            continue
        key = _text(setting, "key")[:80]
        if not key:
            continue
        value = setting.get("default")
        if isinstance(value, (str, int, float, bool)):
            defaults[key] = str(value).lower() if isinstance(value, bool) else str(value)[:500]
        options = setting.get("options")
        if key == "quality" and isinstance(options, list):
            for option in options[:32]:
                if isinstance(option, dict) and isinstance(option.get("value"), (str, int, float)):
                    qualities.append(str(option["value"]))
    return Manifest(
        id=mid,
        name=(_text(root, "name").strip() or mid)[:120],
        version=_text(root, "version")[:40],
        downloads=_flag(root.get("allowDownloads")) is not False,
        defaults=defaults,
        qualities=qualities,
    )


def match_tier(tier: str, options: list[str]) -> str:
    """BitChord's tier negotiation: the exact option, else a semantic match."""
    for option in options:
        if option.lower() == tier.lower():
            return option
    if tier.upper() == "HI_RES_LOSSLESS":
        for option in options:
            if any(w in option.lower() for w in ("hi_res", "hi-res", "hires", "master", "max", "best")):
                return option
        return match_tier("LOSSLESS", options)
    words = (
        ("lossless", "flac", "hi_res", "hi-res", "hires", "master")
        if tier.upper() == "LOSSLESS" else ("high", "320", "256")
    )
    for option in options:
        if any(w in option.lower() for w in words):
            return option
    return options[0] if options else tier


def parse_search(text: str) -> list[Candidate]:
    try:
        root = _loads(text)
    except ValueError as e:
        raise SourceError("the add-on returned an invalid search response") from e
    tracks = root.get("tracks") if isinstance(root, dict) else None
    if not isinstance(tracks, list):
        raise SourceError("the add-on returned an invalid search response")
    out: list[Candidate] = []
    for t in tracks[:100]:
        if not isinstance(t, dict):
            continue
        tid, title = _text(t, "id"), _text(t, "title")
        if not tid or len(tid) > 1000 or not title:
            continue
        try:
            seconds = float(t.get("duration") or 0)
        except (TypeError, ValueError):
            seconds = 0.0
        if not (0 <= seconds <= 86_400):
            seconds = 0.0
        artist = _text(t, "artist")
        if not artist and isinstance(t.get("artists"), list):
            artist = ", ".join(str(a.get("name") if isinstance(a, dict) else a) for a in t["artists"] if a)
        out.append(Candidate(
            id=tid,
            title=title[:500],
            artist=artist[:500],
            album=_text(t, "album") or None,
            duration_ms=int(seconds * 1000),
            stream_url=_text(t, "streamURL") or None,
            format=_text(t, "format"),
            version=_text(t, "version").strip()[:200],
        ))
    return out


def _normalized_codec(value: str) -> str:
    v = value.strip().lower().split(";")[0].strip()
    v = v.removeprefix("audio/").removeprefix("x-")
    return "mp3" if v == "mpeg" else v


def _codec_hint(r: dict, address: str) -> str:
    """The codec a stream claims. A quality label is only a hint; the header check decides."""
    explicit = _normalized_codec(_text(r, "codec") or _text(r, "fileCodec"))
    if explicit:
        return explicit
    for key in ("container", "format", "mimeType"):
        value = _normalized_codec(_text(r, key))
        if value in _AUDIO_CODECS:
            return value
    ext = urlparse(address).path.rsplit("/", 1)[-1].rpartition(".")[2].lower()
    if ext in _AUDIO_CODECS:
        return ext
    for key in ("quality", "streamQuality", "audioQuality", "format"):
        label = _text(r, key).strip().lower().replace("_", " ").replace("-", " ")
        if re.match(r"^(?:hi res\s+)?(?:flac|lossless)\b", label):
            return "flac"
        if re.match(r"^alac\b", label):
            return "alac"
    return ""


def parse_stream(text: str) -> Stream:
    try:
        r = _loads(text)
    except ValueError as e:
        raise SourceError("the add-on returned an invalid stream response") from e
    if not isinstance(r, dict) or _text(r, "error"):
        raise SourceError("this source could not resolve the recording")
    encrypted = r.get("encrypted")
    if encrypted is not None and str(encrypted).lower() not in ("false", "none", "", "0"):
        raise SourceError("encrypted audio is not supported")
    address = _text(r, "url")
    p = urlparse(address)
    if p.scheme != "https" or not p.hostname or p.username or p.password:
        raise SourceError("missing or invalid HTTPS audio URL")
    codec = _codec_hint(r, address)
    if codec not in _AUDIO_CODECS:
        raise SourceError("missing or unsupported audio codec")
    kind = (_text(r, "manifest") or _text(r, "mediaType") or _text(r, "format")).lower()
    path = p.path.lower()
    if kind in ("hls", "m3u8", "application/x-mpegurl", "application/vnd.apple.mpegurl") or path.endswith(".m3u8"):
        transport = "hls"
    elif kind in ("dash", "mpd", "application/dash+xml") or path.endswith(".mpd"):
        transport = "dash"
    else:
        transport = None
    return Stream(url=address, codec=codec, transport=transport)


# --------------------------------------------------------------------------- #
#  Identity: is this the same recording?
# --------------------------------------------------------------------------- #
def _folds(base: str) -> bool:
    """Whether an accent on this letter is decoration: Latin, Greek and Cyrillic.

    "GIVĒON" and "Giveon" are the same credit, and catalogues disagree about
    accents all the time. A Japanese voicing mark is not decoration (か and が
    are different words), so scripts outside these keep their marks.
    """
    return ord(base) < 0x0250 or 0x0370 <= ord(base) <= 0x04FF


def key(text: str | None) -> str:
    """Comparable form: accents folded, NFKC, lowercase, anything but letters/marks/digits → one space."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    kept: list[str] = []
    for ch in decomposed:
        if unicodedata.category(ch) == "Mn" and kept and _folds(kept[-1]):
            continue
        kept.append(ch)
    t = unicodedata.normalize("NFKC", "".join(kept)).lower()
    t = "".join(ch if (unicodedata.category(ch)[0] in "LMN") else " " for ch in t)
    return " ".join(t.split())


_VERSION_RE = re.compile(
    r"\b(instrumentals?|karaoke|backing track|minus one|without vocals|no vocals|music only|"
    r"acapella|a cappella|lofi|lo fi|slowed|reverb|sped up|8d|nightcore|remix(?:es)?|unplugged)\b|伴奏"
)
# Words that, in an album's name alone, still say every track on it is another
# version. "MTV Unplugged" or a remix album can hold the real recording; an
# album called "Instrumentals" cannot.
_STRONG_VERSIONS = {"instrumental", "karaoke", "backingtrack", "minusone", "withoutvocal", "novocal",
                    "musiconly", "acapella", "acappella", "伴奏"}
_ARTIST_SPLIT = re.compile(r"\s*(?:,|&|;|•)\s*|\s+(?:feat\.?|ft\.?|featuring|with|x)\s+", re.IGNORECASE)
# "(feat. X)", "[with Y]" and a trailing "feat. Z". The guests are in the
# artist credit already, and catalogues disagree about putting them in the title.
_FEAT_RE = re.compile(
    r"\s*[(\[]\s*(?:feat\.?|ft\.?|featuring|with)\s+[^)\]]*[)\]]|\s+(?:feat\.?|ft\.?|featuring)\s+.*$",
    re.IGNORECASE,
)
# A remaster is the same recording; "Here Comes The Sun - Remastered 2009" and
# a catalogue's plain "Here Comes The Sun" are one song.
_REMASTER = r"(?:\d{4}\s+)?(?:digital(?:ly)?\s+)?remaster(?:ed)?(?:\s+\d{4})?(?:\s+version)?"
_REMASTER_RE = re.compile(rf"\s*[(\[]\s*{_REMASTER}\s*[)\]]|\s+[-–]\s+{_REMASTER}\s*$", re.IGNORECASE)


def base_title(title: str | None) -> str:
    """The song's name without guests or a remaster note. Anything else stays."""
    t = _REMASTER_RE.sub("", title or "")
    return _FEAT_RE.sub("", t).strip() or (title or "").strip()


def titles_match(want: str, got: str) -> bool:
    return bool(key(base_title(want))) and key(base_title(want)) == key(base_title(got))


def search_query(title: str, artist: str) -> str:
    """What to type into an add-on's search box: the song's bare name and the lead artist.

    Simple add-ons AND the words together as substrings, so "Bieber," with its
    comma, "- Remastered 2009" or every guest's name would each find nothing.
    """
    bare = re.split(r"\s+[-–]\s+|\s*[(\[]", base_title(title), maxsplit=1)[0] or title
    lead = next((a for a in _ARTIST_SPLIT.split(artist or "") if a and a.strip()), artist or "")

    def plain(text: str) -> str:
        t = unicodedata.normalize("NFKC", text)
        return " ".join("".join(ch if unicodedata.category(ch)[0] in "LMN" else " " for ch in t).split())

    return f"{plain(bare)} {plain(lead)}".strip()


def _canonical_version(word: str) -> str:
    w = word.replace(" ", "")
    return "remix" if w == "remixes" else w.removesuffix("s")


def _versions_in(text: str) -> set[str]:
    return {_canonical_version(m.group(0)) for m in _VERSION_RE.finditer(key(text))}


def other_version(want_title: str, want_album: str | None, title: str, album: str | None) -> bool:
    """An instrumental / karaoke / remix filed under the song's own title, or given
    away only by its album. A word the wanted song has itself does not count.

    When the wanted album is unknown (Spotify's embed never says), the album can
    only rule a candidate out with a word that always means another version.
    """
    own = _versions_in(f"{want_title} {want_album or ''}")
    from_album = _versions_in(album or "")
    if not want_album:
        from_album &= _STRONG_VERSIONS
    return bool((_versions_in(title) | from_album) - own)


def _performers(credit: str) -> list[str]:
    return [k for k in (key(x) for x in _ARTIST_SPLIT.split(credit or "")) if k]


def artists_match(credit: str, artists: list[str]) -> bool:
    """Is `credit` (what the platform says) the same act as `artists` (a candidate)?

    In order:
      * the exact credit, which keeps "Simon & Garfunkel" whole;
      * every wanted performer is credited on the candidate;
      * the candidate credits fewer people, but only people from the wanted
        credit, the lead first among them. Spotify lists every guest
        ("Justin Bieber, Daniel Caesar, GIVĒON"), and a catalogue that credits
        only "Justin Bieber" is still the same record.

    One difference from OpenTune: a single wanted artist also matches when it is
    one of several credited performers ("The Weeknd" against "The Weeknd, Daft
    Punk"). The title and duration still have to agree on their own.
    """
    want_key = key(credit)
    if not want_key:
        return False
    if any(key(a) == want_key for a in artists):
        return True
    wanted = _performers(credit)
    available = set()
    for a in artists:
        available.add(key(a))
        available.update(_performers(a))
    if wanted and all(w in available for w in wanted):
        return True
    theirs = {k for a in artists for k in _performers(a)}
    return bool(wanted) and wanted[0] in theirs and theirs <= set(wanted)


def duration_matches(expected_ms: int, actual_ms: int, tolerance_ms: int = DURATION_TOLERANCE_MS) -> bool:
    return expected_ms > 0 and actual_ms > 0 and abs(expected_ms - actual_ms) <= tolerance_ms


def identity_matches(title: str, artist: str, duration_ms: int, cand: Candidate, album: str | None = None) -> bool:
    return (
        titles_match(title, cand.full_title)
        and artists_match(artist, [cand.artist])
        and duration_matches(duration_ms, cand.duration_ms)
        and not other_version(title, album, cand.full_title, cand.album)
    )


# --------------------------------------------------------------------------- #
#  FLAC header
# --------------------------------------------------------------------------- #
@dataclass
class FlacInfo:
    bits: int
    rate: int
    duration_ms: int


def flac_info(data: bytes) -> FlacInfo | None:
    """Read STREAMINFO from the first 42 bytes of a FLAC file, or None if it is not one."""
    if len(data) < 42 or data[:4] != b"fLaC":
        return None
    # Metadata block header: type 0 (STREAMINFO), length 34.
    if data[4] & 0x7F != 0 or data[5:8] != b"\x00\x00\x22":
        return None
    packed = int.from_bytes(data[18:26], "big")
    rate = packed >> 44
    bits = ((packed >> 36) & 0x1F) + 1
    samples = packed & 0xFFFFFFFFF
    # Lossless voice-rate audio is not a music file worth keeping as one. A total
    # of 0 samples means "unknown" (a FLAC encoded to a pipe), and an unknown
    # length cannot be checked against the song's, so that is refused on purpose.
    if not (44_100 <= rate <= 384_000) or not (16 <= bits <= 32) or samples == 0:
        return None
    return FlacInfo(bits=bits, rate=rate, duration_ms=samples * 1000 // rate)


# --------------------------------------------------------------------------- #
#  Stored sources
# --------------------------------------------------------------------------- #
def list_sources() -> list[dict]:
    from backend.core.app_settings import get_music_sources

    return get_music_sources()


def enabled_sources() -> list[dict]:
    return [s for s in list_sources() if s.get("enabled", True) and s.get("url")]


def can_download(source: dict) -> bool:
    """Switched on, and its manifest allowed downloads when it was added."""
    return bool(source.get("enabled", True) and source.get("url") and source.get("downloads", True))


def fetching_sources() -> list[dict]:
    return [s for s in list_sources() if can_download(s)]


def public_view(source: dict) -> dict:
    """What the API may show: never the path or query, which can hold a token."""
    host = urlparse(source.get("url") or "").hostname or ""
    return {
        "id": source.get("id"),
        "name": source.get("name") or host,
        "host": host,
        "enabled": bool(source.get("enabled", True)),
        "downloads": bool(source.get("downloads", True)),
        "version": source.get("version") or "",
    }


def _mutate(fn: Callable[[list[dict]], object]):
    from backend.core.app_settings import mutate_music_sources

    return mutate_music_sources(fn)


def add_source(raw_url: str, client: httpx.Client | None = None) -> dict:
    """Read the add-on's manifest and append it to the list. Returns its public view.

    The manifest is fetched outside the settings lock (it can take seconds); the
    list is then re-read under the lock, so a change made meanwhile survives.
    """
    base = normalize_base(raw_url)

    def check(sources: list[dict]) -> None:
        if any(s.get("url") == base for s in sources):
            raise SourceError("that add-on is already in your list")
        if len(sources) >= _MAX_SOURCES:
            raise SourceError(f"you can add up to {_MAX_SOURCES} sources")

    check(list_sources())
    own = client is None
    client = client or httpx.Client(timeout=_REQUEST_TIMEOUT)
    try:
        manifest = parse_manifest(_get_text(client, endpoint(base, ["manifest.json"]), origin(base)))
    except SourceHTTPError as e:
        raise SourceError(f"the add-on answered {e}") from e
    except SourceError:
        raise
    except httpx.HTTPError as e:
        raise SourceError("could not reach that add-on") from e
    except (httpx.InvalidURL, ValueError) as e:  # a host httpx cannot encode (IDNA)
        raise SourceError(_BAD_URL) from e
    finally:
        if own:
            client.close()
    entry = {
        "id": secrets.token_hex(6),
        "url": base,
        "name": manifest.name,
        "manifest_id": manifest.id,
        "version": manifest.version,
        "downloads": manifest.downloads,
        "enabled": True,
    }

    def append(sources: list[dict]) -> None:
        check(sources)
        sources.append(entry)

    _mutate(append)
    return public_view(entry)


def update_source(source_id: str, *, enabled: bool | None = None) -> dict:
    def change(sources: list[dict]) -> dict:
        for s in sources:
            if s.get("id") == source_id:
                if enabled is not None:
                    s["enabled"] = bool(enabled)
                return public_view(s)
        raise SourceError("no such source")

    return _mutate(change)


def remove_source(source_id: str) -> None:
    def drop(sources: list[dict]) -> None:
        kept = [s for s in sources if s.get("id") != source_id]
        if len(kept) == len(sources):
            raise SourceError("no such source")
        sources[:] = kept

    _mutate(drop)


def reorder_sources(ids: list[str]) -> list[dict]:
    """Put the sources in the order given. Ids left out keep their place at the end;
    an id given twice counts once."""
    def order(sources: list[dict]) -> list[dict]:
        by_id = {s.get("id"): s for s in sources}
        seen: set[str] = set()
        ordered = []
        for i in ids:
            if i in by_id and i not in seen:
                seen.add(i)
                ordered.append(by_id[i])
        ordered += [s for s in sources if s.get("id") not in seen]
        sources[:] = ordered
        return [public_view(s) for s in ordered]

    return _mutate(order)


# --------------------------------------------------------------------------- #
#  Resolver
# --------------------------------------------------------------------------- #
_cache: dict[str, tuple[float, str]] = {}
_cooldown: dict[str, float] = {}
_state_lock = threading.Lock()


def reset_state() -> None:
    """Forget caches and rate-limit holds (tests, and a source being re-added)."""
    with _state_lock:
        _cache.clear()
        _cooldown.clear()


def _cached_text(client: httpx.Client, url: str, ttl: float, base_origin: str | None,
                 validate: Callable[[str], object]) -> str:
    now = time.monotonic()
    with _state_lock:
        hit = _cache.get(url)
        if hit and now - hit[0] < ttl:
            return hit[1]
    text = _get_text(client, url, base_origin)
    validate(text)  # only a reply that parses is worth keeping; errors are never cached
    with _state_lock:
        if len(_cache) > 256:
            _cache.clear()
        _cache[url] = (time.monotonic(), text)
    return text


@dataclass
class Resolved:
    url: str
    source_id: str
    source_name: str
    bits: int
    rate: int
    duration_ms: int

    @property
    def score(self) -> int:
        return self.bits * self.rate

    def label(self) -> str:
        khz = self.rate / 1000
        return f"{self.bits}-bit / {khz:g} kHz FLAC from {self.source_name}"


def _usable(stream: Stream) -> str | None:
    """Why this stream cannot be kept as a verified FLAC, or None if it can."""
    if not stream.lossless:
        return "has this song only in compressed quality"
    if stream.transport is not None:
        return "segmented stream, cannot be kept as one file"
    if stream.codec != "flac":
        return "lossless but not FLAC, which openMemo cannot verify"
    return None


def _attempt(client: httpx.Client, source: dict, title: str, artist: str, duration_ms: int,
             album: str | None, report: Callable[[str], None]) -> Resolved | None:
    name = source.get("name") or "source"
    sid = source.get("id") or name
    base = source["url"]
    base_origin = origin(base)
    started = time.monotonic()

    def out_of_time() -> bool:
        return time.monotonic() - started > _SOURCE_BUDGET_S

    with _state_lock:
        hold = _cooldown.get(sid, 0) - time.monotonic()
    if hold > 0:
        report(f"{name}: rate limited, asked again in {int(hold) + 1} s")
        return None

    stage = "reading its manifest"
    try:
        manifest = parse_manifest(_cached_text(client, endpoint(base, ["manifest.json"]), _MANIFEST_TTL_S,
                                               base_origin, parse_manifest))
        if not manifest.downloads:
            report(f"{name}: streaming only, it does not allow downloads")
            return None
        stage = "searching"
        query = search_query(title, artist)
        found = parse_search(_cached_text(
            client,
            endpoint(base, ["search"], {**manifest.quality("HI_RES_LOSSLESS"), "q": query}, manifest.defaults),
            _SEARCH_TTL_S, base_origin, parse_search,
        ))
        matches = [c for c in found if identity_matches(title, artist, duration_ms, c, album)]
        if not matches:
            report(f"{name}: no matching recording")
            return None

        def stream_for(cand: Candidate, tier: str) -> Stream:
            try:
                return parse_stream(_cached_text(
                    client, endpoint(base, ["stream", cand.id], manifest.quality(tier), manifest.defaults),
                    _STREAM_TTL_S, base_origin, parse_stream,
                ))
            except SourceHTTPError as e:
                if e.status != 404 or not cand.stream_url:
                    raise
                return parse_stream(json.dumps({"url": cand.stream_url, "format": cand.format}))

        def verified(stream: Stream) -> FlacInfo | str:
            why = _usable(stream)
            if why:
                return why
            info = flac_info(_get_prefix(client, stream.url, _FLAC_HEADER_BYTES))
            if info is None or not duration_matches(duration_ms, info.duration_ms):
                return "FLAC header or length did not match"
            return info

        tiers = ["HI_RES_LOSSLESS"]
        # Ask once more at plain lossless when that is a different request. An
        # add-on can serve its hi-res master only as DASH, or read a hi-res ask
        # it has no option for as its first, lossy, quality, and still have a
        # direct CD-quality FLAC.
        if manifest.quality("LOSSLESS") != manifest.quality("HI_RES_LOSSLESS"):
            tiers.append("LOSSLESS")
        for cand in matches[:_CANDIDATES_PER_SOURCE]:
            first_reason = None
            for tier in tiers:
                if out_of_time():
                    report(f"{name}: timed out while {stage}")
                    return None
                stage = "resolving audio"
                try:
                    stream = stream_for(cand, tier)
                    stage = "checking the audio header"
                    got = verified(stream)
                except SourceHTTPError as e:
                    if e.status in (401, 403, 429):
                        raise  # the whole source is refusing; asking again will not help
                    got = str(e)
                except SourceError as e:
                    got = str(e)
                if isinstance(got, FlacInfo):
                    report(f"{name}: verified {got.bits}-bit / {got.rate / 1000:g} kHz FLAC")
                    return Resolved(stream.url, sid, name, got.bits, got.rate, got.duration_ms)
                first_reason = first_reason or got
            report(f"{name}: {first_reason}")
        return None
    except SourceHTTPError as e:
        if e.status == 429:
            with _state_lock:
                _cooldown[sid] = time.monotonic() + max(e.retry_after or 0, _RATE_LIMIT_MIN_S)
            report(f"{name}: rate limited while {stage}")
        elif e.status in (401, 403):
            report(f"{name}: refused access while {stage}")
        else:
            report(f"{name}: {e} while {stage}")
    except SourceError as e:
        report(f"{name}: {e} while {stage}")
    except httpx.TimeoutException:
        report(f"{name}: timed out while {stage}")
    except httpx.ConnectError:
        report(f"{name}: could not reach it while {stage}")
    except httpx.HTTPError:
        report(f"{name}: network error while {stage}")
    except Exception as e:  # a reply shaped like nothing above; never lose the other sources
        log.warning("music source %s: unexpected %s while %s", name, type(e).__name__, stage)
        report(f"{name}: unexpected reply while {stage}")
    return None


def resolve(title: str, artist: str, duration_ms: int, *, album: str | None = None,
            sources: list[dict] | None = None, client: httpx.Client | None = None,
            report: Callable[[str], None] | None = None) -> list[Resolved]:
    """Every verified FLAC the enabled sources have for this recording, best first.

    All sources are asked side by side and all are waited for, up to the budget:
    a download is not in a hurry, and a slow source with the better master should
    not lose to a fast one with the CD copy. Equal quality keeps your order.
    """
    say = report or (lambda _msg: None)
    sources = enabled_sources() if sources is None else sources
    if not sources or duration_ms <= 0 or not key(title) or not key(artist):
        if sources and duration_ms <= 0:
            say("the track's length is unknown, so no source could be checked against it")
        return []
    own = client is None
    client = client or httpx.Client(timeout=_REQUEST_TIMEOUT)
    pool = ThreadPoolExecutor(max_workers=min(4, len(sources)))
    try:
        futures = [pool.submit(_attempt, client, s, title, artist, duration_ms, album, say) for s in sources]
        done, pending = wait(futures, timeout=_SOURCE_BUDGET_S * 2)
        for f in pending:
            f.cancel()
        found = [(i, f.result()) for i, f in enumerate(futures) if f in done and f.exception() is None]
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
        if own:
            client.close()
    ranked = sorted((r for _, r in found if r is not None), key=lambda r: -r.score)
    return ranked  # sorted() is stable, so ties stay in your order


def download(resolved: Resolved, dest: Path, *, expected_ms: int, client: httpx.Client | None = None) -> Path:
    """Stream a verified FLAC to `dest`, through `dest.part`. Nothing is left on failure.

    The header was already checked; this checks it again on the bytes that land.
    Then the whole file has to be there, which the header cannot say: STREAMINFO
    gives the length of the song, not of the bytes that arrived, so a body cut
    short still has a perfect header. Two checks close that:
      * the byte count must equal Content-Length when the server sent one;
      * the file is decoded end to end (ffmpeg), and the decoded audio must be
        the song's length.
    """
    part = dest.with_name(dest.name + ".part")
    own = client is None
    client = client or httpx.Client(timeout=httpx.Timeout(120.0, connect=10.0))
    deadline = time.monotonic() + _DOWNLOAD_DEADLINE_S
    try:
        resp = _open(client, resolved.url, base_origin=None, headers={"Accept": "*/*"})
        written = 0
        try:
            declared = resp.headers.get("Content-Length", "")
            encoded = resp.headers.get("Content-Encoding", "identity").lower() not in ("", "identity")
            with open(part, "wb") as fh:
                for chunk in resp.iter_bytes(256 * 1024):
                    if written == 0 and not chunk.startswith(b"fLaC"):
                        raise SourceError("the source did not send a FLAC file")
                    written += len(chunk)
                    if written > _MAX_DOWNLOAD_BYTES:
                        raise SourceError("the file was too large")
                    if time.monotonic() > deadline:
                        raise SourceError("the download took too long")
                    fh.write(chunk)
        finally:
            resp.close()
        if written == 0:
            raise SourceError("the source sent an empty file")
        if declared.isdigit() and not encoded and written != int(declared):
            raise SourceError("the download was cut short")
        _check_length(part, expected_ms)
        _check_decodes(part, expected_ms)
        part.replace(dest)
        return dest
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    finally:
        if own:
            client.close()


def _check_length(path: Path, expected_ms: int) -> None:
    try:
        from mutagen.flac import FLAC

        actual_ms = int(FLAC(str(path)).info.length * 1000)
    except Exception as e:
        raise SourceError("the downloaded file is not a readable FLAC") from e
    if not duration_matches(expected_ms, actual_ms):
        raise SourceError("the downloaded file is a different length from the song")


def _ffmpeg_decoded_ms(path: Path) -> int | None:
    """How much audio actually decodes from `path`, in ms. None when ffmpeg is missing.

    ffmpeg ships in the Docker image (backend/Dockerfile). A FLAC whose header
    says 200 s but whose body stops at 90 s decodes to 90 s.
    """
    import subprocess

    try:
        proc = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-map", "0:a:0",
             "-f", "null", "-progress", "pipe:1", "-"],
            capture_output=True, text=True, timeout=600,
        )
    except FileNotFoundError:
        return None
    except subprocess.TimeoutExpired as e:
        raise SourceError("the downloaded file took too long to check") from e
    if proc.returncode != 0:
        return 0
    last = 0
    for line in proc.stdout.splitlines():
        if line.startswith("out_time_us="):
            value = line.split("=", 1)[1].strip()
            if value.isdigit():
                last = int(value)
    return last // 1000


# Swappable in tests, whose FLAC fixtures are a header and nothing to decode.
decoded_ms: Callable[[Path], int | None] = _ffmpeg_decoded_ms
_warned_no_ffmpeg = False


def _check_decodes(path: Path, expected_ms: int) -> None:
    global _warned_no_ffmpeg
    actual = decoded_ms(path)
    if actual is None:
        if not _warned_no_ffmpeg:
            _warned_no_ffmpeg = True
            log.warning("music: ffmpeg not found, so a FLAC cut short without a "
                        "Content-Length cannot be caught here")
        return
    if not duration_matches(expected_ms, actual):
        raise SourceError("the downloaded file is incomplete")
