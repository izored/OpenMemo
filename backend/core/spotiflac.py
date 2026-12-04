"""SpotiFLAC integration — lossless FLAC for Spotify links, no account needed.

Ports the auth-free download chain from https://github.com/spotbye/SpotiFLAC
(MIT) into Python. The original is a Go/Wails desktop app; this re-implements
only the happy path we need, server-side:

    Spotify URL
      → open.spotify.com embed (__NEXT_DATA__)        title / artist / cover
      → song.link (Odesli) / Deezer                   ISRC + provider ids
      → signed Qobuz public API (embedded app creds)  Qobuz track id
      → SpotiFLAC community endpoint (/api/dl)         direct FLAC stream URL
      → download to FILES_DIR

No Spotify token / TOTP is involved — metadata comes from the public embed,
and the lossless audio comes from the community Qobuz provider, which returns
a *direct* FLAC URL (the Tidal/Amazon community providers hand back encrypted
MP4/DASH that would need CENC decryption + ffmpeg, so they are intentionally
left out — the resolver is provider-pluggable for adding them later).

The community endpoint + api key are AES-GCM obfuscated in the upstream binary.
The decrypted values are inlined below; they were derived with (SHA-256 of the
seed parts → AES-256-GCM key, AAD as shown) and rarely rotate. To re-derive if
upstream changes, see backend/community_*.go in the SpotiFLAC repo.
"""
from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import time
import uuid
from pathlib import Path
from urllib.parse import quote

import httpx

# Structured music-pipeline logger. Propagates to uvicorn's root handler, so
# every resolve step + community-relay status shows up in the server log under
# "openmemo.music" — that is the "what happened" trail when a pull fails.
log = logging.getLogger("openmemo.music")

# --- SpotiFLAC community provider (decrypted from the upstream binary) ---
# Source: spotbye/SpotiFLAC backend/community_endpoints.go.
#
# There used to be an `x-api-key` here as well. It is gone upstream — a search
# of spotbye/SpotiFLAC for "x-api-key" returns nothing, and community_apikey.go
# now holds only the user-agent and the signing helper. Verified against the
# live relay on 2026-08-06: a request carrying no api key at all is answered
# with `428 Verification session required`, not a missing-key error. The session
# signature is the only credential, so openMemo no longer sends a dead header.
# Rotated 2026-08 from `-foss` to `-oss`, which is why every Apple Music and
# Spotify pull started failing with a DNS error. Re-derive from upstream's
# community_endpoints.go if it happens again — the scheme is in the docstring.
_QOBUZ_COMMUNITY_URL = "https://qbz-oss.spotbye.qzz.io/api/dl"
# Direct-FLAC provider only for now. Tidal/Amazon return encrypted streams.
#   "https://tdl-oss.spotbye.qzz.io/api/dl"  (Tidal — DASH/CENC)
#   "https://amz-oss.spotbye.qzz.io/api/dl"  (Amazon — encrypted MP4)

# --- Qobuz public API (embedded default app credentials, like SpotiFLAC) ---
_QOBUZ_API_BASE = "https://www.qobuz.com/api.json/0.2"
_QOBUZ_APP_ID = "712109809"
_QOBUZ_APP_SECRET = "589be88e4538daea11f509d29e4a23b1"

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
)

# Valid Qobuz community qualities. "16" = CD lossless, "24" = hi-res. We always
# ask for 24 and downgrade to 16 in `_community_flac_url` when the release has no
# hi-res master (the community relay 400s instead of falling back server-side).
VALID_QUALITIES = {"16", "24"}
DEFAULT_QUALITY = "24"
_FALLBACK_QUALITY = "16"

_COMMUNITY_MAX_RETRIES = 6
_COMMUNITY_FALLBACK_WAIT = 30.0
# The relay is a shared SPOF and returns 429 (rate limit) or 5xx (overloaded)
# under load, both with a Retry-After. Retry those, but never block a download
# worker longer than this — a multi-minute cool-down is surfaced to the user
# instead, so a 100-track playlist fails fast with a reason rather than hanging.
_COMMUNITY_TRANSIENT_STATUSES = frozenset({429, 502, 503, 504})
_COMMUNITY_MAX_TRANSIENT_WAIT = 90.0

