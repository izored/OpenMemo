"""Music sources and the lossy fallback, run against fake add-ons.

Every test here calls the real resolver, downloader or fetcher. The network is
an httpx.MockTransport playing an add-on and its CDN, and yt-dlp is a fake
runner returning the JSON shapes yt-dlp 2026.11 really prints (checked against
the container's yt-dlp on 2026-12-04). Nothing reaches the internet, and the
settings writes land in conftest's throwaway DATA_DIR.

What is pinned, in the order it matters:
  * the lossy fallback never replaces a FLAC that is on disk;
  * a search result has to be the same recording (title, artists, length),
    not whatever the add-on ranked first;
  * a FLAC whose header disagrees about the length is refused;
  * a failed download leaves no file behind;
  * an add-on URL's token never crosses the API.
"""
from __future__ import annotations

import json
import struct
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.core import music_fetch as mf
from backend.core import music_sources as ms

SONG_MS = 200_040  # Blinding Lights on Spotify's embed


def flac_bytes(seconds: float = SONG_MS / 1000, rate: int = 44_100, bits: int = 16, pad: int = 0) -> bytes:
    """A FLAC file that is only its STREAMINFO block: enough for both header readers."""
    samples = int(seconds * rate)
    packed = (rate << 44) | (1 << 41) | ((bits - 1) << 36) | samples
    info = struct.pack(">HH", 4096, 4096) + b"\0" * 6 + packed.to_bytes(8, "big") + b"\0" * 16
    return b"fLaC" + b"\x80" + (34).to_bytes(3, "big") + info + b"\0" * pad


def track(tid, title="Blinding Lights", artist="The Weeknd", seconds=SONG_MS / 1000, album="After Hours"):
    return {"id": tid, "title": title, "artist": artist, "album": album, "duration": seconds}


class FakeAddon:
    """One add-on and its CDN. `tracks` is the search reply, `files` the CDN."""

    def __init__(self, host="addon.test", tracks=None, files=None, manifest=None, stream=None):
        self.host = host
        self.tracks = tracks or []
        self.files = files or {}
        self.manifest = manifest or {
            "id": f"org.test.{host}", "name": host.split(".")[0].title(), "version": "1.0.0",
            "resources": ["search", "stream"], "allowDownloads": True,
            "settings": [{"key": "quality", "default": "lossless",
                          "options": [{"value": "lossless"}, {"value": "hi_res_lossless"}]}],
        }
        self.stream = stream or (lambda tid: {"url": f"https://cdn.{self.host}/{tid}.flac", "codec": "flac",
                                              "manifest": "none", "encrypted": False})
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response | None:
        url = request.url
        if url.host == self.host:
            self.requests.append(request)
            if url.path.endswith("/manifest.json"):
                return httpx.Response(200, json=self.manifest)
            if url.path.endswith("/search"):
                return httpx.Response(200, json={"tracks": self.tracks})
            if "/stream/" in url.path:
                tid = url.path.split("/stream/", 1)[1]
                body = self.stream(tid)
                return body if isinstance(body, httpx.Response) else httpx.Response(200, json=body)
        if url.host == f"cdn.{self.host}":
            self.requests.append(request)
            name = url.path.rsplit("/", 1)[-1].removesuffix(".flac")
            data = self.files.get(name)
            if data is None:
                return httpx.Response(404)
            return httpx.Response(200, content=data)
        return None


def client_for(*addons: FakeAddon) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        for a in addons:
            r = a.handle(request)
            if r is not None:
                return r
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


def source(addon: FakeAddon, sid: str | None = None, **extra) -> dict:
    return {"id": sid or addon.host, "url": f"https://{addon.host}/", "name": addon.manifest["name"],
            "enabled": True, "downloads": True, **extra}


def _header_ms(path: Path) -> int:
    from mutagen.flac import FLAC

    return int(FLAC(str(path)).info.length * 1000)


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    from backend.core.app_settings import set_music_sources, update_settings

    # Made-up test hosts have no DNS; treat them as public, except the one
    # test that proves a private address is refused (it overrides this).
    monkeypatch.setattr(ms, "resolves_public", lambda host: True)
    # The fixtures are a FLAC header and padding, which ffmpeg cannot decode.
    # Stand in with what the header says; the truncation tests below swap in
    # the real decoder on a real file.
    monkeypatch.setattr(ms, "decoded_ms", _header_ms)
    ms.reset_state()
    set_music_sources([])
    update_settings({"music_lossy_fallback": False, "music_relay_enabled": False})
    yield
    ms.reset_state()
    set_music_sources([])
    update_settings({"music_lossy_fallback": False, "music_relay_enabled": False})


# --------------------------------------------------------------------------- #
#  URLs and headers
# --------------------------------------------------------------------------- #
def test_an_addon_url_drops_to_its_root_and_keeps_its_token():
    assert ms.normalize_base("https://a.test/x/manifest.json?token=1") == "https://a.test/x/?token=1"
    assert ms.normalize_base("https://a.test") == "https://a.test/"
    assert ms.endpoint("https://a.test/x/?token=1", ["stream", "a b"], {"quality": "lossless"}) == \
        "https://a.test/x/stream/a%20b?token=1&quality=lossless"


