"""SoundCloud know-how: link shapes, polite settings, and errors in plain words.

Small helpers only; server.py does the actual downloading (through yt-dlp).
"""

from __future__ import annotations

import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

HOST = "soundcloud.com"
EMBED_HOSTS = {"w." + HOST, "player." + HOST, "p." + HOST}
API_HOSTS = {"api." + HOST, "api-v2." + HOST}

# /someone/<tab> is a list of things, not a track called "likes"
TABS = {"tracks", "popular-tracks", "albums", "sets", "reposts", "likes",
        "spotlight", "comments"}
# first path pieces that are soundcloud's own pages, not people
SITE_PAGES = {"discover", "you", "search", "stream", "feed", "upload", "charts",
              "pages", "settings", "messages", "notifications", "stations"}
# says where a link was copied from, never what it points at
JUNK = {"si", "ref", "in", "in_system_playlist", "p", "c", "fbclid", "gclid", "igshid"}

# only the real thing: no 30 second previews
FULL_SONG = "bestaudio[format_id!*=preview]/best[format_id!*=preview]"

PREVIEW = "soundcloud only gives a 30 second preview of this one (it's a go+ track)"


# ---------------------------------------------------------------------- links

def _split(url: str) -> urllib.parse.SplitResult | None:
    url = url.strip()
    if not re.match(r"^[a-z][a-z0-9+.-]*:", url, re.I):
        url = "https://" + url.lstrip("/")
    try:
        parts = urllib.parse.urlsplit(url)
        _ = parts.hostname  # raises on nonsense like "http://["
    except ValueError:
        return None
    return parts if parts.scheme in ("http", "https") else None


def _host(parts: urllib.parse.SplitResult) -> str:
    return (parts.hostname or "").rstrip(".")


def _ours(host: str) -> bool:
    return host == HOST or host.endswith("." + HOST)


def is_soundcloud(url: str) -> bool:
    parts = _split(url)
    return bool(parts) and _ours(_host(parts))


def _embedded(parts: urllib.parse.SplitResult) -> str | None:
    """The link inside a w.soundcloud.com/player/?url=... embed."""
    query = urllib.parse.parse_qs(parts.query)
    inner = (query.get("url") or [""])[0]
    if not inner or not is_soundcloud(inner):
        return None
    inner_parts = _split(inner)
    if _host(inner_parts) in EMBED_HOSTS:
        return None  # an embed of an embed is somebody being silly
    token = (query.get("secret_token") or [""])[0]
    if token and "secret_token=" not in inner_parts.query:
        extra = urllib.parse.urlencode({"secret_token": token})
        inner_parts = inner_parts._replace(
            query="&".join(filter(None, [inner_parts.query, extra])))
    return urllib.parse.urlunsplit(inner_parts)


def clean_url(url: str) -> str:
    """Same link, minus tracking, in the exact shape yt-dlp recognises."""
    parts = _split(url)
    if not parts or not _ours(_host(parts)):
        return url
    host = _host(parts)
    if host in EMBED_HOSTS:
        inner = _embedded(parts)
        return clean_url(inner) if inner else url
    if host in ("www." + HOST, "m." + HOST):
        host = HOST

    # a trailing slash or #t=1:30 is enough to make yt-dlp miss a track link
    path = re.sub(r"/{2,}", "/", parts.path).rstrip("/")
    if host in API_HOSTS:
        # .../tracks/soundcloud:tracks:123 is only recognised with the colons escaped
        path = path.replace(":", "%3A")

    token, keep = "", []
    for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True):
        if key == "secret_token":
            token = value
        elif key.lower() not in JUNK and not key.lower().startswith("utm_"):
            keep.append((key, value))
    if token and host == HOST:
        # on normal pages yt-dlp only reads the secret from the path
        if not re.search(r"/s-[\w-]+$", path):
            path += "/" + urllib.parse.quote(token, safe="")
    elif token:
        keep.insert(0, ("secret_token", token))  # has to come first
    return urllib.parse.urlunsplit(
        ("https", host, path, urllib.parse.urlencode(keep), ""))