_SPOTIFY_URL_RE = re.compile(
    r"(?:open\.spotify\.com/(?:intl-[a-z]{2}/)?|spotify:)"
    r"(track|album|playlist)[:/]([A-Za-z0-9]+)",
    re.IGNORECASE,
)


class SpotiFlacError(Exception):
    """Raised when a Spotify link cannot be turned into a downloadable file."""


# --------------------------------------------------------------------------- #
#  URL parsing
# --------------------------------------------------------------------------- #
def parse_spotify_url(url: str) -> tuple[str, str] | None:
    """Return ``(kind, spotify_id)`` for a Spotify track/album/playlist URL.

    Accepts the web URL, the ``intl-xx`` localized variant, and the
    ``spotify:track:…`` URI form. Returns None for anything else.
    """
    if not url:
        return None
    m = _SPOTIFY_URL_RE.search(url.strip())
    if not m:
        return None
    return m.group(1).lower(), m.group(2)


def is_spotify_url(url: str | None) -> bool:
    return bool(url) and parse_spotify_url(url) is not None


def is_spotify_track_url(url: str | None) -> bool:
    parsed = parse_spotify_url(url) if url else None
    return bool(parsed and parsed[0] == "track")


def spotify_track_url(track_id: str) -> str:
    return f"https://open.spotify.com/track/{track_id}"


# --------------------------------------------------------------------------- #
#  Spotify metadata via the public embed (no auth)
# --------------------------------------------------------------------------- #
def _embed_entity(client: httpx.Client, kind: str, spotify_id: str) -> dict:
    """Fetch the ``__NEXT_DATA__`` entity from the public Spotify embed page."""
    url = f"https://open.spotify.com/embed/{kind}/{spotify_id}"
    resp = client.get(url, headers={"User-Agent": _BROWSER_UA}, timeout=30)
    resp.raise_for_status()
    m = re.search(
        r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
        resp.text,
        re.S,
    )
    if not m:
        raise SpotiFlacError("Spotify embed returned no metadata")
    try:
        data = json.loads(m.group(1))
        return data["props"]["pageProps"]["state"]["data"]["entity"]
    except (KeyError, ValueError) as e:
        raise SpotiFlacError(f"Unexpected Spotify embed shape: {e}") from e


def _cover_from_entity(entity: dict) -> str | None:
    """Largest cover-art URL from an embed entity (or track item)."""
    sources = (entity.get("coverArt") or {}).get("sources") or []
    if not sources:
        vi = entity.get("visualIdentity") or {}
        sources = vi.get("image") or []
    best = None
    best_w = -1
    for s in sources:
        w = s.get("maxWidth") or s.get("width") or 0
        if s.get("url") and w >= best_w:
            best, best_w = s["url"], w
    return best


def _duration_ms(value) -> int:
    """A track length in milliseconds from the embed, 0 when it is missing or odd.

    The lossless sources match on it (within three seconds), so a wrong value
    costs a match rather than a wrong file."""
    try:
        ms = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return ms if 0 < ms < 24 * 3600 * 1000 else 0


def _track_from_embed_item(item: dict) -> dict:
    """Normalize one embed trackList item → {id,title,artist,spotify_url,cover}."""
    uri = item.get("uri") or ""
    tid = uri.split(":")[-1] if uri.startswith("spotify:track:") else (item.get("id") or "")
    # subtitle is "Artist A, Artist B"; trim odd whitespace the embed sometimes adds.
    artist = (item.get("subtitle") or "").strip() or None
    return {
        "id": tid,
        "title": (item.get("title") or "").strip(),
        "artist": artist,
        "spotify_url": spotify_track_url(tid) if tid else None,
        "cover": _cover_from_entity(item),
        "duration_ms": _duration_ms(item.get("duration")),
    }