@pytest.mark.parametrize("url", [
    "http://addon.example.com/",          # plain http to the internet
    "https://user:pw@addon.test/",        # credentials in the URL
    "https://addon.test/#frag",
    "ftp://addon.test/",
])
def test_unsafe_addon_urls_are_refused(url):
    with pytest.raises(ms.SourceError):
        ms.check_source_url(url)


@pytest.mark.parametrize("url", ["http://127.0.0.1:8787/", "http://localhost/", "http://192.168.1.20/",
                                 "http://host.docker.internal:8787/", "http://nas.local/"])
def test_plain_http_is_fine_on_this_machine_or_your_own_network(url):
    assert ms.check_source_url(url) == url


def test_flac_header_gives_bits_rate_and_length():
    info = ms.flac_info(flac_bytes(seconds=200.04, rate=96_000, bits=24))
    assert (info.bits, info.rate) == (24, 96_000)
    assert abs(info.duration_ms - 200_040) <= 1


@pytest.mark.parametrize("data", [
    b"ID3\x04" + b"\0" * 60,                 # an MP3 dressed as a .flac
    b"<html>error</html>" + b"\0" * 40,      # an error page
    flac_bytes(rate=16_000),                  # voice-rate, not music
    flac_bytes()[:30],                        # truncated
])
def test_anything_but_a_real_flac_header_is_refused(data):
    assert ms.flac_info(data) is None


# --------------------------------------------------------------------------- #
#  Resolver
# --------------------------------------------------------------------------- #
def test_the_same_recording_wins_not_the_first_result():
    addon = FakeAddon(
        tracks=[
            track("karaoke", title="Blinding Lights (Karaoke Version)"),
            track("instrumental", title="Blinding Lights", album="The Weeknd Instrumentals"),
            track("cover", artist="Tribute Band"),
            track("radio-edit", seconds=170.0),
            track("real"),
        ],
        files={tid: flac_bytes() for tid in ("karaoke", "instrumental", "cover", "radio-edit", "real")},
    )
    with client_for(addon) as c:
        found = ms.resolve("Blinding Lights", "The Weeknd", SONG_MS, sources=[source(addon)], client=c)
    assert [urlparse(r.url).path for r in found] == ["/real.flac"]


def test_an_album_name_rules_out_a_version_only_as_far_as_the_wanted_album_is_known():
    # Spotify's embed never says the album (checked live 2026-12-04). Then only a
    # word that always means another version ("Instrumentals") can rule a
    # candidate out by its album; "MTV Unplugged" can hold the real recording.
    unplugged = ms.Candidate("u", "About A Girl", "Nirvana", "MTV Unplugged In New York", 217_000)
    remix_album = ms.Candidate("r", "Blinding Lights", "The Weeknd", "Blinding Lights (Remixes)", SONG_MS)
    instrumentals = ms.Candidate("i", "Blinding Lights", "The Weeknd", "Instrumentals", SONG_MS)
    assert ms.identity_matches("About A Girl", "Nirvana", 217_000, unplugged, album=None)
    assert not ms.identity_matches("Blinding Lights", "The Weeknd", SONG_MS, instrumentals, album=None)
    # With the wanted album known, a remix album is ruled out as before.
    assert not ms.identity_matches("Blinding Lights", "The Weeknd", SONG_MS, remix_album, album="After Hours")
    assert ms.identity_matches("About A Girl", "Nirvana", 217_000, unplugged, album="MTV Unplugged In New York")


def test_a_flac_whose_header_disagrees_about_the_length_is_refused():
    notes: list[str] = []
    addon = FakeAddon(tracks=[track("real")], files={"real": flac_bytes(seconds=150.0)})
    with client_for(addon) as c:
        found = ms.resolve("Blinding Lights", "The Weeknd", SONG_MS, sources=[source(addon)], client=c,
                           report=notes.append)
    assert found == []
    assert any("did not match" in n for n in notes)


def test_best_quality_wins_and_a_tie_keeps_your_order():
    cd = FakeAddon("cd.test", tracks=[track("t")], files={"t": flac_bytes(bits=16, rate=44_100)})
    hires = FakeAddon("hires.test", tracks=[track("t")], files={"t": flac_bytes(bits=24, rate=96_000)})
    also_cd = FakeAddon("alsocd.test", tracks=[track("t")], files={"t": flac_bytes(bits=16, rate=44_100)})
    with client_for(cd, hires, also_cd) as c:
        found = ms.resolve("Blinding Lights", "The Weeknd", SONG_MS,
                           sources=[source(cd), source(hires), source(also_cd)], client=c)
    assert [r.source_id for r in found] == ["hires.test", "cd.test", "alsocd.test"]


