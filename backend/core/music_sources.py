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


def check_source_url(raw: str) -> str:
    """Validate an add-on URL the user typed. Returns it stripped.

    HTTPS, with no username, password or fragment. Plain http is allowed only for
    an add-on on this machine or a private network address, where the traffic
    never crosses the internet.
    """
    url = (raw or "").strip()
    p = urlparse(url)
    host = (p.hostname or "").lower()
    ok_scheme = p.scheme == "https" or (
        p.scheme == "http" and (_is_loopback(host) or _is_private_literal(host))
    )
    if not ok_scheme or not host or p.username or p.password or p.fragment:
        raise SourceError(
            "Enter an HTTPS add-on URL with no username, password or #fragment "
            "(plain http only for one on this machine or your own network)."
        )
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


def endpoint(base: str, segments: list[str], params: dict[str, str] | None = None) -> str:
    p = urlparse(base)
    path = p.path.rstrip("/") + "/" + "/".join(quote(s, safe="") for s in segments)
    query = dict(parse_qsl(p.query, keep_blank_values=True))
    query.update(params or {})
    return urlunparse((p.scheme, p.netloc, path, "", urlencode(query), ""))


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


def _allowed_hop(url: str, base_host: str | None) -> bool:
    """May a request go to `url`? HTTPS to a public host, or back to the add-on's own host."""
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if not host or p.username or p.password:
        return False
    if base_host and host == base_host:
        return p.scheme in ("https", "http")
    return p.scheme == "https" and resolves_public(host)


# --------------------------------------------------------------------------- #
#  HTTP: validated redirects, bounded bodies
# --------------------------------------------------------------------------- #
def _retry_after(resp: httpx.Response) -> float | None:
    raw = (resp.headers.get("Retry-After") or "").strip()
    return float(raw) if raw.isdigit() else None


def _open(client: httpx.Client, url: str, *, base_host: str | None, headers: dict | None = None) -> httpx.Response:
    """Send a streamed GET, following at most five redirects, each one checked."""
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json, */*", **(headers or {})}
    current = url
    for _ in range(_MAX_REDIRECTS + 1):
        if not _allowed_hop(current, base_host):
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


def _read_bounded(resp: httpx.Response, limit: int, *, prefix: bool = False) -> bytes:
    """Up to `limit` bytes. Over the limit is an error unless only a prefix was wanted."""
    buf = bytearray()
    try:
        for chunk in resp.iter_bytes(64 * 1024):
            buf.extend(chunk)
            if len(buf) > limit:
                if prefix:
                    return bytes(buf[:limit])
                raise SourceError("the response was too large")
    finally:
        resp.close()
    return bytes(buf)


def _get_text(client: httpx.Client, url: str, base_host: str | None) -> str:
    return _read_bounded(_open(client, url, base_host=base_host), _JSON_LIMIT).decode("utf-8", "replace")


def _get_prefix(client: httpx.Client, url: str, size: int) -> bytes:
    resp = _open(client, url, base_host=None, headers={"Range": f"bytes=0-{size - 1}", "Accept": "*/*"})
    return _read_bounded(resp, size, prefix=True)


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

    def params(self, tier: str) -> dict[str, str]:
        return {**self.defaults, "quality": match_tier(tier, self.qualities)}


@dataclass
class Candidate:
    id: str
    title: str
    artist: str
    album: str | None
    duration_ms: int
    stream_url: str | None = None
    format: str = ""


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
        root = json.loads(text)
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
    for setting in (root.get("settings") or [])[:32]:
        if not isinstance(setting, dict):
            continue
        key = _text(setting, "key")[:80]
        if not key:
            continue
        value = setting.get("default")
        if isinstance(value, (str, int, float, bool)):
            defaults[key] = str(value).lower() if isinstance(value, bool) else str(value)[:500]
        if key == "quality":
            for option in (setting.get("options") or [])[:32]:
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
        root = json.loads(text)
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
        r = json.loads(text)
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
def key(text: str | None) -> str:
    """Comparable form: NFKC, lowercase, anything but letters/marks/digits → one space."""
    t = unicodedata.normalize("NFKC", text or "").lower()
    t = "".join(ch if (unicodedata.category(ch)[0] in "LMN") else " " for ch in t)
    return " ".join(t.split())