def spotify_track_meta(client: httpx.Client, track_id: str) -> dict:
    """Title / artist / cover for a single Spotify track."""
    entity = _embed_entity(client, "track", track_id)
    artist = (entity.get("subtitle") or "").strip() or None
    if not artist:
        artists = entity.get("artists") or []
        artist = ", ".join(a.get("name", "") for a in artists if a.get("name")) or None
    return {
        "id": track_id,
        "title": (entity.get("title") or "").strip() or "Unknown track",
        "artist": artist,
        "spotify_url": spotify_track_url(track_id),
        "cover": _cover_from_entity(entity),
        "duration_ms": _duration_ms(entity.get("duration")),
    }


def spotify_collection_meta(client: httpx.Client, kind: str, spotify_id: str) -> dict:
    """Title / cover / track list for a Spotify album or playlist.

    The public embed caps the track list (≈50 for big playlists, full for most
    albums). That is plenty for the "save this playlist" flow; the cap is the
    same tradeoff the upstream app accepts for the no-auth path.
    """
    entity = _embed_entity(client, kind, spotify_id)
    items = entity.get("trackList") or []
    tracks = [t for t in (_track_from_embed_item(i) for i in items) if t["id"]]
    return {
        "id": spotify_id,
        "kind": kind,
        "title": (entity.get("title") or "").strip() or kind.title(),
        "description": (entity.get("description") or "").strip()[:1000] or None,
        "cover": _cover_from_entity(entity),
        "tracks": tracks,
    }


# --------------------------------------------------------------------------- #
#  ISRC + provider resolution (song.link / Deezer)
# --------------------------------------------------------------------------- #
def _songlink(client: httpx.Client, spotify_url: str) -> dict:
    """Odesli links for a Spotify URL → {isrc, deezer_id, ...} (best effort)."""
    out: dict = {}
    try:
        r = client.get(
            "https://api.song.link/v1-alpha.1/links?url=" + quote(spotify_url, safe=""),
            headers={"User-Agent": _BROWSER_UA},
            timeout=30,
        )
        r.raise_for_status()
        ebi = r.json().get("entitiesByUniqueId", {})
    except Exception:
        return out
    for key, ent in ebi.items():
        platform = key.split("::")[0].upper()
        if platform == "DEEZER_SONG" and "deezer_id" not in out:
            out["deezer_id"] = ent.get("id")
        if not out.get("isrc") and ent.get("isrc"):
            out["isrc"] = ent["isrc"]
    return out


def _isrc_via_deezer(client: httpx.Client, deezer_id: str) -> str | None:
    try:
        r = client.get(f"https://api.deezer.com/track/{deezer_id}", timeout=30)
        r.raise_for_status()
        return r.json().get("isrc") or None
    except Exception:
        return None


def _resolve_isrc(client: httpx.Client, spotify_url: str) -> str | None:
    links = _songlink(client, spotify_url)
    if links.get("isrc"):
        return links["isrc"]
    if links.get("deezer_id"):
        return _isrc_via_deezer(client, str(links["deezer_id"]))
    return None


# --------------------------------------------------------------------------- #
#  Qobuz signed public API → track id
# --------------------------------------------------------------------------- #
def _qobuz_signature(path: str, params: dict[str, str], ts: str) -> str:
    """MD5 request signature, per SpotiFLAC's qobuz_api.go."""
    norm = path.replace("/", "")
    parts = [norm]
    for key in sorted(params):
        if key in ("app_id", "request_ts", "request_sig"):
            continue
        parts.append(f"{key}{params[key]}")
    parts.append(ts)
    parts.append(_QOBUZ_APP_SECRET)
    return hashlib.md5("".join(parts).encode()).hexdigest()


