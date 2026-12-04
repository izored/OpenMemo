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


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    from backend.core.app_settings import set_music_sources, update_settings

    # Made-up test hosts have no DNS; treat them as public, except the one
    # test that proves a private address is refused (it overrides this).
    monkeypatch.setattr(ms, "resolves_public", lambda host: True)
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


@pytest.mark.parametrize("url", ["http://127.0.0.1:8787/", "http://localhost/", "http://192.168.1.20/"])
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
            track("remix", title="Blinding Lights", album="Blinding Lights (Remix)"),
            track("cover", artist="Tribute Band"),
            track("radio-edit", seconds=170.0),
            track("real"),
        ],
        files={tid: flac_bytes() for tid in ("karaoke", "remix", "cover", "radio-edit", "real")},
    )
    with client_for(addon) as c:
        found = ms.resolve("Blinding Lights", "The Weeknd", SONG_MS, sources=[source(addon)], client=c)
    assert [urlparse(r.url).path for r in found] == ["/real.flac"]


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