_VERSION_RE = re.compile(
    r"\b(instrumentals?|karaoke|backing track|minus one|without vocals|no vocals|music only|"
    r"acapella|a cappella|lofi|lo fi|slowed|reverb|sped up|8d|nightcore|remix|unplugged)\b|伴奏"
)
_ARTIST_SPLIT = re.compile(r"\s*(?:,|&|;|•)\s*|\s+(?:feat\.?|ft\.?|featuring|with|x)\s+", re.IGNORECASE)


def _versions_in(text: str) -> set[str]:
    return {m.group(0).replace(" ", "").removesuffix("s") for m in _VERSION_RE.finditer(key(text))}


def other_version(want_title: str, want_album: str | None, title: str, album: str | None) -> bool:
    """An instrumental / karaoke / remix filed under the song's own title, or given
    away only by its album. A word the wanted song has itself does not count."""
    own = _versions_in(f"{want_title} {want_album or ''}")
    return bool((_versions_in(title) | _versions_in(album or "")) - own)


def artists_match(credit: str, artists: list[str]) -> bool:
    """Exact credit first (keeps "Simon & Garfunkel" whole), then every named performer.

    One difference from OpenTune: a single wanted artist also matches when it is
    one of several credited performers ("The Weeknd" against "The Weeknd, Daft
    Punk"). Spotify's own byline sometimes lists only the lead, and the title and
    duration still have to agree on their own.
    """
    want_key = key(credit)
    if not want_key:
        return False
    if any(key(a) == want_key for a in artists):
        return True
    wanted = [k for k in (key(x) for x in _ARTIST_SPLIT.split(credit)) if k]
    available = set()
    for a in artists:
        available.add(key(a))
        available.update(k for k in (key(x) for x in _ARTIST_SPLIT.split(a)) if k)
    return bool(wanted) and all(w in available for w in wanted)


def duration_matches(expected_ms: int, actual_ms: int, tolerance_ms: int = DURATION_TOLERANCE_MS) -> bool:
    return expected_ms > 0 and actual_ms > 0 and abs(expected_ms - actual_ms) <= tolerance_ms