def test_a_streaming_only_source_is_never_used_for_a_download():
    addon = FakeAddon(tracks=[track("t")], files={"t": flac_bytes()})
    addon.manifest["allowDownloads"] = False
    with client_for(addon) as c:
        found = ms.resolve("Blinding Lights", "The Weeknd", SONG_MS, sources=[source(addon)], client=c)
    assert found == []
    assert not any("/search" in r.url.path for r in addon.requests)


@pytest.mark.parametrize("stream", [
    {"url": "https://cdn.addon.test/t.flac", "codec": "flac", "encrypted": True},
    {"url": "https://cdn.addon.test/t.m3u8", "codec": "flac", "manifest": "hls"},
    {"url": "https://cdn.addon.test/t.mp3", "codec": "mp3"},
    {"url": "http://cdn.addon.test/t.flac", "codec": "flac"},
])
def test_encrypted_segmented_lossy_or_plain_http_audio_is_refused(stream):
    addon = FakeAddon(tracks=[track("t")], files={"t": flac_bytes()}, stream=lambda tid: stream)
    with client_for(addon) as c:
        found = ms.resolve("Blinding Lights", "The Weeknd", SONG_MS, sources=[source(addon)], client=c)
    assert found == []


def test_a_media_url_on_a_private_address_is_refused(monkeypatch):
    monkeypatch.setattr(ms, "resolves_public", lambda host: host != "cdn.addon.test")
    addon = FakeAddon(tracks=[track("t")], files={"t": flac_bytes()})
    with client_for(addon) as c:
        found = ms.resolve("Blinding Lights", "The Weeknd", SONG_MS, sources=[source(addon)], client=c)
    assert found == []
    assert not any(r.url.host == "cdn.addon.test" for r in addon.requests)


def test_a_rate_limited_source_is_left_alone_until_it_said_to_come_back():
    addon = FakeAddon(tracks=[track("t")], files={"t": flac_bytes()})
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(429, headers={"Retry-After": "120"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        src = source(FakeAddon())
        assert ms.resolve("Blinding Lights", "The Weeknd", SONG_MS, sources=[src], client=c) == []
        assert calls["n"] == 1
        notes: list[str] = []
        assert ms.resolve("Blinding Lights", "The Weeknd", SONG_MS, sources=[src], client=c,
                          report=notes.append) == []
    assert calls["n"] == 1, "a held source must not be asked again"
    assert any("rate limited" in n for n in notes)


# --------------------------------------------------------------------------- #
#  Download
# --------------------------------------------------------------------------- #
def _resolved(addon: FakeAddon, tid="t") -> ms.Resolved:
    return ms.Resolved(f"https://cdn.{addon.host}/{tid}.flac", addon.host, "Addon", 16, 44_100, SONG_MS)


def test_a_download_lands_whole_under_its_final_name(tmp_path):
    addon = FakeAddon(files={"t": flac_bytes(pad=500_000)})
    dest = tmp_path / "song.flac"
    with client_for(addon) as c:
        ms.download(_resolved(addon), dest, expected_ms=SONG_MS, client=c)
    assert [p.name for p in tmp_path.iterdir()] == ["song.flac"]
    assert dest.read_bytes().startswith(b"fLaC")


def test_a_download_that_drops_midway_leaves_nothing_behind(tmp_path):
    class Drops(httpx.SyncByteStream):
        def __iter__(self):
            yield flac_bytes(pad=70_000)
            raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")

    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, stream=Drops()))) as c:
        with pytest.raises(httpx.RemoteProtocolError):
            ms.download(_resolved(FakeAddon()), tmp_path / "song.flac", expected_ms=SONG_MS, client=c)
    assert list(tmp_path.iterdir()) == []


def test_a_downloaded_file_of_the_wrong_length_is_thrown_away(tmp_path):
    addon = FakeAddon(files={"t": flac_bytes(seconds=95.0)})
    with client_for(addon) as c:
        with pytest.raises(ms.SourceError):
            ms.download(_resolved(addon), tmp_path / "song.flac", expected_ms=SONG_MS, client=c)
    assert list(tmp_path.iterdir()) == []


# --------------------------------------------------------------------------- #
#  Settings: the list, and what crosses the API
# --------------------------------------------------------------------------- #
@pytest.fixture
def api():
    from backend.main import app

    with TestClient(app) as c:
        yield c


def test_an_addon_token_never_crosses_the_api(api, monkeypatch):
    addon = FakeAddon("private.test")
    real_client = httpx.Client
    monkeypatch.setattr(ms.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(
        lambda r: addon.handle(r) or httpx.Response(404))))

    r = api.post("/api/settings/music-sources", json={"url": "https://private.test/u/SECRET123/manifest.json"})
    assert r.status_code == 200, r.text
    assert r.json()["host"] == "private.test"

    listed = api.get("/api/settings/music-sources").text
    blob = api.get("/api/settings")
    assert "SECRET123" not in listed and "SECRET123" not in blob.text
    assert "music_sources" not in blob.json()
    assert blob.json()["music_fetch_available"] is True
    # Stored whole, so every request can carry the token.
    assert ms.list_sources()[0]["url"] == "https://private.test/u/SECRET123/"


