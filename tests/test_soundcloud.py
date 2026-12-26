"""Offline checks for soundcloud.py."""

import sys
import urllib.error
from pathlib import Path

import pytest
import yt_dlp
from yt_dlp.extractor import soundcloud as ydl_sc

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import soundcloud as sc  # noqa: E402

SC = "https://soundcloud.com"


@pytest.mark.parametrize("url, yes", [
    (SC + "/a/b", True), ("soundcloud.com/a/b", True), ("HTTPS://M.SoundCloud.com/a", True),
    ("https://on.soundcloud.com/xyz", True), ("https://w.soundcloud.com/player/?url=x", True),
    ("https://api.soundcloud.com/tracks/1", True),
    ("https://notsoundcloud.com/a", False), ("https://soundcloud.com.evil.com/a", False),
    ("https://soundcloud.com@evil.com/a", False), ("https://evil.com/soundcloud.com", False),
    ("https://evil.com/?u=https://soundcloud.com/a", False),
    ("ftp://soundcloud.com/a", False), ("http://[", False), ("", False),
])
def test_is_soundcloud(url, yes):
    assert sc.is_soundcloud(url) is yes


@pytest.mark.parametrize("url, want", [
    (SC + "/a/b?si=1&utm_source=x&in=a/sets/c&ref=clipboard&p=a&c=1", SC + "/a/b"),
    ("http://m.soundcloud.com/a/b/", SC + "/a/b"),
    ("soundcloud.com/a/b#t=1:30", SC + "/a/b"),
    (SC + "/a/b/s-Ab_c?si=9", SC + "/a/b/s-Ab_c"),
    (SC + "/a/sets/x/s-Abc?si=9", SC + "/a/sets/x/s-Abc"),
    (SC + "/a/b?secret_token=s-Abc", SC + "/a/b/s-Abc"),
    (SC + "/a/b/s-Abc?secret_token=s-Abc", SC + "/a/b/s-Abc"),
    (SC + "/discover/sets/charts-top:all-music:de", SC + "/discover/sets/charts-top:all-music:de"),
    ("https://api.soundcloud.com/tracks/1?utm_a=1&secret_token=s-A",
     "https://api.soundcloud.com/tracks/1?secret_token=s-A"),
    ("https://on.soundcloud.com/AbC12", "https://on.soundcloud.com/AbC12"),
    ("https://w.soundcloud.com/player/?url=https%3A//api.soundcloud.com/playlists/9"
     "&color=ff&secret_token=s-Z", "https://api.soundcloud.com/playlists/9?secret_token=s-Z"),
    ("https://w.soundcloud.com/player/?url=https%3A//evil.com/x",
     "https://w.soundcloud.com/player/?url=https%3A//evil.com/x"),
    ("https://youtu.be/x?si=keep", "https://youtu.be/x?si=keep"),
])
def test_clean_url(url, want):
    assert sc.clean_url(url) == want
    assert sc.clean_url(want) == want


@pytest.mark.parametrize("path, yes", [
    ("/u/track", False), ("/u/track/s-abc", False), ("/u/track?in=u/sets/x", False),
    ("/u/sets/x", True), ("/u/sets/x/s-abc", True), ("/u", True), ("/u/", True),
    ("/u/likes", True), ("/u/reposts", True), ("/u/tracks", True), ("/u/albums", True),
    ("/u/popular-tracks", True), ("/discover/sets/weekly::x", True),
    ("/u/track/recommended", True), ("/stations/track/u/t", True),
    ("/", False), ("/discover", False),
])
def test_is_collection(path, yes):
    assert sc.is_collection(SC + path) is yes


def test_is_collection_other_hosts():
    embed = "https://w.soundcloud.com/player/?url=https%3A//api.soundcloud.com/"
    assert sc.is_collection(embed + "playlists/9")
    assert not sc.is_collection(embed + "tracks/9")
    assert sc.is_collection("https://api.soundcloud.com/users/9")
    assert not sc.is_collection("https://on.soundcloud.com/xyz")
    assert not sc.is_collection("https://notsoundcloud.com/u/sets/x")