def identity_matches(title: str, artist: str, duration_ms: int, cand: Candidate, album: str | None = None) -> bool:
    return (
        bool(key(title)) and key(title) == key(cand.title)
        and artists_match(artist, [cand.artist])
        and duration_matches(duration_ms, cand.duration_ms)
        and not other_version(title, album, cand.title, cand.album)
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
    # Lossless voice-rate audio is not a music file worth keeping as one.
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


def add_source(raw_url: str, client: httpx.Client | None = None) -> dict:
    """Read the add-on's manifest and append it to the list. Returns its public view."""
    from backend.core.app_settings import set_music_sources

    base = normalize_base(raw_url)
    sources = list_sources()
    if any(s.get("url") == base for s in sources):
        raise SourceError("that add-on is already in your list")
    if len(sources) >= _MAX_SOURCES:
        raise SourceError(f"you can add up to {_MAX_SOURCES} sources")
    own = client is None
    client = client or httpx.Client(timeout=_REQUEST_TIMEOUT)
    try:
        host = (urlparse(base).hostname or "").lower()
        manifest = parse_manifest(_get_text(client, endpoint(base, ["manifest.json"]), host))
    except SourceHTTPError as e:
        raise SourceError(f"the add-on answered {e}") from e
    except httpx.HTTPError as e:
        raise SourceError("could not reach that add-on") from e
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
    set_music_sources([*sources, entry])
    return public_view(entry)


def update_source(source_id: str, *, enabled: bool | None = None) -> dict:
    from backend.core.app_settings import set_music_sources

    sources = list_sources()
    for s in sources:
        if s.get("id") == source_id:
            if enabled is not None:
                s["enabled"] = bool(enabled)
            set_music_sources(sources)
            return public_view(s)
    raise SourceError("no such source")


def remove_source(source_id: str) -> None:
    from backend.core.app_settings import set_music_sources

    sources = list_sources()
    kept = [s for s in sources if s.get("id") != source_id]
    if len(kept) == len(sources):
        raise SourceError("no such source")
    set_music_sources(kept)


def reorder_sources(ids: list[str]) -> list[dict]:
    """Put the sources in the order given. Ids left out keep their place at the end."""
    from backend.core.app_settings import set_music_sources

    sources = list_sources()
    by_id = {s.get("id"): s for s in sources}
    ordered = [by_id[i] for i in ids if i in by_id]
    ordered += [s for s in sources if s not in ordered]
    set_music_sources(ordered)
    return [public_view(s) for s in ordered]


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


def _cached_text(client: httpx.Client, url: str, ttl: float, base_host: str,
                 validate: Callable[[str], object]) -> str:
    now = time.monotonic()
    with _state_lock:
        hit = _cache.get(url)
        if hit and now - hit[0] < ttl:
            return hit[1]
    text = _get_text(client, url, base_host)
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


def _attempt(client: httpx.Client, source: dict, title: str, artist: str, duration_ms: int,
             album: str | None, report: Callable[[str], None]) -> Resolved | None:
    name = source.get("name") or "source"
    sid = source.get("id") or name
    base = source["url"]
    host = (urlparse(base).hostname or "").lower()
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
        manifest = parse_manifest(_cached_text(client, endpoint(base, ["manifest.json"]), _MANIFEST_TTL_S, host, parse_manifest))
        if not manifest.downloads:
            report(f"{name}: streaming only, it does not allow downloads")
            return None
        tier = "HI_RES_LOSSLESS"
        stage = "searching"
        query = f"{title} {artist}".strip()
        found = parse_search(_cached_text(
            client, endpoint(base, ["search"], {**manifest.params(tier), "q": query}), _SEARCH_TTL_S, host, parse_search,
        ))
        matches = [c for c in found if identity_matches(title, artist, duration_ms, c, album)]
        if not matches:
            report(f"{name}: no matching recording")
            return None
        for cand in matches[:_CANDIDATES_PER_SOURCE]:
            if out_of_time():
                report(f"{name}: timed out while {stage}")
                return None
            stage = "resolving audio"
            try:
                stream = parse_stream(_cached_text(
                    client, endpoint(base, ["stream", cand.id], manifest.params(tier)), _STREAM_TTL_S, host, parse_stream,
                ))
            except SourceHTTPError as e:
                if e.status != 404 or not cand.stream_url:
                    raise
                stream = parse_stream(json.dumps({"url": cand.stream_url, "format": cand.format}))
            if not stream.lossless:
                # An add-on with no hi-res option can read that ask as its first,
                # lossy, quality. One plain-lossless ask before passing over it.
                try:
                    plain = parse_stream(_cached_text(
                        client, endpoint(base, ["stream", cand.id], manifest.params("LOSSLESS")),
                        _STREAM_TTL_S, host, parse_stream,
                    ))
                    stream = plain if plain.lossless else stream
                except SourceError:
                    pass
            if not stream.lossless:
                report(f"{name}: has this song only in compressed quality")
                continue
            if stream.transport is not None:
                report(f"{name}: segmented stream, cannot be kept as one file")
                continue
            if stream.codec != "flac":
                report(f"{name}: lossless but not FLAC, which openMemo cannot verify")
                continue
            stage = "checking the audio header"
            info = flac_info(_get_prefix(client, stream.url, _FLAC_HEADER_BYTES))
            if info is None or not duration_matches(duration_ms, info.duration_ms):
                report(f"{name}: FLAC header or length did not match")
                continue
            report(f"{name}: verified {info.bits}-bit / {info.rate / 1000:g} kHz FLAC")
            return Resolved(stream.url, sid, name, info.bits, info.rate, info.duration_ms)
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

    The header was already checked; this checks it again on the bytes that land,
    and the length once the whole file is there, because a CDN can serve a
    different file to a second request.
    """
    part = dest.with_name(dest.name + ".part")
    own = client is None
    client = client or httpx.Client(timeout=httpx.Timeout(120.0, connect=10.0))
    try:
        resp = _open(client, resolved.url, base_host=None, headers={"Accept": "*/*"})
        written = 0
        try:
            with open(part, "wb") as fh:
                for chunk in resp.iter_bytes(256 * 1024):
                    if written == 0 and not chunk.startswith(b"fLaC"):
                        raise SourceError("the source did not send a FLAC file")
                    written += len(chunk)
                    if written > _MAX_DOWNLOAD_BYTES:
                        raise SourceError("the file was too large")
                    fh.write(chunk)
        finally:
            resp.close()
        if written == 0:
            raise SourceError("the source sent an empty file")
        _check_length(part, expected_ms)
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