def _qobuz_call(client: httpx.Client, path: str, params: dict[str, str]) -> dict:
    ts = str(int(time.time()))
    signed = dict(params)
    signed["app_id"] = _QOBUZ_APP_ID
    signed["request_ts"] = ts
    signed["request_sig"] = _qobuz_signature(path, params, ts)
    r = client.get(
        f"{_QOBUZ_API_BASE}/{path}",
        params=signed,
        headers={"User-Agent": _BROWSER_UA, "Accept": "application/json", "X-App-Id": _QOBUZ_APP_ID},
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def _normalize_match_value(value: str | None) -> str:
    """Fold a title/artist/album down to comparable words (upstream's
    normalizeQobuzSearchValue): lowercase, '&' → 'and', feat./ft. and the
    separators -_/ dropped, whitespace collapsed."""
    text = (value or "").strip().lower()
    for old, new in (("&", " and "), ("feat.", " "), ("ft.", " "),
                     ("/", " "), ("-", " "), ("_", " ")):
        text = text.replace(old, new)
    return " ".join(text.split())


def _overlaps(a: str, b: str) -> bool:
    return bool(a) and bool(b) and (a in b or b in a)


# A search for "title artist" happily returns karaoke backing tracks, tribute
# covers and 8-bit renditions — they carry the same words. Upstream rejects them
# by name; so does this. A candidate only loses points for a keyword the query
# did not itself ask for, so searching *for* a karaoke version still finds one.
_MATCH_BAD_KEYWORDS = (
    "karaoke", "instrumental", "cover", "tribute", "as made famous by",
    "in the style of", "lullaby", "8 bit", "8-bit", "16 bit", "16-bit", "chill",
)


def _score_qobuz_candidate(track: dict, title: str, artist: str | None, album: str | None) -> int:
    """Port of SpotiFLAC's scoreQobuzSearchCandidate (backend/qobuz.go).

    The weights are upstream's, deliberately. The one that does the real work is
    **-2000 when the artist does not match at all**: without it a text-search
    fallback returns whoever Qobuz ranked first, which is how a cover ends up in
    the library wearing the original's name.
    """
    score = 0

    title_needle = _normalize_match_value(title)
    title_hay = _normalize_match_value(track.get("title"))
    if title_needle and title_hay == title_needle:
        score += 1000
    elif title_needle and _overlaps(title_hay, title_needle):
        score += 500

    performer = (track.get("performer") or {}).get("name")
    album_obj = track.get("album") or {}
    artist_needle = _normalize_match_value(artist)
    artist_hay = _normalize_match_value(performer or (album_obj.get("artist") or {}).get("name"))
    artist_matched = False
    if artist_needle and artist_hay == artist_needle:
        score += 300
        artist_matched = True
    elif artist_needle and _overlaps(artist_hay, artist_needle):
        score += 180
        artist_matched = True

    if artist_needle and not artist_matched:
        # "A, B" vs "A" is still the right artist — one shared word is enough.
        if set(artist_needle.split()) & set(artist_hay.split()):
            score += 50
        else:
            score -= 2000

    album_needle = _normalize_match_value(album)
    album_hay = _normalize_match_value(album_obj.get("title"))
    if album_needle and album_hay == album_needle:
        score += 150
    elif album_needle and _overlaps(album_hay, album_needle):
        score += 90

    # Prefer the better master when everything else ties.
    try:
        depth = int(track.get("maximum_bit_depth") or 0)
        rate = float(track.get("maximum_sampling_rate") or 0)
    except (TypeError, ValueError):
        depth, rate = 0, 0.0
    if track.get("hires") or track.get("hires_streamable") or depth >= 24 or rate > 48:
        score += 40
    elif depth >= 16:
        score += 20

    for kw in _MATCH_BAD_KEYWORDS:
        if kw in title_hay and kw not in title_needle:
            score -= 2000
        if kw in artist_hay and kw not in artist_needle:
            score -= 2000

    return score


def _qobuz_track_match(client: httpx.Client, isrc: str | None, title: str,
                       artist: str | None, album: str | None = None) -> tuple[str, str | None] | None:
    """Find a Qobuz track by ISRC first, then by 'title artist' text search.

    Returns ``(track_id, album_title)`` — the album name rides along because
    the search result already carries it and nothing else in the chain does
    (the Spotify embed has no album field, the FLAC arrives untagged).

    Candidates are **scored** rather than taken in Qobuz's own order. This used
    to return ``items[0]``, which is correct for an ISRC hit and a coin flip for
    the text fallback: search "title artist" and the top result is regularly a
    karaoke or tribute version, downloaded and tagged as the real thing. The
    best-scoring candidate always wins, so nothing is ever rejected outright —
    a bad field only loses a race it would previously have won by default.
    """
    queries = []
    if isrc:
        queries.append(isrc)
    text = " ".join(p for p in (title, artist) if p).strip()
    if text:
        queries.append(text)
    for query in queries:
        try:
            # 10, like upstream: scoring is only as good as the shortlist.
            data = _qobuz_call(client, "track/search", {"query": query, "limit": "10"})
        except Exception:
            continue
        items = (data.get("tracks") or {}).get("items") or []
        if not items:
            continue
        best = max(items, key=lambda t: _score_qobuz_candidate(t, title, artist, album))
        if best is not items[0]:
            log.info(
                "qobuz match: picked %r by %r over Qobuz's first result %r by %r",
                best.get("title"), (best.get("performer") or {}).get("name"),
                items[0].get("title"), (items[0].get("performer") or {}).get("name"),
            )
        return str(best["id"]), ((best.get("album") or {}).get("title") or "").strip() or None
    return None


# --------------------------------------------------------------------------- #
#  Community endpoint → direct FLAC URL
# --------------------------------------------------------------------------- #
def _relay_message(resp: httpx.Response) -> str | None:
    """The relay's own human-readable error (e.g. the overload 'try again in N
    minutes' notice), if the body carries one. This text is already user-facing,
    so it makes the best failure reason to surface."""
    try:
        body = resp.json()
    except Exception:
        return None
    for candidate in (body.get("error"), (body.get("data") or {}).get("error"), body.get("message")):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return None


def _retry_after_seconds(resp: httpx.Response) -> float | None:
    ra = resp.headers.get("Retry-After")
    if ra and ra.strip().isdigit():
        return float(ra.strip())
    return None


def _community_flac_url(client: httpx.Client, qobuz_id: str, quality: str) -> str:
    """POST a Qobuz track id to the community endpoint → direct FLAC URL.

    Always asks for hi-res (24-bit) and **downgrades to 16-bit CD on the fly**
    when the release has no hi-res master: the relay answers such a request with
    a 400, so we drop to "16" once and retry.

    The relay is a shared single point of failure. It returns 429 (rate limit)
    or 5xx (overloaded) under load — both *transient* and both carrying a
    Retry-After. We retry those with backoff, but cap the wait: a multi-minute
    cool-down is raised to the caller (with the relay's own message) so a track
    fails fast with a real reason instead of hanging a playlist download. Only a
    genuine 400/404 client error triggers the CD downgrade; previously *any*
    non-200 (including 503) wrongly burned the downgrade and then gave up, which
    is why a transient overload looked like a permanent failure.
    """
    import json as _json

    from backend.core import music_relay

    # Off by default. Checked here, before the payload is built, so a disabled
    # install makes no outbound request to the relay at all — not a refused one,
    # none. `sign()` would also catch it; this keeps the network quiet.
    if not music_relay.is_enabled():
        raise SpotiFlacError(music_relay.DISABLED_MESSAGE)

    quality = quality if quality in VALID_QUALITIES else DEFAULT_QUALITY
    payload = {"id": str(qobuz_id), "quality": quality}
    downgraded = False
    for attempt in range(_COMMUNITY_MAX_RETRIES + 1):
        # Signed per request: the body hash and a nonce are inside the
        # signature, so it has to be rebuilt whenever the payload changes (the
        # hi-res → CD downgrade below changes it) and cannot be hoisted.
        body = _json.dumps(payload).encode()
        try:
            signature = music_relay.sign("POST", _QOBUZ_COMMUNITY_URL, body)
        except music_relay.RelayNotVerified as e:
            # Its message is already written for the user; keep the type the
            # localize path knows how to record.
            raise SpotiFlacError(str(e)) from e
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "SpotiFLAC",
            **signature,
        }
        resp = client.post(_QOBUZ_COMMUNITY_URL, content=body, headers=headers, timeout=60)
        status = resp.status_code

        # The relay wants a session openMemo cannot present. 428 = none sent;
        # 401 = one sent that it would not accept (a signature it could not
        # rebuild, or a session it has since dropped). Upstream treats the two
        # identically in doCommunityRequest — clear the stored credentials and
        # start over — so openMemo does too.
        #
        # Clearing matters on 401 specifically. Without it Settings keeps
        # showing "Verified ✓" while every single download fails, which is the
        # exact shape of the bug that left 188 tracks failing with nothing on
        # screen explaining why. Forget the session so the UI tells the truth.
        if status in (401, 428):
            if status == 401:
                music_relay.disconnect()
                log.warning("qobuz id=%s relay rejected the signature (401) — session cleared", qobuz_id)
            raise SpotiFlacError(
                "The lossless music service needs openMemo to be verified again. "
                "Settings → Files → Music relay → Verify."
            )

        if status == 200:
            url = _extract_stream_url(resp.json())
            if not url:
                raise SpotiFlacError("No streamable URL in Qobuz community response")
            log.info("qobuz id=%s quality=%s resolved", qobuz_id, quality)
            return url

        # Transient: rate-limited or overloaded relay. Respect Retry-After.
        if status in _COMMUNITY_TRANSIENT_STATUSES:
            relay_msg = _relay_message(resp)
            wait = _retry_after_seconds(resp)
            log.warning(
                "qobuz id=%s transient %s attempt=%s/%s retry-after=%s msg=%s",
                qobuz_id, status, attempt, _COMMUNITY_MAX_RETRIES, wait, relay_msg,
            )
            # Long cool-down or out of attempts → surface, don't block the worker.
            too_long = wait is not None and wait > _COMMUNITY_MAX_TRANSIENT_WAIT
            if too_long or attempt == _COMMUNITY_MAX_RETRIES:
                raise SpotiFlacError(
                    relay_msg
                    or f"Lossless music service is busy right now (HTTP {status}). Try again shortly."
                )
            sleep_for = (wait if wait is not None else _COMMUNITY_FALLBACK_WAIT)
            time.sleep(min(sleep_for, _COMMUNITY_MAX_TRANSIENT_WAIT) + random.uniform(0.0, 1.5))
            continue

        # Genuine client error: a hi-res ask for a CD-only release 400s here (404
        # = the relay can't source this id). Drop to 16-bit once and retry.
        if status in (400, 404) and quality == "24" and not downgraded:
            quality = _FALLBACK_QUALITY
            payload["quality"] = quality
            downgraded = True
            log.info("qobuz id=%s no hi-res (%s) — retrying at CD/16-bit", qobuz_id, status)
            continue

        relay_msg = _relay_message(resp)
        log.warning("qobuz id=%s failed status=%s msg=%s", qobuz_id, status, relay_msg)
        raise SpotiFlacError(relay_msg or f"Qobuz community API returned {status}")

    # Loop exhausted without returning (all attempts transient).
    raise SpotiFlacError("Lossless music service is busy right now. Try again shortly.")