def test_sources_can_be_switched_off_reordered_and_removed(api):
    from backend.core.app_settings import set_music_sources

    set_music_sources([source(FakeAddon("a.test"), "a"), source(FakeAddon("b.test"), "b")])
    assert api.patch("/api/settings/music-sources/a", json={"enabled": False}).json()["enabled"] is False
    assert [s["id"] for s in ms.enabled_sources()] == ["b"]
    assert [s["id"] for s in api.put("/api/settings/music-sources/order", json={"ids": ["b", "a"]}).json()] == ["b", "a"]
    assert api.delete("/api/settings/music-sources/b").status_code == 200
    assert [s["id"] for s in ms.list_sources()] == ["a"]
    assert api.delete("/api/settings/music-sources/nope").status_code == 404


def test_with_nothing_set_up_the_music_link_routes_stay_hidden(api):
    from backend.core.app_settings import update_settings

    assert api.post("/api/ingest/spotify/probe", json={"url": "https://open.spotify.com/track/x"}).status_code == 404
    update_settings({"music_lossy_fallback": True})
    assert mf.available() is True
    assert api.get("/api/settings").json()["music_fetch_available"] is True


# --------------------------------------------------------------------------- #
#  The fetcher, and the FLAC guard
# --------------------------------------------------------------------------- #
META = mf.TrackMeta("Blinding Lights", "The Weeknd", "After Hours", None, SONG_MS)


class FakeYtDlp:
    """Answers `yt-dlp -J` the way 2026.11 does: flat search, then one full lookup."""

    def __init__(self, songs: dict[str, dict]):
        self.songs = songs
        self.calls: list[list[str]] = []

    def __call__(self, cmd, **kwargs):
        import subprocess

        self.calls.append(cmd)
        target = cmd[-1]
        if "/search?" in target:
            out = {"entries": [{"id": vid, "title": s["title"]} for vid, s in self.songs.items()]}
        else:
            vid = parse_qs(urlparse(target).query)["v"][0]
            out = self.songs[vid]
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(out), stderr="")


def _song(title="Blinding Lights", seconds=202, artists=("The Weeknd",), album="Blinding Lights"):
    return {"title": title, "track": title, "artists": list(artists), "duration": seconds, "album": album}


def test_the_lossy_match_is_the_same_recording():
    yt = FakeYtDlp({
        "live": _song(seconds=260),
        "remix": _song(album="Blinding Lights (Remix)"),
        "other": _song(artists=("Someone Else",)),
        "real": _song(),
    })
    assert mf.find_lossy(META, run=yt)["id"] == "real"


def test_lossy_never_replaces_a_flac_on_disk(tmp_path, monkeypatch):
    from backend.config import settings
    from backend.core.app_settings import update_settings

    update_settings({"music_lossy_fallback": True})
    monkeypatch.setattr(mf, "track_meta", lambda *a, **k: META)
    flac = Path(settings.FILES_DIR) / "default" / "kept.flac"
    flac.parent.mkdir(parents=True, exist_ok=True)
    flac.write_bytes(flac_bytes())
    yt = FakeYtDlp({"real": _song()})
    fetched: list[str] = []

    with pytest.raises(mf.KeptExistingFlac):
        mf.fetch_track("https://open.spotify.com/track/x", tmp_path, current_file=str(flac),
                       run=yt, lossy_fetch=lambda vid, out: fetched.append(vid))
    assert fetched == [] and yt.calls == [], "nothing lossy may even be looked up over a FLAC"
    assert flac.read_bytes() == flac_bytes()
    flac.unlink()


def test_a_flac_memo_whose_file_is_gone_can_be_filled_by_the_lossy_fallback(tmp_path, monkeypatch):
    from backend.core.app_settings import update_settings

    update_settings({"music_lossy_fallback": True})
    monkeypatch.setattr(mf, "track_meta", lambda *a, **k: META)

    def fake_fetch(vid, out_template):
        p = Path(out_template.replace("%(ext)s", "flac"))  # any file mutagen can measure
        p.write_bytes(flac_bytes(seconds=202))
        return p

    got = mf.fetch_track("https://open.spotify.com/track/x", tmp_path,
                         current_file=str(tmp_path / "wiped.flac"), run=FakeYtDlp({"real": _song()}),
                         lossy_fetch=fake_fetch)
    assert got["lossless"] is False and "YouTube Music" in got["label"]


def test_lossless_sources_come_before_the_lossy_fallback(tmp_path, monkeypatch):
    from backend.core.app_settings import set_music_sources, update_settings

    addon = FakeAddon(tracks=[track("t")], files={"t": flac_bytes()})
    set_music_sources([source(addon)])
    update_settings({"music_lossy_fallback": True})
    monkeypatch.setattr(mf, "track_meta", lambda *a, **k: META)
    real_client = httpx.Client
    monkeypatch.setattr(ms.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(
        lambda r: addon.handle(r) or httpx.Response(404))))
    yt = FakeYtDlp({"real": _song()})

    got = mf.fetch_track("https://open.spotify.com/track/x", tmp_path, run=yt,
                         client=client_for(addon))
    assert got["lossless"] is True and got["path"].endswith(".flac")
    assert yt.calls == []