def is_collection(url: str) -> bool:
    """Sets, albums, profiles, likes... Short links say no until expand()ed."""
    parts = _split(url)
    if not parts or not _ours(_host(parts)):
        return False
    host = _host(parts)
    if host in EMBED_HOSTS:
        inner = _embedded(parts)
        return bool(inner) and is_collection(inner)
    path = [p for p in parts.path.split("/") if p]
    if not path:
        return False
    if host in API_HOSTS:
        return path[0] in ("playlists", "users")
    if host not in (HOST, "www." + HOST, "m." + HOST):
        return False  # on.soundcloud.com and friends: can't tell from here
    if path[0] == "stations":
        return True
    if len(path) == 1:
        return path[0] not in SITE_PAGES
    if path[1] in TABS:
        return True
    # /user/track/recommended and co. list other tracks; /s-abc is a secret link
    return len(path) > 2 and path[2] in ("recommended", "albums", "sets")


class _StayPut(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def expand(url: str, timeout: float = 8) -> str:
    """Follow an on.soundcloud.com short link (network!). Anything else, or any
    trouble, gives the link back as it was. Never leaves soundcloud."""
    opener = urllib.request.build_opener(_StayPut)
    here = url
    for _ in range(4):
        parts = _split(here)
        if not parts or _host(parts) != "on." + HOST:
            break
        # rebuilt from the checked host, so no odd ports or logins sneak along
        ask = urllib.parse.urlunsplit(
            ("https", "on." + HOST, parts.path, parts.query, ""))
        try:
            req = urllib.request.Request(ask, headers={"User-Agent": "Mozilla/5.0"})
            opener.open(req, timeout=timeout).close()
            return url  # no redirect: nothing to learn
        except urllib.error.HTTPError as e:
            target = e.headers.get("Location")
            e.close()
            if not target:
                return url
            here = urllib.parse.urljoin(ask, target)
        except (OSError, ValueError):
            return url
    return clean_url(here) if here != url and is_soundcloud(here) else url


# --------------------------------------------------------------------- yt-dlp

def _wait(collection: bool):
    # soundcloud allows roughly 600 requests per 10 minutes, so a short pause
    # frees up a little room and hammering only digs deeper
    steps = (10, 25, 45) if collection else (5, 15)
    return lambda n: steps[min(int(n), len(steps) - 1)]


class _Listener:
    """Passes yt-dlp's messages on, remembering "log in to get the original"."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.login = False

    def warning(self, msg: str, *args: Any, **kw: Any) -> None:
        if "original download format is only available" in msg.lower():
            self.login = True
        if self.inner:
            self.inner.warning(msg, *args, **kw)

    def __getattr__(self, name: str) -> Any:  # debug, info, error
        if self.inner:
            return getattr(self.inner, name)
        return lambda *args, **kw: None


def tune(opts: dict[str, Any], collection: bool) -> None:
    """Adjust finished yt-dlp options for soundcloud. Call it last."""
    looking = bool(opts.get("extract_flat"))  # just /api/info, no download

    # with audio only there is no picture to pick or container to merge. The
    # artist's own upload sorts first by itself whenever soundcloud offers it.
    if not looking:
        opts["format"] = FULL_SONG
        opts.pop("merge_output_format", None)
        pps = [p for p in opts.get("postprocessors") or []
               if p.get("key") != "FFmpegVideoRemuxer"]
        if not pps:  # "auto" mode: still a song, so give it its tags and cover
            pps = [{"key": "FFmpegMetadata", "add_metadata": True}]
            opts["writethumbnail"] = True  # server.py embeds it
        opts["postprocessors"] = pps

    opts["extractor_retries"] = 3 if collection else 2
    opts["retry_sleep_functions"] = {
        **(opts.get("retry_sleep_functions") or {}), "extractor": _wait(collection)}
    opts["socket_timeout"] = opts.get("socket_timeout") or 20

    if collection and not looking:
        opts["noplaylist"] = False
        opts["ignoreerrors"] = True  # one bad track shouldn't sink the rest
        # a track costs about 5 requests; this keeps a long set under the limit
        opts["sleep_interval_requests"] = 0.5
        # don't save the playlist's own picture: when every track fails it would
        # be the only file left and look like a finished download
        opts["allow_playlist_files"] = False

    listener = opts["logger"] = _Listener(opts.get("logger"))
    before = opts.get("match_filter")

    # yt-dlp shows every track to this filter, so it can carry the note along
    def look(info: dict[str, Any], incomplete: Any = False) -> Any:
        if listener.login and info.get("formats"):
            listener.login = False
            info["original_needs_login"] = True
        if not before:
            return None
        try:
            return before(info, incomplete=incomplete)
        except TypeError:  # older one-argument filters
            return None if incomplete else before(info)

    opts["match_filter"] = look


def info_note(info: dict[str, Any]) -> str | None:
    """A remark worth showing before the download starts."""
    if not info or info.get("entries") is not None:
        return None
    formats = info.get("formats") or []
    if formats and all("preview" in str(f.get("format_id")) for f in formats):
        return PREVIEW + ", so there's no full song to download"
    if info.get("original_needs_login"):
        return ("this is the streaming version. the artist also shares the original "
                "file, but only with people who are signed in: pick your browser under "
                "cookies in settings to get that one")
    return None


# --------------------------------------------------------------------- errors

def is_rate_limited(msg: str) -> bool:
    return bool(re.search(r"http error 429|too many requests|rate limit", msg, re.I))


def explain(msg: str) -> str | None:
    """Plain words for an error from a soundcloud link, or None if it's news to us."""
    msg = re.sub(r"\x1b\[[0-9;]*m", "", msg or "").strip()
    low = re.sub(r"^error:\s*", "", msg.lower())
    # "[youtube] ..." isn't ours. "[generic]" can be: short links start there
    who = re.match(r"\[([\w:+.-]+)\]\s*([^\s:]*)", low)
    if who and not who[1].startswith(("soundcloud", "generic")):
        return None
    page = who[2] if who else ""
    if who:
        low = low[who.end():]  # a track may well be called "private-404"

    def has(*bits: str) -> bool:
        return any(b in low for b in bits)

    if "cookie" in low and has("could not", "failed to", "unable to"):
        return None  # server.py explains cookie trouble better

    if is_rate_limited(low):
        return ("soundcloud says we're asking too often (it allows about 600 requests "
                "per 10 minutes). wait ten minutes or so and try again")
    if has("drm"):
        return ("this one is a go+ track: soundcloud only streams it encrypted, so "
                "there's no file to download")
    if has("requested format is not available", "preview"):
        return PREVIEW + ", so there's no full song to download"
    if has("geo restriction", "geo-restrict", "not available from your location",
           "not available in your country"):
        return "the artist or label has blocked this track in your country"
    if has("no video formats found"):
        return ("soundcloud lists this track but offers nothing to play. it may be "
                "blocked, unreleased or still being processed")
    if has("client id"):
        return ("couldn't get into soundcloud: it probably changed something on its "
                "site. try again in a minute, and if it keeps happening run update.bat")
    if has("http error 404", "http error 410"):
        if page.endswith("/popular-tracks"):
            return ("the popular tracks page can't be read. use the artist's /tracks "
                    "page instead")
        if page.startswith("discover/sets/"):
            return ("soundcloud can't find that playlist. it has expired, or it was made for "
                    "one person's account and can't be opened without signing in")
        if page.split("/")[0] in SITE_PAGES:
            return ("that's one of soundcloud's own pages, not a song. open the track, "
                    "playlist or profile you want and copy that link")
        return ("soundcloud can't find that. it was removed, the link has a typo, or "
                "it's private (private tracks need the full share link, the one "
                "ending in /s-...)")
    if has("private", "http error 401"):
        return ("this one is private. ask for the full share link (it ends in /s-...), "
                "or pick a browser you're signed in with under cookies in settings")
    if has("http error 403"):
        return ("soundcloud refused the request. try again in a few minutes, or pick a "
                "browser you're signed in with under cookies in settings")
    if re.search(r"http error 5\d\d", low):
        return "soundcloud is having trouble right now. try again in a few minutes"
    if has("timed out", "timeout", "handshake", "ssl:", "connection reset",
           "connection aborted", "connection refused", "remote end closed",
           "getaddrinfo", "failed to resolve", "name resolution", "network is unreachable",
           "failed to perform", "forcibly closed", "incompleteread"):
        return "couldn't reach soundcloud, the connection dropped. check your internet and try again"
    return None
