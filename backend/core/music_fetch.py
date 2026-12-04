"""Getting the audio for a Spotify or Apple Music track, in a fixed order.

    1. Your lossless sources (core/music_sources). Every enabled one is asked;
       the best verified FLAC wins, your order breaks ties.
    2. The legacy SpotiFLAC relay, only while its switch is still on. Its hosts
       stopped resolving in late 2026; it stays here so an install that has it
       on keeps behaving the same until the setting is retired.
    3. A lossy copy from YouTube Music, only if you turned that on, and **never
       in place of a FLAC that is already on disk**.

Spotify and Apple are only where the track's identity comes from: title,
artist, album, cover and, most importantly, its length. Every step matches on
that length to within three seconds, which is what keeps a live take, a radio
edit or a remix from being filed under the studio recording's name.

The FLAC guard lives here rather than in the UI on purpose. On 2026-09-05 a bulk
sweep with no memo-type check would have replaced FLACs with mp4s; a rule only a
button enforces is a rule the next code path forgets.
"""
from __future__ import annotations

import json
import logging
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import quote

import httpx

from backend.core import music_sources as ms

log = logging.getLogger("openmemo.music")

LOSSY_SETTING = "music_lossy_fallback"

NO_SOURCE_MESSAGE = (
    "No music source is set up. Add a lossless source in Settings → Files → "
    "Music sources, or turn on the lossy fallback there."
)

# What a memo's error chip can hold (localize_error is cut at 300).
_MAX_REASON = 290


class MusicFetchError(Exception):
    """Nothing could be fetched. The message is written for the person reading it."""


class KeptExistingFlac(MusicFetchError):
    """No lossless copy now, and the FLAC on disk stays. Not a failure of the memo."""


# --------------------------------------------------------------------------- #
#  Switches
# --------------------------------------------------------------------------- #
def lossy_enabled() -> bool:
    from backend.core.app_settings import get_settings

    return bool(get_settings().get(LOSSY_SETTING, False))


def available() -> bool:
    """Whether any path can fetch a music track at all."""
    from backend.core import music_relay

    return bool(ms.fetching_sources()) or lossy_enabled() or music_relay.is_enabled()


async def require_available() -> None:
    """FastAPI dependency: the Spotify / Apple routes 404 when nothing can fetch a track.

    The same 404-not-403 reasoning as music_relay.require_enabled: a feature that
    cannot do anything looks like one that is not there.
    """
    from fastapi import HTTPException

    if not available():
        raise HTTPException(status_code=404, detail="Not Found")


# --------------------------------------------------------------------------- #
#  Track identity
# --------------------------------------------------------------------------- #
@dataclass
class TrackMeta:
    title: str
    artist: str
    album: str | None
    cover: str | None
    duration_ms: int


def track_meta(client: httpx.Client, url: str, *, title: str | None = None, artist: str | None = None,
               cover: str | None = None) -> TrackMeta:
    """The platform's own record of the track. Its length is what every match needs.

    The platform's title and artist win over the memo's: the memo's can have been
    renamed by hand, and a renamed title finds nothing anywhere.
    """
    from backend.core.apple_music import apple_track_meta, is_apple_track_url
    from backend.core.spotiflac import parse_spotify_url, spotify_track_meta

    meta: dict = {}
    try:
        parsed = parse_spotify_url(url)
        if parsed and parsed[0] == "track":
            meta = spotify_track_meta(client, parsed[1])
        elif is_apple_track_url(url):
            meta = apple_track_meta(client, url)
    except Exception as e:  # metadata is only one input; say so below if it is missing
        log.warning("music meta lookup failed for %s: %s", url, type(e).__name__)
    return TrackMeta(
        title=(meta.get("title") or title or "").strip(),
        artist=(meta.get("artist") or artist or "").strip(),
        album=meta.get("album") or None,
        cover=cover or meta.get("cover"),
        duration_ms=int(meta.get("duration_ms") or 0),
    )


def _flac_path(current_file: str | None) -> Path | None:
    if not current_file or not current_file.lower().endswith(".flac"):
        return None
    from backend.core.file_paths import resolve_memo_path

    path = resolve_memo_path(current_file)
    return path if path and path.exists() else None


def has_flac_on_disk(current_file: str | None) -> bool:
    return _flac_path(current_file) is not None


def flac_on_disk_score(current_file: str | None) -> int | None:
    """`bits * rate` of the FLAC already on disk; 0 if its header is unreadable; None if there is none."""
    path = _flac_path(current_file)
    if path is None:
        return None
    try:
        with open(path, "rb") as fh:
            info = ms.flac_info(fh.read(42))
    except OSError:
        return 0
    return info.bits * info.rate if info else 0


# --------------------------------------------------------------------------- #
#  Lossy fallback (YouTube Music via yt-dlp)
# --------------------------------------------------------------------------- #
Runner = Callable[..., subprocess.CompletedProcess]