def test_with_nothing_set_up_the_reason_says_what_to_do(tmp_path):
    with pytest.raises(mf.MusicFetchError) as e:
        mf.fetch_track("https://open.spotify.com/track/x", tmp_path)
    assert "Settings" in str(e.value)


def test_a_miss_everywhere_says_why_in_one_line(tmp_path, monkeypatch):
    from backend.core.app_settings import set_music_sources

    addon = FakeAddon(tracks=[track("t", seconds=120.0)])
    set_music_sources([source(addon)])
    monkeypatch.setattr(mf, "track_meta", lambda *a, **k: META)
    real_client = httpx.Client
    monkeypatch.setattr(ms.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(
        lambda r: addon.handle(r) or httpx.Response(404))))
    with pytest.raises(mf.MusicFetchError) as e:
        mf.fetch_track("https://open.spotify.com/track/x", tmp_path, client=client_for(addon))
    msg = str(e.value)
    assert "no matching recording" in msg and "lossy fallback is off" in msg and len(msg) <= 300


# --------------------------------------------------------------------------- #
#  Fixes from the 2026-12-04 review of the first version
# --------------------------------------------------------------------------- #
def _route_httpx(monkeypatch, *addons: FakeAddon) -> None:
    """Every httpx.Client the code makes for itself talks to these fake add-ons."""
    real_client = httpx.Client

    def handler(r):
        for a in addons:
            got = a.handle(r)
            if got is not None:
                return got
        return httpx.Response(404)

    monkeypatch.setattr(ms.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler)))


def _flac_in_library(name: str, **kw) -> Path:
    from backend.config import settings

    p = Path(settings.FILES_DIR) / "default" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(flac_bytes(**kw))
    return p


def test_a_flac_on_disk_is_never_traded_for_a_worse_one(tmp_path, monkeypatch):
    # A playlist "download all" deletes the file it replaces, so taking the
    # 16-bit copy here would delete the 24-bit master.
    from backend.core.app_settings import set_music_sources

    kept = _flac_in_library("hires.flac", rate=96_000, bits=24)
    addon = FakeAddon(tracks=[track("t")], files={"t": flac_bytes()})  # 16-bit / 44.1 kHz
    set_music_sources([source(addon)])
    monkeypatch.setattr(mf, "track_meta", lambda *a, **k: META)
    _route_httpx(monkeypatch, addon)
    try:
        with pytest.raises(mf.KeptExistingFlac):
            mf.fetch_track("https://open.spotify.com/track/x", tmp_path, current_file=str(kept))
        assert list(tmp_path.iterdir()) == []
        assert kept.read_bytes() == flac_bytes(rate=96_000, bits=24)
    finally:
        kept.unlink()


def test_a_better_flac_does_replace_the_one_on_disk(tmp_path, monkeypatch):
    from backend.core.app_settings import set_music_sources

    kept = _flac_in_library("cd.flac")  # 16-bit / 44.1 kHz
    addon = FakeAddon(tracks=[track("t")], files={"t": flac_bytes(rate=96_000, bits=24)})
    set_music_sources([source(addon)])
    monkeypatch.setattr(mf, "track_meta", lambda *a, **k: META)
    _route_httpx(monkeypatch, addon)
    try:
        got = mf.fetch_track("https://open.spotify.com/track/x", tmp_path, current_file=str(kept))
        assert got["lossless"] is True and "24-bit / 96 kHz" in got["label"]
    finally:
        kept.unlink()


def test_a_change_made_while_a_source_is_being_added_survives(monkeypatch):
    import threading

    from backend.core.app_settings import set_music_sources

    set_music_sources([source(FakeAddon("a.test"), "a")])
    slow = FakeAddon("slow.test")
    entered, gate = threading.Event(), threading.Event()
    real_client = httpx.Client

    def handler(r):
        entered.set()
        gate.wait(5)
        return slow.handle(r) or httpx.Response(404)

    monkeypatch.setattr(ms.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler)))
    adder = threading.Thread(target=ms.add_source, args=("https://slow.test/manifest.json",))
    adder.start()
    assert entered.wait(5)
    ms.update_source("a", enabled=False)  # while the add is still reading its manifest
    gate.set()
    adder.join(5)
    by_id = {s["id"]: s for s in ms.list_sources()}
    assert len(by_id) == 2
    assert by_id["a"]["enabled"] is False, "the add wrote back its stale copy of the list"


def test_an_id_given_twice_in_a_reorder_is_still_one_source():
    from backend.core.app_settings import set_music_sources

    set_music_sources([source(FakeAddon("a.test"), "a"), source(FakeAddon("b.test"), "b")])
    assert [s["id"] for s in ms.reorder_sources(["b", "b", "a", "a"])] == ["b", "a"]
    assert [s["id"] for s in ms.list_sources()] == ["b", "a"]