@pytest.mark.parametrize("url, ie", [
    (SC + "/a/b/", "Soundcloud"), (SC + "/a/b#t=1", "Soundcloud"),
    (SC + "/a/b?secret_token=s-A", "Soundcloud"),
    ("https://api.soundcloud.com/tracks/1?x=1&secret_token=s-A", "Soundcloud"),
    ("https://api.soundcloud.com/tracks/soundcloud:tracks:1?secret_token=s-A", "Soundcloud"),
    ("https://w.soundcloud.com/player/?url=https%3A//api.soundcloud.com/tracks/"
     "soundcloud%3Atracks%3A1&secret_token=s-Z", "Soundcloud"),
    ("https://api.soundcloud.com/playlists/soundcloud:playlists:9?secret_token=s-Z",
     "SoundcloudPlaylist"),
    (SC + "/a/sets/x/s-A/", "SoundcloudSet"), (SC + "/a/likes/", "SoundcloudUser"),
    ("https://w.soundcloud.com/player/?url=https%3A//api.soundcloud.com/playlists/9"
     "&secret_token=s-Z", "SoundcloudPlaylist"),
])
def test_cleaned_links_match_ytdlp(url, ie):
    cls = getattr(ydl_sc, ie + "IE")
    m = cls._match_valid_url(sc.clean_url(url))
    assert m
    if "s-" in url:
        assert (m.groupdict().get("token") or m.groupdict().get("secret_token")).startswith("s-")


def fmt(fid, ext="m4a", **kw):
    return {"format_id": fid, "url": "https://x.test/" + fid, "ext": ext, "vcodec": "none", **kw}


HLS = fmt("hls_aac_160k", quality=0, abr=160)
MP3 = fmt("http_mp3_128k", "mp3", quality=-1, abr=128)
SNIP = fmt("http_mp3_0_1_preview", "mp3", quality=-1, abr=128, preference=-10)
ORIG = fmt("download", "wav", quality=10)


def pick(formats, extra=None, **opts):
    opts = {"quiet": True, "simulate": True, "cachedir": False,
            "format": "bestvideo+bestaudio/best", **opts}
    sc.tune(opts, False)
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.process_ie_result({
            "id": "1", "title": "t", "extractor": "soundcloud", "webpage_url": SC + "/a/b",
            "thumbnails": [{"url": "https://x.test/c.jpg"}],
            "formats": [dict(f) for f in formats], **(extra or {})}, download=False)


def test_best_real_quality_wins():
    assert pick([MP3, HLS, SNIP])["format_id"] == "hls_aac_160k"
    assert pick([MP3, HLS, ORIG])["format_id"] == "download"


def test_preview_refused_and_explained():
    with pytest.raises(yt_dlp.utils.YoutubeDLError) as e:
        pick([SNIP])
    assert "30 second preview" in sc.explain(str(e.value))


def test_info_can_still_look_at_a_preview():
    info = pick([SNIP], extract_flat="in_playlist", format="best")
    assert "30 second preview" in sc.info_note(info)


def test_tune_single_and_collection():
    one = {"noplaylist": True, "ignoreerrors": False}
    sc.tune(one, False)
    assert one["noplaylist"] and not one["ignoreerrors"]
    assert "sleep_interval_requests" not in one
    many = {"noplaylist": True, "ignoreerrors": False}
    sc.tune(many, True)
    assert many["ignoreerrors"] is True and many["noplaylist"] is False
    assert many["allow_playlist_files"] is False
    for opts, most in ((one, 30), (many, 90)):
        nap = opts["retry_sleep_functions"]["extractor"]
        assert sum(nap(n=n) for n in range(opts["extractor_retries"])) <= most


def test_songs_get_tags_even_in_auto_mode():
    auto = {"merge_output_format": "webm", "postprocessors": [{"key": "FFmpegVideoRemuxer"}]}
    sc.tune(auto, False)
    assert [p["key"] for p in auto["postprocessors"]] == ["FFmpegMetadata"]
    assert auto["writethumbnail"] and "merge_output_format" not in auto
    wav = {"writethumbnail": False, "postprocessors": [
        {"key": "FFmpegExtractAudio", "preferredcodec": "wav"}, {"key": "FFmpegMetadata"}]}
    sc.tune(wav, False)
    assert len(wav["postprocessors"]) == 2 and not wav["writethumbnail"]