def _ytdlp_json(args: list[str], run: Runner) -> dict | None:
    from backend.core.localize_media import _cookie_args

    try:
        proc = run(["yt-dlp", "-J", "--no-warnings", *_cookie_args(), *args],
                   capture_output=True, text=True, timeout=120)
    except FileNotFoundError as e:
        raise MusicFetchError("yt-dlp is not installed, so the lossy fallback cannot run") from e
    except (OSError, subprocess.TimeoutExpired):
        return None  # never str(e): a TimeoutExpired carries the argv, cookie path included
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def find_lossy(meta: TrackMeta, run: Runner = subprocess.run) -> dict | None:
    """The YouTube Music song that is this recording, or None.

    Search results come back flat (an id and a title, no length), so only the
    ones whose title already agrees get a full lookup, at most four. Then the
    same rules as a lossless source: title, credited artists, length within
    three seconds, and not another version.
    """
    query = ms.search_query(meta.title, meta.artist)
    search = _ytdlp_json(
        ["--flat-playlist", "--playlist-items", "1-8",
         f"https://music.youtube.com/search?q={quote(query)}#songs"],
        run,
    )
    entries = [e for e in (search or {}).get("entries") or [] if isinstance(e, dict)]
    # The flat title keeps "(feat. …)"; the full lookup moves the guests into
    # `artists`. Both are compared without guests or a remaster note.
    shortlist = [e for e in entries if e.get("id") and ms.titles_match(meta.title, e.get("title") or "")][:4]
    for entry in shortlist:
        info = _ytdlp_json(
            ["--skip-download", "--no-playlist", f"https://music.youtube.com/watch?v={entry['id']}"], run,
        )
        if not info:
            continue
        title = info.get("track") or info.get("title") or ""
        artists = [a for a in (info.get("artists") or []) if isinstance(a, str)]
        if not artists:
            artists = [x for x in (info.get("artist"), info.get("channel")) if isinstance(x, str) and x]
        try:
            duration_ms = int(float(info.get("duration") or 0) * 1000)
        except (TypeError, ValueError):
            duration_ms = 0
        if ((ms.titles_match(meta.title, title) or ms.titles_match(meta.title, entry.get("title") or ""))
                and ms.artists_match(meta.artist, artists)
                and ms.duration_matches(meta.duration_ms, duration_ms)
                and not ms.other_version(meta.title, meta.album, title, info.get("album"))):
            return {"id": entry["id"], "title": title, "duration_ms": duration_ms}
    return None


def _default_lossy_download(video_id: str, out_template: str) -> Path:
    from backend.core.localize_media import _run_ytdlp

    return _run_ytdlp(f"https://music.youtube.com/watch?v={video_id}", out_template, "audio")


def download_lossy(meta: TrackMeta, dest_dir: Path, *, run: Runner = subprocess.run,
                   fetch: Callable[[str, str], Path] = _default_lossy_download) -> dict | None:
    match = find_lossy(meta, run)
    if not match:
        return None
    stem = str(uuid.uuid4())
    try:
        path = fetch(match["id"], str(dest_dir / f"{stem}.%(ext)s"))
    except MusicFetchError:
        _drop_partial(dest_dir, stem)
        raise
    except Exception as e:  # LocalizeError, TimeoutExpired (whose text holds the argv), OSError
        _drop_partial(dest_dir, stem)
        raise MusicFetchError(f"the lossy download failed ({type(e).__name__})") from e
    # Check the file that landed, not only the catalogue entry: a different
    # upload can sit behind the same id.
    try:
        import mutagen

        audio = mutagen.File(str(path))
        actual_ms = int(audio.info.length * 1000) if audio is not None else 0
    except Exception:
        actual_ms = 0
    if not ms.duration_matches(meta.duration_ms, actual_ms):
        path.unlink(missing_ok=True)
        raise MusicFetchError("the lossy copy turned out to be a different length from the song")
    _tag_lossy(path, meta)
    return {"path": str(path), "label": f"lossy {path.suffix.lstrip('.').upper()} from YouTube Music"}


def _drop_partial(dest_dir: Path, stem: str) -> None:
    """yt-dlp runs with --no-part, so a failed download can leave `<stem>.m4a` behind."""
    for leftover in dest_dir.glob(f"{stem}.*"):
        leftover.unlink(missing_ok=True)


def _tag_lossy(path: Path, meta: TrackMeta) -> None:
    try:
        import mutagen

        audio = mutagen.File(str(path), easy=True)
        if audio is None:
            return
        for tag, value in (("title", meta.title), ("artist", meta.artist), ("album", meta.album)):
            if value:
                audio[tag] = value
        audio.save()
    except Exception:
        pass  # tags are a courtesy for other players; the memo has the facts


# --------------------------------------------------------------------------- #
#  The one entry point
# --------------------------------------------------------------------------- #
def _join(reasons: list[str]) -> str:
    text = " · ".join(reasons)
    return text if len(text) <= _MAX_REASON else text[: _MAX_REASON - 1] + "…"