def test_a_streaming_only_source_does_not_count_as_able_to_fetch(api):
    from backend.core.app_settings import set_music_sources

    set_music_sources([source(FakeAddon(), downloads=False)])
    assert mf.available() is False
    blob = api.get("/api/settings").json()
    assert blob["music_fetch_available"] is False and blob["music_lossless_available"] is False
    assert api.post("/api/ingest/spotify/probe", json={"url": "https://open.spotify.com/track/x"}).status_code == 404


def test_lossy_alone_is_able_to_fetch_but_not_losslessly(api):
    from backend.core.app_settings import update_settings

    update_settings({"music_lossy_fallback": True})
    blob = api.get("/api/settings").json()
    assert blob["music_fetch_available"] is True and blob["music_lossless_available"] is False


@pytest.mark.parametrize("url", [
    "https://[::1/manifest.json",       # "Invalid IPv6 URL"
    "https://a.test/\x00manifest.json",  # control character
    "https://a.test:99999/",            # port out of range
    "https://a.test:abc/",
])
def test_a_malformed_addon_url_is_a_400_with_a_reason_not_a_500(api, url):
    r = api.post("/api/settings/music-sources", json={"url": url})
    assert r.status_code == 400, r.text
    assert "HTTPS add-on URL" in r.json()["detail"]


def test_a_host_httpx_cannot_encode_is_a_clear_refusal(monkeypatch):
    def refuse(*a, **k):
        raise httpx.InvalidURL("Invalid IDNA hostname")

    monkeypatch.setattr(ms, "_get_text", refuse)
    with pytest.raises(ms.SourceError):
        ms.add_source("https://xn--a.test/")


class TieredAddon(FakeAddon):
    """Hi-res only as DASH, CD quality as a plain FLAC (how a Tidal-style add-on answers)."""

    def handle(self, request):
        if request.url.host == self.host and "/stream/" in request.url.path:
            self.requests.append(request)
            quality = parse_qs(request.url.query.decode())["quality"][0]
            if quality == "hi_res_lossless":
                return httpx.Response(200, json={"url": f"https://cdn.{self.host}/t.mpd", "codec": "flac",
                                                 "manifest": "dash"})
            return httpx.Response(200, json={"url": f"https://cdn.{self.host}/t.flac", "codec": "flac"})
        return super().handle(request)


def test_a_hi_res_answer_that_cannot_be_kept_is_asked_again_at_cd_quality():
    addon = TieredAddon(tracks=[track("t")], files={"t": flac_bytes()})
    with client_for(addon) as c:
        found = ms.resolve("Blinding Lights", "The Weeknd", SONG_MS, sources=[source(addon)], client=c)
    assert [urlparse(r.url).path for r in found] == ["/t.flac"]


@pytest.mark.parametrize("want_title,want_artist,cand_title,cand_artist,version", [
    # Spotify lists every guest; the catalogue credits the lead only.
    ("Peaches (feat. Daniel Caesar & Giveon)", "Justin Bieber, Daniel Caesar, GIVĒON", "Peaches", "Justin Bieber", ""),
    ("STAY", "The Kid LAROI, Justin Bieber", "STAY", "The Kid LAROI", ""),
    # Catalogues disagree about accents.
    ("Halo", "Beyoncé", "Halo", "Beyonce", ""),
    ("Peaches", "Justin Bieber, Daniel Caesar, GIVĒON", "Peaches", "Justin Bieber, Daniel Caesar, Giveon", ""),
    # A remaster is the same recording, however each side spells it.
    ("Here Comes The Sun - Remastered 2009", "The Beatles", "Here Comes The Sun", "The Beatles", ""),
    ("Here Comes The Sun - Remastered 2009", "The Beatles", "Here Comes The Sun", "The Beatles", "Remastered 2009"),
    ("Here Comes The Sun - Remastered 2009", "The Beatles", "Here Comes The Sun (2009 Remaster)", "The Beatles", ""),
])
def test_the_same_recording_spelled_another_way_still_matches(want_title, want_artist, cand_title, cand_artist, version):
    cand = ms.Candidate("x", cand_title, cand_artist, None, SONG_MS, version=version)
    assert ms.identity_matches(want_title, want_artist, SONG_MS, cand)


@pytest.mark.parametrize("want_title,want_artist,cand_title,cand_artist,version", [
    # The lead has to be among the credited, not only a guest.
    ("STAY", "The Kid LAROI, Justin Bieber", "STAY", "Justin Bieber", ""),
    # Someone who is not in the wanted credit at all.
    ("Peaches", "Justin Bieber, Daniel Caesar", "Peaches", "Justin Bieber, Someone Else", ""),
    # A version the catalogue keeps apart from the title is still another version.
    ("Song", "Artist", "Song", "Artist", "Live at Wembley"),
    # A Japanese voicing mark is not an accent: か and が are different words.
    ("かき", "Artist", "がき", "Artist", ""),
])
def test_a_different_recording_still_does_not(want_title, want_artist, cand_title, cand_artist, version):
    cand = ms.Candidate("x", cand_title, cand_artist, None, SONG_MS, version=version)
    assert not ms.identity_matches(want_title, want_artist, SONG_MS, cand)