def test_keeps_existing_logger_and_filter():
    said = []

    class Log:
        def debug(self, m): said.append(m)
        warning = error = debug

    opts = {"logger": Log(), "match_filter": lambda i, incomplete=False: "nope"}
    sc.tune(opts, False)
    opts["logger"].error("boom")
    opts["logger"].warning("Original download format is only available for registered users")
    assert len(said) == 2
    info = {"formats": [HLS], "ext": "m4a"}
    assert opts["match_filter"](info, incomplete=True) == "nope"
    assert "signed in" in sc.info_note(info)


@pytest.mark.parametrize("msg, bit", [
    ("ERROR: [soundcloud] 1: This video is DRM protected", "go+"),
    ("ERROR: [soundcloud] 1: Requested format is not available. Use --list-formats", "preview"),
    ("ERROR: [soundcloud] a/b: Unable to download JSON metadata: HTTP Error 404: Not Found", "removed"),
    ("ERROR: [soundcloud] a/popular-tracks: HTTP Error 404: Not Found", "/tracks"),
    ("ERROR: [soundcloud:user] you: HTTP Error 404: Not Found", "own pages"),
    ("ERROR: [soundcloud:set] discover/sets/weekly::x: HTTP Error 404: Not Found", "made for"),
    ("\x1b[0;31mERROR:\x1b[0m [soundcloud] 1: HTTP Error 429: Too Many Requests", "too often"),
    ("ERROR: [soundcloud] 1: This video is not available from your location due to geo restriction", "country"),
    ("ERROR: [soundcloud] a/b: Unable to extract client id", "update.bat"),
    ("ERROR: [soundcloud] a/b: This track is private", "private"),
    ("ERROR: [soundcloud] a/b: HTTP Error 502: Bad Gateway", "having trouble"),
    ("ERROR: [soundcloud] a/b: _ssl.c:983: The handshake operation timed out", "reach"),
    ("ERROR: [generic] AbC: Unable to download webpage: HTTP Error 404: Not Found", "find"),
    ("ERROR: [soundcloud] a/private-drm-preview: HTTP Error 503: Busy", "having trouble"),
    ("ERROR: unable to download video data: HTTP Error 403: Forbidden", "refused"),
])
def test_explain(msg, bit):
    assert bit in sc.explain(msg)


def test_explain_leaves_the_rest_alone():
    assert sc.explain("ERROR: [youtube] x: HTTP Error 429") is None
    assert sc.explain("ERROR: Postprocessing: Conversion failed!") is None
    assert sc.explain("ERROR: could not copy Chrome cookie database") is None
    assert sc.explain("") is None


def test_info_note_quiet_when_fine():
    assert sc.info_note({"formats": [HLS, SNIP]}) is None
    assert sc.info_note({"entries": []}) is None


@pytest.mark.parametrize("target, want", [
    (SC + "/a/sets/x/s-Abc?si=1&utm_source=y", SC + "/a/sets/x/s-Abc"),
    ("https://evil.com/x", "https://on.soundcloud.com/xyz"),
    ("http://127.0.0.1/", "https://on.soundcloud.com/xyz"),
])
def test_expand_follows_only_to_soundcloud(monkeypatch, target, want):
    asked = []

    class Opener:
        def open(self, req, timeout):
            asked.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 302, "Found", {"Location": target}, None)

    monkeypatch.setattr(sc.urllib.request, "build_opener", lambda *a: Opener())
    assert sc.expand("https://on.soundcloud.com/xyz") == want
    assert asked == ["https://on.soundcloud.com/xyz"]


def test_expand_ignores_other_links():
    for url in (SC + "/a/b?si=1", "https://notsoundcloud.com/x", "http://["):
        assert sc.expand(url) == url