def _extract_stream_url(body: dict) -> str | None:
    for candidate in (
        body.get("download_url"),
        body.get("url"),
        (body.get("data") or {}).get("download_url"),
        (body.get("data") or {}).get("url"),
    ):
        if isinstance(candidate, str) and candidate.startswith("http"):
            return candidate
    return None


# --------------------------------------------------------------------------- #
#  Public entry points
# --------------------------------------------------------------------------- #
def resolve_flac_url(spotify_url: str, quality: str = DEFAULT_QUALITY,
                     title: str | None = None, artist: str | None = None) -> str:
    """Resolve a Spotify track URL to a direct FLAC stream URL.

    Caller may pass title/artist to skip the embed lookup (the playlist path
    already has them). Raises SpotiFlacError when no lossless source is found.
    """
    parsed = parse_spotify_url(spotify_url)
    if not parsed or parsed[0] != "track":
        raise SpotiFlacError("Not a Spotify track URL")
    track_id = parsed[1]
    with httpx.Client(follow_redirects=True) as client:
        if not title:
            meta = spotify_track_meta(client, track_id)
            title, artist = meta["title"], meta["artist"]
        isrc = _resolve_isrc(client, spotify_url)
        match = _qobuz_track_match(client, isrc, title or "", artist)
        if not match:
            raise SpotiFlacError("No matching lossless track found on Qobuz")
        return _community_flac_url(client, match[0], quality)