def test_the_search_sends_the_bare_title_and_the_lead_artist():
    assert ms.search_query("Peaches (feat. Daniel Caesar & Giveon)", "Justin Bieber, Daniel Caesar, GIVĒON") \
        == "Peaches Justin Bieber"
    assert ms.search_query("Here Comes The Sun - Remastered 2009", "The Beatles") == "Here Comes The Sun The Beatles"
    addon = FakeAddon(tracks=[])
    with client_for(addon) as c:
        ms.resolve("Peaches (feat. Daniel Caesar & Giveon)", "Justin Bieber, Daniel Caesar, GIVĒON", SONG_MS,
                   sources=[source(addon)], client=c)
    searched = [r for r in addon.requests if r.url.path.endswith("/search")]
    assert parse_qs(searched[0].url.query.decode())["q"] == ["Peaches Justin Bieber"]


def test_a_manifest_default_never_overwrites_the_users_own_url_parameters():
    url = ms.endpoint("https://a.test/?token=SECRET&a=1&a=2", ["search"], {"q": "x"}, {"token": "", "region": "us"})
    query = parse_qsl_list(url)
    assert ("token", "SECRET") in query and ("token", "") not in query
    assert ("a", "1") in query and ("a", "2") in query
    assert ("region", "us") in query and ("q", "x") in query


def parse_qsl_list(url: str) -> list[tuple[str, str]]:
    from urllib.parse import parse_qsl

    return parse_qsl(urlparse(url).query, keep_blank_values=True)


@pytest.mark.parametrize("settings_value", [{"key": "quality"}, 5, "x", [{"key": "quality", "options": {"a": 1}}]])
def test_a_manifest_of_an_odd_shape_is_read_without_crashing(settings_value):
    m = ms.parse_manifest(json.dumps({"id": "x", "settings": settings_value}))
    assert m.id == "x"


def test_absurdly_nested_json_is_a_bad_reply_not_a_crash():
    with pytest.raises(ms.SourceError):
        ms.parse_manifest("[" * 100_000)


def test_a_redirect_may_stay_on_the_addon_but_not_change_port_or_drop_to_http(monkeypatch):
    monkeypatch.setattr(ms, "resolves_public", lambda host: False)
    lan = ms.origin("http://192.168.1.20:8787/")
    assert ms._allowed_hop("http://192.168.1.20:8787/stream/x", lan)
    assert not ms._allowed_hop("http://192.168.1.20:6379/", lan)
    public = ms.origin("https://addon.test/")
    assert ms._allowed_hop("https://addon.test/stream/x", public)
    assert not ms._allowed_hop("http://addon.test/stream/x", public)


def test_a_download_shorter_than_its_content_length_is_refused(tmp_path):
    body = flac_bytes(pad=100_000)

    class Short(httpx.SyncByteStream):
        def __iter__(self):
            yield body[:50_000]

    def handler(request):
        return httpx.Response(200, headers={"Content-Length": str(len(body))}, stream=Short())

    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        with pytest.raises(ms.SourceError, match="cut short"):
            ms.download(_resolved(FakeAddon()), tmp_path / "song.flac", expected_ms=SONG_MS, client=c)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.skipif(__import__("shutil").which("ffmpeg") is None, reason="needs ffmpeg, as in the Docker image")
