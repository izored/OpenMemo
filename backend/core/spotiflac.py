"""Spotify metadata from the public embed, and FLAC tagging. No downloads.

Spotify is only where a track's identity comes from: title, artist, cover and,
most importantly, its length, which every music source match is held to.

    Spotify URL → open.spotify.com embed (__NEXT_DATA__) → title / artist / cover / length

No Spotify token or account is involved. The audio itself comes from the
user's music sources (core/music_sources.py) or the opt-in lossy fallback
(core/music_fetch.py).

The module keeps its old name because a lot of code imports from it. The
SpotiFLAC relay download chain that gave it that name (song.link, the signed
Qobuz API and the community relay, ported from spotbye/SpotiFLAC) was retired
in December 2026, after its hosts stopped resolving for good.
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import httpx

log = logging.getLogger("openmemo.music")

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
)

# The saved `music_quality` preference: "16" = CD lossless, "24" = hi-res. The
# ingest routes and shared magnet links still carry it; music sources always
# take the best verified FLAC there is.
VALID_QUALITIES = {"16", "24"}
DEFAULT_QUALITY = "24"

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