def download_spotify_track(
    spotify_url: str,
    dest_dir: Path,
    quality: str = DEFAULT_QUALITY,
    title: str | None = None,
    artist: str | None = None,
    cover: str | None = None,
) -> dict:
    """Download a Spotify track as FLAC into ``dest_dir``.

    Returns ``{path, type, filename, title, artist, album, cover}``. Blocking —
    call from a worker thread (see localize_spotify_task). Raises SpotiFlacError.
    """
    parsed = parse_spotify_url(spotify_url)
    if not parsed or parsed[0] != "track":
        raise SpotiFlacError("Not a Spotify track URL")
    track_id = parsed[1]
    quality = quality if quality in VALID_QUALITIES else DEFAULT_QUALITY

    dest_dir.mkdir(parents=True, exist_ok=True)
    file_id = str(uuid.uuid4())

    with httpx.Client(follow_redirects=True) as client:
        if not title:
            meta = spotify_track_meta(client, track_id)
            title, artist, cover = meta["title"], meta["artist"], meta["cover"]

        isrc = _resolve_isrc(client, spotify_url)
        match = _qobuz_track_match(client, isrc, title or "", artist)
        if not match:
            log.warning("no Qobuz match title=%r artist=%r isrc=%s", title, artist, isrc)
            raise SpotiFlacError("No matching lossless track found on Qobuz")
        qobuz_id, album = match
        log.info("resolving title=%r artist=%r isrc=%s qobuz=%s q=%s", title, artist, isrc, qobuz_id, quality)
        stream_url = _community_flac_url(client, qobuz_id, quality)

        # Stream the FLAC to disk. The community URL points at a CDN; sniff the
        # magic bytes so a stray JSON error page never lands as a ".flac".
        dest = dest_dir / f"{file_id}.flac"
        with client.stream("GET", stream_url, headers={"User-Agent": _BROWSER_UA}, timeout=120) as r:
            r.raise_for_status()
            first = True
            with open(dest, "wb") as fh:
                for chunk in r.iter_bytes(64 * 1024):
                    if first:
                        if not chunk.startswith(b"fLaC"):
                            fh.close()
                            dest.unlink(missing_ok=True)
                            raise SpotiFlacError("Provider did not return a FLAC stream")
                        first = False
                    fh.write(chunk)
        if first:  # never wrote anything
            dest.unlink(missing_ok=True)
            raise SpotiFlacError("Empty FLAC stream from provider")

        # The CDN serves the FLAC with zero tags and no art — write the
        # metadata we resolved along the way, so the file keeps its identity
        # outside openMemo (exports, other players). Never fatal: a tagging
        # hiccup must not throw away a finished download.
        _tag_flac(client, dest, title, artist, album, cover)

    return {
        "path": str(dest),
        "type": "audio",
        "filename": dest.name,
        "title": title,
        "artist": artist,
        "album": album,
        "cover": cover,
    }


def _tag_flac(client: httpx.Client, path: Path, title: str | None,
              artist: str | None, album: str | None, cover_url: str | None) -> None:
    """Write Vorbis tags + embedded cover art onto a freshly downloaded FLAC."""
    try:
        from mutagen.flac import FLAC, Picture

        audio = FLAC(str(path))
        if title:
            audio["title"] = title
        if artist:
            audio["artist"] = artist
        if album:
            audio["album"] = album
        if cover_url and cover_url.startswith("http"):
            try:
                r = client.get(cover_url, headers={"User-Agent": _BROWSER_UA}, timeout=30)
                r.raise_for_status()
                pic = Picture()
                pic.type = 3  # front cover
                pic.mime = r.headers.get("Content-Type", "image/jpeg").split(";")[0]
                pic.data = r.content
                audio.add_picture(pic)
            except Exception:
                pass  # art is a bonus; tags alone are still worth saving
        audio.save()
    except Exception as e:
        print(f"FLAC tagging failed for {path.name}: {e}")