def fetch_track(url: str, dest_dir: Path, *, title: str | None = None, artist: str | None = None,
                cover: str | None = None, current_file: str | None = None, quality: str = "24",
                client: httpx.Client | None = None, run: Runner = subprocess.run,
                lossy_fetch: Callable[[str, str], Path] = _default_lossy_download) -> dict:
    """Fetch one Spotify / Apple Music track into `dest_dir`. Blocking: run it in a thread.

    Returns ``{path, type, filename, title, artist, album, cover, lossless, label}``.
    Raises MusicFetchError with the reasons when nothing qualified, or
    KeptExistingFlac when a FLAC is already on disk and nothing verifiably
    better was found (the memo stays as it is: done, same file).
    """
    from backend.core import music_relay

    sources = ms.fetching_sources()
    relay_on = music_relay.is_enabled()
    lossy_on = lossy_enabled()
    if not sources and not relay_on and not lossy_on:
        raise MusicFetchError(NO_SOURCE_MESSAGE)

    # A FLAC already on disk is only ever replaced by a better verified FLAC.
    # Not by a lossy copy, not by the same quality again, not by a 16-bit copy
    # of a 24-bit master: a playlist "download all" deletes the file it
    # replaces, so a downgrade here would delete the better one.
    have = flac_on_disk_score(current_file)

    dest_dir.mkdir(parents=True, exist_ok=True)
    own = client is None
    client = client or httpx.Client(follow_redirects=True, timeout=httpx.Timeout(30.0, connect=10.0))
    reasons: list[str] = []
    try:
        meta = track_meta(client, url, title=title, artist=artist, cover=cover)
        if meta.duration_ms <= 0 and (sources or lossy_on):
            reasons.append("could not read the track's length from its page, so nothing could be matched safely")

        def result(path: str, lossless: bool, label: str, album: str | None = None) -> dict:
            p = Path(path)
            return {
                "path": str(p), "type": "audio", "filename": p.name,
                "title": meta.title, "artist": meta.artist, "album": album or meta.album,
                "cover": meta.cover, "lossless": lossless, "label": label,
            }

        # 1. Lossless sources.
        if sources and meta.duration_ms > 0:
            notes: list[str] = []
            found = ms.resolve(meta.title, meta.artist, meta.duration_ms, album=meta.album,
                               sources=sources, report=notes.append)
            if have is not None:
                if found and not any(r.score > have for r in found):
                    raise KeptExistingFlac("The FLAC you have is already as good as any source's copy, so it was kept.")
                found = [r for r in found if r.score > have]
            for best in found[:2]:
                dest = dest_dir / f"{uuid.uuid4()}.flac"
                try:
                    ms.download(best, dest, expected_ms=meta.duration_ms)
                except (ms.SourceError, httpx.HTTPError, OSError) as e:
                    notes.append(f"{best.source_name}: download failed ({type(e).__name__})")
                    continue
                from backend.core.spotiflac import _tag_flac

                _tag_flac(client, dest, meta.title, meta.artist, meta.album, meta.cover)
                log.info("music: %s · %s → %s", meta.artist, meta.title, best.label())
                return result(str(dest), True, best.label())
            failed = [n for n in notes if "verified" not in n]
            reasons.append(
                "no lossless source had it (" + "; ".join(failed[:3]) + ")" if failed
                else "no lossless source had it"
            )

        # Past this point nothing can be shown to beat the FLAC on disk: the
        # relay's quality is unknown until it has downloaded, and lossy is lossy.
        if have is not None:
            raise KeptExistingFlac("No lossless source has a better copy right now, so the FLAC you have was kept.")

        # 2. The legacy relay, while it is still switched on.
        if relay_on:
            try:
                got = _legacy_relay(url, dest_dir, quality, meta)
                return result(got["path"], True, "FLAC from the SpotiFLAC relay", got.get("album"))
            except Exception as e:
                reasons.append(f"the SpotiFLAC relay failed ({_short(e)})")

        # 3. Lossy.
        if lossy_on and meta.duration_ms > 0:
            try:
                got = download_lossy(meta, dest_dir, run=run, fetch=lossy_fetch)
            except MusicFetchError as e:
                reasons.append(str(e).rstrip("."))
                got = None
            else:
                if got:
                    log.info("music: %s · %s → %s", meta.artist, meta.title, got["label"])
                    return result(got["path"], False, got["label"])
                reasons.append("YouTube Music had no copy of the same length")
        elif not lossy_on:
            reasons.append("lossy fallback is off")
    finally:
        if own:
            client.close()
    raise MusicFetchError(_join(["Nothing fetched: " + reasons[0], *reasons[1:]]) if reasons else NO_SOURCE_MESSAGE)


def _short(e: Exception) -> str:
    if isinstance(e, httpx.ConnectError):
        return "could not reach it"
    if isinstance(e, httpx.TimeoutException):
        return "timed out"
    text = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
    return text[:80]


def _legacy_relay(url: str, dest_dir: Path, quality: str, meta: TrackMeta) -> dict:
    from backend.core.apple_music import download_apple_track, is_apple_track_url
    from backend.core.spotiflac import download_spotify_track

    fn = download_apple_track if is_apple_track_url(url) else download_spotify_track
    return fn(url, dest_dir, quality, meta.title or None, meta.artist or None, meta.cover)