def test_a_flac_cut_short_with_no_content_length_is_caught_by_decoding_it(tmp_path, monkeypatch):
    import subprocess

    monkeypatch.setattr(ms, "decoded_ms", ms._ffmpeg_decoded_ms)  # the real decoder, on a real file
    made = tmp_path / "made"
    made.mkdir()
    real = made / "full.flac"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=20",
                    "-ac", "2", "-ar", "44100", str(real)], check=True)
    data = real.read_bytes()
    out = tmp_path / "out"
    out.mkdir()
    resolved = ms.Resolved("https://cdn.addon.test/t.flac", "a", "Addon", 16, 44_100, 20_000)

    def serving(payload: bytes) -> httpx.Client:
        class NoLength(httpx.SyncByteStream):
            def __iter__(self):
                yield payload

        return httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, stream=NoLength())))

    with serving(data[: len(data) // 2]) as c:
        with pytest.raises(ms.SourceError, match="incomplete"):
            ms.download(resolved, out / "song.flac", expected_ms=20_000, client=c)
    assert list(out.iterdir()) == []
    with serving(data) as c:
        ms.download(resolved, out / "song.flac", expected_ms=20_000, client=c)
    assert [p.name for p in out.iterdir()] == ["song.flac"]


def test_a_featured_artist_in_the_title_does_not_hide_the_lossy_copy():
    # Real yt-dlp shapes for this song (2026.06.09): the flat search keeps the
    # guests in the title, the full lookup moves them into `artists`.
    meta = mf.TrackMeta("Peaches (feat. Daniel Caesar & Giveon)", "Justin Bieber, Daniel Caesar, GIVĒON",
                        None, None, 198_000)
    yt = FakeYtDlp({"real": {"title": "Peaches (feat. Daniel Caesar & Giveon)", "track": "Peaches",
                             "artists": ["Justin Bieber", "Daniel Caesar", "Giveon"], "duration": 198,
                             "album": "Justice"}})
    assert mf.find_lossy(meta, run=yt)["id"] == "real"


def test_a_missing_yt_dlp_is_named_as_the_reason(tmp_path, monkeypatch):
    from backend.core.app_settings import update_settings

    update_settings({"music_lossy_fallback": True})
    monkeypatch.setattr(mf, "track_meta", lambda *a, **k: META)

    def no_ytdlp(cmd, **kwargs):
        raise FileNotFoundError(cmd[0])

    with pytest.raises(mf.MusicFetchError) as e:
        mf.fetch_track("https://open.spotify.com/track/x", tmp_path, run=no_ytdlp)
    assert "yt-dlp is not installed" in str(e.value)


def test_a_lossy_download_that_fails_leaves_nothing_and_keeps_the_reasons(tmp_path, monkeypatch):
    from backend.core.app_settings import update_settings
    from backend.core.localize_media import LocalizeError

    update_settings({"music_lossy_fallback": True})
    monkeypatch.setattr(mf, "track_meta", lambda *a, **k: META)

    def half_then_fail(vid, out_template):
        Path(out_template.replace("%(ext)s", "m4a")).write_bytes(b"partial")  # --no-part leaves this
        raise LocalizeError("yt-dlp failed: HTTP Error 403")

    with pytest.raises(mf.MusicFetchError) as e:
        mf.fetch_track("https://open.spotify.com/track/x", tmp_path, run=FakeYtDlp({"real": _song()}),
                       lossy_fetch=half_then_fail)
    assert str(e.value).startswith("Nothing fetched:") and "lossy download failed (LocalizeError)" in str(e.value)
    assert list(tmp_path.iterdir()) == []


def test_a_file_another_job_set_meanwhile_is_not_overwritten(api, tmp_path, monkeypatch):
    import asyncio
    import uuid as _uuid

    from backend.api import ingest
    from backend.db.database import AsyncSessionLocal
    from backend.db.models import Memo

    memo_id = str(_uuid.uuid4())
    other = _flac_in_library(f"{memo_id}-other-job.flac")
    ours = tmp_path / "ours.m4a"
    ours.write_bytes(b"lossy")

    async def seed():
        async with AsyncSessionLocal() as db:
            db.add(Memo(id=memo_id, type="audio", title="Blinding Lights", localize_status="processing",
                        source_url="https://open.spotify.com/track/x"))
            await db.commit()

    asyncio.run(seed())
    box: dict = {}

    def fetch_while_another_job_lands(url, dest_dir, **kw):
        async def other_job():
            async with AsyncSessionLocal() as db:
                m = await db.get(Memo, memo_id)
                m.file_path = str(other)
                await db.commit()

        asyncio.run_coroutine_threadsafe(other_job(), box["loop"]).result(10)
        return {"path": str(ours), "type": "audio", "filename": ours.name, "title": "Blinding Lights",
                "artist": "The Weeknd", "album": None, "cover": None, "lossless": False,
                "label": "lossy M4A from YouTube Music"}

    monkeypatch.setattr(mf, "fetch_track", fetch_while_another_job_lands)

    async def drive():
        box["loop"] = asyncio.get_running_loop()
        await ingest._localize_music_track(memo_id, "https://open.spotify.com/track/x", "default")
        async with AsyncSessionLocal() as db:
            return (await db.get(Memo, memo_id)).file_path

    try:
        assert asyncio.run(drive()) == str(other)
        assert not ours.exists()
    finally:
        other.unlink(missing_ok=True)


def test_an_apple_track_missing_from_its_album_page_is_not_swapped_for_track_one(monkeypatch):
    # Its title and length now steer the music fetcher, so track 1 standing in
    # for the one asked for would fetch a different song.
    from backend.core import apple_music
    from backend.core.spotiflac import SpotiFlacError

    def item(adam_id, title):
        return {"id": adam_id, "title": title, "artistName": "Artist", "duration": 200_000,
                "contentDescriptor": {"identifiers": {"storeAdamID": adam_id}}}

    album = {"sections": [{"itemKind": "trackLockup", "items": [item("1", "First"), item("2", "Second")]}]}
    single = {"sections": [{"itemKind": "trackLockup", "items": [item("9", "Only")]}]}
    url = "https://music.apple.com/us/album/x/100?i=3"
    monkeypatch.setattr(apple_music, "_serialized", lambda client, u: album)
    with pytest.raises(SpotiFlacError):
        apple_music.apple_track_meta(None, url)
    monkeypatch.setattr(apple_music, "_serialized", lambda client, u: {"sections": [
        {"itemKind": "trackLockup", "items": [item("1", "First"), item("3", "Third")]}]})
    assert apple_music.apple_track_meta(None, url)["title"] == "Third"
    monkeypatch.setattr(apple_music, "_serialized", lambda client, u: single)
    assert apple_music.apple_track_meta(None, url)["title"] == "Only"  # a one-track page stands in
