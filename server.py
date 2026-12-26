"""downloading stuff is fun — paste a link, get the file.

Backend: FastAPI + yt-dlp (1800+ sites). Frontend: web/index.html.
Bind to localhost only unless you know what you're doing (see README).
"""

from __future__ import annotations

import http.client
import io
import ipaddress
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
import zipfile
from collections import deque
from pathlib import Path
from typing import Any, Callable, Literal

import yt_dlp
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

import soundcloud

ROOT = Path(__file__).parent
WEB = ROOT / "web"
WORK = Path(os.environ.get("INEEDIT_WORKDIR") or (Path(tempfile.gettempdir()) / "ineedit"))
WORK.mkdir(parents=True, exist_ok=True)

# how long a finished file sticks around before the janitor eats it
JOB_TTL = int(os.environ.get("INEEDIT_JOB_TTL", "3600"))
# concurrency leash (matters when the instance is public)
MAX_JOBS = int(os.environ.get("INEEDIT_MAX_JOBS", "4"))
MAX_PER_IP = int(os.environ.get("INEEDIT_MAX_PER_IP", "1"))
# unfinished jobs one visitor may have, waiting ones included
MAX_QUEUE = int(os.environ.get("INEEDIT_MAX_QUEUE", "20"))
# jobs waiting in line, everybody's together: visitor addresses can be made up
MAX_WAITING = max(1, int(os.environ.get("INEEDIT_MAX_WAITING", "500")))
# flaky network: how long to wait before the 2nd and 3rd try
RETRY_WAITS = (2, 6)
TRIES = len(RETRY_WAITS) + 1
# "you're asking too often" needs a real break, not a quick retry
LIMIT_WAITS = (30, 60)
# a plain download slower than this (bytes, seconds) is a dead one: 1 KB/s
SLOW = (60 * 1024, 60)
# biggest download we'll fetch (a whole playlist counts as one), in GB
MAX_SIZE = float(os.environ.get("INEEDIT_MAX_SIZE_GB", "4")) * 1024**3
# virus scanning: "auto" scans when a scanner exists, "required" refuses to
# serve anything unscanned, "off" skips it
SCAN_MODE = os.environ.get("INEEDIT_SCAN", "auto").lower()
# private/LAN addresses are refused by default — on a public instance letting
# people fetch 127.0.0.1 or 169.254.169.254 would hand them the server's guts
ALLOW_PRIVATE = os.environ.get("INEEDIT_ALLOW_PRIVATE", "").lower() in ("1", "true", "yes")



def host_name(host: str) -> str:
    """The bare name in a Host header: no port, no brackets, no final dot."""
    if re.search(r"[@/?#]", host):
        return ""
    try:
        return (urllib.parse.urlsplit(f"//{host.strip()}").hostname or "").rstrip(".")
    except ValueError:
        return ""


# names this server answers to, e.g. "127.0.0.1,localhost". Stops a web page from
# reaching a local instance by pointing its own domain at it. Empty = any name
HOSTS = {host_name(h) for h in os.environ.get("INEEDIT_HOSTS", "").split(",")} - {""}

# a cookies.txt to use when no browser is picked
COOKIES_FILE = os.environ.get("INEEDIT_COOKIES_FILE", "").strip().strip('"')

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36")

app = FastAPI(title="downloading stuff is fun")

# let the browser extension talk to a local instance — extensions only, never
# ordinary web pages, or any site you visit could drive your downloader
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^(chrome|moz|safari-web)-extension://[\w-]+$",
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["*"],
)


class KnownHosts:
    """Turns away requests meant for a name that isn't ours (see HOSTS)."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if HOSTS and scope["type"] == "http":
            host = dict(scope["headers"]).get(b"host", b"").decode("latin-1")
            if host_name(host) not in HOSTS:
                no = JSONResponse({"detail": "this server doesn't go by that name"}, 403)
                return await no(scope, receive, send)
        await self.app(scope, receive, send)


app.add_middleware(KnownHosts)

jobs: dict[str, dict[str, Any]] = {}
jobs_lock = threading.Lock()
waiting: deque[tuple[str, str, "DownloadRequest"]] = deque()  # jobs in line, oldest first
running: dict[str, dict[str, Any]] = {}  # jobs holding a slot: {"who", "cancel"}


class Cancelled(yt_dlp.utils.DownloadCancelled):
    """The user stopped it. yt-dlp never swallows this kind."""
    msg = "cancelled"


class Refused(RuntimeError):
    """Our own no: retrying or trying another route won't change it."""


class TooBig(Refused):
    pass


class Stalled(TimeoutError):
    """Hardly anything was coming in. Worth another try, but not another route."""


# ---------------------------------------------------------------- yt-dlp glue

def base_opts() -> dict[str, Any]:
    return {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "restrictfilenames": False,
        "windowsfilenames": True,
        "retries": 5,
        "fragment_retries": 10,
        "concurrent_fragment_downloads": 5,
        "ignoreerrors": False,
        "socket_timeout": 20,
        "hls_prefer_native": True,  # ffmpeg would fetch streams behind our back
    }


def with_cookies(opts: dict[str, Any], browser: str | None) -> dict[str, Any]:
    """Optionally pull cookies from a local browser (age-gated / private media)."""
    if browser and browser != "none":
        opts["cookiesfrombrowser"] = (browser,)
    elif COOKIES_FILE:
        # hand over a copy: yt-dlp writes cookies back, and jobs run side by side
        try:
            text = Path(COOKIES_FILE).read_text(encoding="utf-8-sig", errors="replace")
            opts["cookiefile"] = io.StringIO(text)
        except OSError as e:
            print(f"  can't read INEEDIT_COOKIES_FILE, going without: {e}")
    return opts


class EmbedThumbnailPP(yt_dlp.postprocessor.EmbedThumbnailPP):
    """A cover that won't embed is no reason to lose the song."""

    def run(self, info: dict[str, Any]) -> Any:
        try:
            return super().run(info)
        except Cancelled:
            raise
        except Exception:  # noqa: BLE001
            return [], info


# the youtube token helper is the one local address yt-dlp may talk to
POT_URL = "http://127.0.0.1:4416/"


def open_ydl(opts: dict[str, Any]) -> Any:
    """A YoutubeDL that embeds covers gently and keeps off the private network."""
    if isinstance(opts.get("cookiefile"), io.StringIO):
        # yt-dlp empties and rewrites it, and a job may open more than one ydl
        opts = {**opts, "cookiefile": io.StringIO(opts["cookiefile"].getvalue())}
    ydl = yt_dlp.YoutubeDL(opts)

    plain_name = ydl.prepare_filename

    def prepare_filename(info: dict[str, Any], *args: Any, **kw: Any) -> str:
        if info.get("title"):
            info["title"] = whole_chars(info["title"])  # yt-dlp trips over half an emoji
        folder, name = os.path.split(plain_name(info, *args, **kw))
        return os.path.join(folder, dodge_reserved(name))

    ydl.prepare_filename = prepare_filename

    if opts.get("writethumbnail"):
        ydl.add_post_processor(EmbedThumbnailPP(ydl))
    if ALLOW_PRIVATE:
        return ydl
    # this backend follows redirects by itself, past guard_ytdlp_redirects
    ydl._request_director.handlers.pop("Requests", None)

    plain_open = ydl.urlopen
    seen: dict[str, bool] = {}

    def check(url: str) -> None:
        if not url or url.startswith((POT_URL, "data:")):
            return
        if not re.match(r"^https?://", url, re.I):  # ftp, ws...
            raise Refused("that link leads to a kind of address we don't fetch from")
        host = urllib.parse.urlparse(url).netloc
        if host not in seen:
            seen[host] = host_is_public(url)
        if not seen[host]:
            raise Refused("that link leads to a private network")

    def urlopen(req: Any) -> Any:
        if isinstance(req, str):
            req = yt_dlp.networking.Request(req)  # tidies the address, like "//host/x"
        check(getattr(req, "url", None) or "")
        resp = plain_open(req)
        check(getattr(resp, "url", None) or "")  # where redirects ended up
        return resp

    ydl.urlopen = urlopen
    return ydl


def build_format(mode: str, quality: str, audio_format: str, video_format: str) -> dict[str, Any]:
    """Translate the UI's three knobs into yt-dlp options."""
    opts: dict[str, Any] = {}

    if mode == "audio":
        opts["format"] = "bestaudio/best"
        pp: list[dict[str, Any]] = []
        if audio_format != "best":
            pp.append({
                "key": "FFmpegExtractAudio",
                "preferredcodec": audio_format,
                "preferredquality": "0" if audio_format in ("mp3", "m4a") else None,
            })
        pp.append({"key": "FFmpegMetadata", "add_metadata": True})
        opts["postprocessors"] = pp
        # wav and friends can't hold a cover; for the rest open_ydl embeds it
        opts["writethumbnail"] = audio_format in ("best", "mp3", "m4a", "opus", "vorbis", "flac")
        return opts

    height = "" if quality in ("max", "best") else f"[height<={quality}]"
    if mode == "mute":
        opts["format"] = f"bestvideo{height}/best{height}/best"
    else:  # auto = video + audio
        opts["format"] = (
            f"bestvideo{height}+bestaudio/best{height}/best"
        )
    if video_format != "auto":
        opts["merge_output_format"] = video_format
        opts["postprocessors"] = [{"key": "FFmpegVideoRemuxer", "preferedformat": video_format}]
    else:
        opts["merge_output_format"] = "mp4"
    return opts


def pick_thumb(info: dict[str, Any]) -> str | None:
    if info.get("thumbnail"):
        return info["thumbnail"]
    thumbs = info.get("thumbnails") or []
    return thumbs[-1]["url"] if thumbs else None


def summarize(info: dict[str, Any]) -> dict[str, Any]:
    """Metadata the frontend cares about, plus the heights actually on offer."""
    entries = info.get("entries")
    is_playlist = bool(entries)
    first = (entries[0] if entries else info) or {}

    heights = sorted(
        {f["height"] for f in (first.get("formats") or []) if f.get("height")},
        reverse=True,
    )
    return {
        "title": whole_chars(info.get("title") or first.get("title") or "untitled"),
        "uploader": whole_chars(
            info.get("uploader") or first.get("uploader") or info.get("channel")),
        "duration": first.get("duration") or info.get("duration"),
        "thumbnail": pick_thumb(first) or pick_thumb(info),
        "extractor": (info.get("extractor_key") or "").lower(),
        "webpage_url": info.get("webpage_url"),
        "is_playlist": is_playlist,
        "playlist_count": len(entries) if entries else 0,
        "heights": heights,
        "has_video": bool(heights),
    }


# -------------------------------------------------------- reach anything safely

def ip_is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        # an ipv4 address in an ipv6 coat: judge the ipv4 one
        inner = ip.ipv4_mapped or ip.sixtofour
        if ip in ipaddress.ip_network("64:ff9b::/96"):
            inner = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if inner:
            return ip_is_public(inner)
        if ip.is_site_local:
            return False
    # is_global also rules out carrier NAT (100.64/10), which is_private misses
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def host_is_public(url: str) -> bool:
    """False for LAN/loopback/cloud-metadata addresses (SSRF guard)."""
    if ALLOW_PRIVATE:
        return True
    try:
        host = urllib.parse.urlparse(url).hostname
    except ValueError:
        return False
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, UnicodeError):
        return True  # can't resolve — let the downloader report the real error
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if not ip_is_public(ip):
            return False
    return True


class SafeRedirects(urllib.request.HTTPRedirectHandler):
    """A public link may still bounce to a private one, so check every hop."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
        if not re.match(r"^https?://", newurl, re.I) or not host_is_public(newurl):
            raise Refused("that link leads to a private network")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def name_from_response(resp: Any, url: str) -> str:
    """Best filename we can work out from headers, falling back to the URL."""
    disp = resp.headers.get("content-disposition", "")
    m = re.search(r"filename\*=UTF-8''([^;]+)", disp, re.I) or \
        re.search(r'filename="?([^";]+)"?', disp, re.I)
    if m:
        return sanitize(urllib.parse.unquote(m.group(1)))

    name = sanitize(urllib.parse.unquote(Path(urllib.parse.urlparse(url).path).name))
    ctype = (resp.headers.get("content-type") or "").split(";")[0].strip()
    if not Path(name).suffix and ctype:
        name = (name or "download") + (mimetypes.guess_extension(ctype) or "")
    return name or "download"


# extensions that are plainly a file, not a page with media on it
PLAIN_EXT = {
    ".pdf", ".zip", ".rar", ".7z", ".gz", ".tar", ".xz", ".bz2", ".iso", ".dmg",
    ".exe", ".msi", ".apk", ".deb", ".rpm", ".jar", ".bin",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".rtf", ".epub", ".mobi",
    ".txt", ".csv", ".json", ".xml", ".md", ".yml", ".yaml", ".sql", ".log",
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".bmp", ".ico", ".tiff", ".psd",
    ".ttf", ".otf", ".woff", ".woff2",
}


def is_plain_file(url: str) -> bool:
    return Path(urllib.parse.urlparse(url).path).suffix.lower() in PLAIN_EXT


def guard_ytdlp_redirects() -> None:
    """Same check for yt-dlp's own requests. It has no setting for this; if its
    insides ever move, open_ydl still checks where a redirect ended up."""
    try:
        from yt_dlp.networking import _urllib

        class Guarded(_urllib.RedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN202
                if not host_is_public(newurl):
                    raise Refused("that link leads to a private network")
                return super().redirect_request(req, fp, code, msg, headers, newurl)

        _urllib.RedirectHandler = Guarded
    except (ImportError, AttributeError):
        pass


def guard_ffmpeg_streams() -> None:
    """yt-dlp hands live streams to ffmpeg, which opens whatever addresses the
    playlist names, can't be cancelled and may never end. So: no live streams."""
    from yt_dlp.downloader.external import FFmpegFD
    from yt_dlp.downloader.rtmp import RtmpFD  # same story, with rtmpdump

    def guard(cls: Any, why: str) -> None:
        plain = cls.real_download

        def real_download(self, filename, info_dict):  # noqa: ANN001, ANN202
            if ALLOW_PRIVATE:
                return plain(self, filename, info_dict)
            raise Refused(why)

        cls.real_download = real_download

    guard(FFmpegFD, "that's a live stream — try again once it's over")
    guard(RtmpFD, "that's an rtmp stream — those aren't supported")


guard_ytdlp_redirects()
guard_ffmpeg_streams()


class Incoming(io.RawIOBase):
    """What a server sends us, waited for in short turns: a plain read blocks for
    as long as the other side likes, so a cancel or a dead slow server would go
    unnoticed."""

    TURN = 0.5

    def __init__(self, sock: socket.socket, plain: Any, stop: threading.Event) -> None:
        self.sock, self.plain, self.stop = sock, plain, stop
        self.patience = sock.gettimeout() or 30
        self.since, self.got = time.monotonic(), 0
        sock.settimeout(self.TURN)

    def readable(self) -> bool:
        return True

    def readinto(self, buf: Any) -> int:
        asked = time.monotonic()
        while True:
            now = time.monotonic()
            if self.stop.is_set():
                raise Cancelled()
            if now - self.since >= SLOW[1]:
                if self.got < SLOW[0]:
                    raise Stalled("timed out: the site is sending next to nothing")
                self.since, self.got = now, 0
            try:
                n = self.sock.recv_into(buf)
            except TimeoutError:
                if now - asked >= self.patience:
                    raise
                continue
            self.got += n
            return n

    def close(self) -> None:
        self.plain.close()
        super().close()


def watched_handlers(stop: threading.Event) -> list[Any]:
    """urllib handlers that read everything, headers too, through Incoming."""
    class Response(http.client.HTTPResponse):
        def __init__(self, sock: socket.socket, *args: Any, **kw: Any) -> None:
            super().__init__(sock, *args, **kw)
            self.fp = io.BufferedReader(Incoming(sock, self.fp, stop), 64 * 1024)

    class Plain(http.client.HTTPConnection):
        response_class = Response

    class Secure(http.client.HTTPSConnection):
        response_class = Response

    class PlainHandler(urllib.request.HTTPHandler):
        def http_open(self, req):  # noqa: ANN001, ANN202
            return self.do_open(Plain, req)

    class SecureHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):  # noqa: ANN001, ANN202
            return self.do_open(Secure, req, context=self._context)

    return [PlainHandler, SecureHandler]


def direct_fetch(url: str, outdir: Path, jid: str, allow_html: bool = True) -> Path:
    """Plain HTTP download — the catch-all for links yt-dlp has no extractor for."""
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
    })
    if not host_is_public(url):
        raise Refused("that address is on a private network")
    stop = cancel_event(jid)
    opener = urllib.request.build_opener(SafeRedirects, *watched_handlers(stop))
    with opener.open(req, timeout=30) as resp:
        ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
        if not allow_html and ctype in ("text/html", "application/xhtml+xml"):
            # a blocked video page — handing over its HTML would be worse than failing
            raise RuntimeError("no file here, just a web page")
        if not allow_html and ("mpegurl" in ctype or ctype == "application/dash+xml"
                               or re.search(r"\.(m3u8?|mpd)$", urllib.parse.urlparse(resp.url).path, re.I)):
            raise RuntimeError("that's a list of stream pieces, not a file")
        total = int(resp.headers.get("content-length") or 0)
        if total and total > MAX_SIZE:
            raise TooBig(f"file is too big ({total / 1024**3:.1f} GB)")

        path = outdir / name_from_response(resp, url)
        done = 0
        started = time.time()
        set_job(jid, state="downloading", filename=path.name, total=total or None)

        with open(path, "wb") as f:
            # read1: whatever has arrived, instead of waiting for a full chunk
            while chunk := resp.read1(256 * 1024):
                if stop.is_set():
                    raise Cancelled()
                f.write(chunk)
                done += len(chunk)
                if done > MAX_SIZE:
                    raise TooBig("file is too big")
                elapsed = max(time.time() - started, 0.001)
                set_job(
                    jid,
                    state="downloading",
                    downloaded=done,
                    total=total or None,
                    progress=round(done / total * 100, 1) if total else None,
                    speed=done / elapsed,
                    eta=int((total - done) / (done / elapsed)) if total and done else None,
                )
    if done < total:
        raise ConnectionResetError("connection reset before the file was complete")
    return path


# file signatures, longest first so more specific ones win
MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"%PDF", ".pdf"), (b"\x89PNG\r\n\x1a\n", ".png"), (b"\xff\xd8\xff", ".jpg"),
    (b"GIF87a", ".gif"), (b"GIF89a", ".gif"), (b"PK\x03\x04", ".zip"),
    (b"Rar!\x1a\x07", ".rar"), (b"7z\xbc\xaf\x27\x1c", ".7z"), (b"\x1f\x8b", ".gz"),
    (b"ID3", ".mp3"), (b"OggS", ".ogg"), (b"fLaC", ".flac"), (b"RIFF", ".wav"),
    (b"\x1aE\xdf\xa3", ".mkv"), (b"MZ", ".exe"), (b"\x7fELF", ".elf"),
    (b"{\\rtf", ".rtf"), (b"\xfd7zXZ", ".xz"), (b"BZh", ".bz2"),
)
# extensions yt-dlp invents when it can't tell what something is
BOGUS_EXT = {".unknown_video", ".bin", ".part", ".none", ""}


def sniff_extension(path: Path) -> str | None:
    """Work out what a file actually is from its first bytes."""
    try:
        with open(path, "rb") as f:
            head = f.read(64)
    except OSError:
        return None
    for sig, ext in MAGIC:
        if head.startswith(sig):
            if ext == ".wav" and head[8:12] == b"WEBP":
                return ".webp"
            return ext
    if head[4:8] == b"ftyp":
        return ".m4a" if head[8:12] in (b"M4A ", b"M4B ") else ".mp4"
    if head.lstrip()[:1] in (b"<", b"{", b"["):
        return None  # html/json — leave whatever name it came with
    return None


def tidy_name(path: Path) -> Path:
    """Repair yt-dlp's placeholder extensions and 'name [name]' duplication."""
    stem, ext = path.stem, path.suffix.lower()

    if ext in BOGUS_EXT:
        real = sniff_extension(path)
        if real:
            ext = real

    # "%(title)s [%(id)s]" collapses to "dummy [dummy]" when both are the same
    m = re.match(r"^(.*?) \[([^\]]+)\]$", stem)
    if m and m.group(1).strip().lower() == m.group(2).strip().lower():
        stem = m.group(1).strip()

    target = path.with_name(sanitize(stem) + ext)
    if target != path and not target.exists():
        try:
            path.rename(target)
            return target
        except OSError:
            pass
    return path


# ---------------------------------------------------------------- virus scanner

def scanner() -> str | None:
    """Which on-disk scanner we can use, if any."""
    if SCAN_MODE == "off":
        return None
    return shutil.which("clamdscan") or shutil.which("clamscan")


def run_scanner(cmd: list[str], stop: threading.Event | None) -> tuple[int, str, str]:
    """Run it to the end, unless the job is cancelled first."""
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, errors="replace") as p:
        deadline = time.time() + 600
        while True:
            try:
                out, err = p.communicate(timeout=0.5)
                return p.returncode, out or "", err or ""
            except subprocess.TimeoutExpired:
                cancelled = stop is not None and stop.is_set()
                if cancelled or time.time() > deadline:
                    p.kill()
                    p.communicate()
                    if cancelled:
                        raise Cancelled() from None
                    raise


def scan_file(path: Path, stop: threading.Event | None = None) -> tuple[str, str]:
    """Returns (verdict, detail): clean | infected | skipped."""
    tool = scanner()
    if not tool:
        if SCAN_MODE == "required":
            raise RuntimeError("virus scanning is required but no scanner is installed")
        return "skipped", ""

    cmd = [tool, "--no-summary"]
    if tool.endswith("clamdscan"):
        cmd.append("--fdpass")  # let the daemon read a file it doesn't own
    cmd.append(str(path))
    try:
        code, out, err = run_scanner(cmd, stop)
    except (subprocess.TimeoutExpired, OSError) as e:
        if SCAN_MODE == "required":
            raise RuntimeError(f"virus scan failed: {e}") from e
        return "skipped", str(e)

    if code == 0:
        return "clean", ""
    if code == 1:
        found = re.search(r":\s*(.+?)\s+FOUND", out)
        return "infected", found.group(1) if found else "malware"
    if SCAN_MODE == "required":
        raise RuntimeError(f"virus scan failed: {(err or out).strip()[:200]}")
    return "skipped", err.strip()[:200]


# ------------------------------------------------------------------- job loop

def wipe(folder: Path, patient: bool = False) -> None:
    """Delete a job's folder. Windows says no while a file is still open, so a
    patient wipe keeps asking for a bit."""
    for _ in range(15 if patient else 1):
        shutil.rmtree(folder, ignore_errors=True)
        if not folder.exists():
            return
        if patient:
            time.sleep(0.2)


def janitor() -> None:
    """Drop finished jobs nobody picked up. Waiting and running ones are left alone."""
    now = time.time()
    with jobs_lock:
        for jid in [k for k, v in jobs.items() if now - v.get("finished", now) > JOB_TTL]:
            jobs.pop(jid, None)
        known = set(jobs) | set(running)
    WORK.mkdir(parents=True, exist_ok=True)  # temp cleaners may have taken it
    for d in WORK.iterdir():
        # only folders we made: the work dir may be shared with other things
        if d.name in known or not re.fullmatch(r"[0-9a-f]{16}", d.name):
            continue
        try:
            newest = max(p.stat().st_mtime for p in (d, *d.rglob("*")))
            if now - newest > JOB_TTL:
                wipe(d)
        except OSError:
            pass


def set_job(jid: str, **kw: Any) -> None:
    with jobs_lock:
        if jid in jobs:
            jobs[jid].update(kw)


def cancel_event(jid: str) -> threading.Event:
    slot = running.get(jid)
    return slot["cancel"] if slot else threading.Event()


def pump() -> None:
    """Start whoever is next in line, as far as the limits allow."""
    start = []
    with jobs_lock:
        for item in list(waiting):
            if len(running) >= MAX_JOBS:
                break
            jid = item[0]
            if jid not in jobs:  # gone already, don't let it hold up the line
                waiting.remove(item)
                continue
            who = jobs[jid]["who"]
            if sum(1 for r in running.values() if r["who"] == who) >= MAX_PER_IP:
                continue  # this visitor is at their limit, the next one may not be
            waiting.remove(item)
            running[jid] = {"who": who, "cancel": threading.Event()}
            start.append(item)
    for item in start:
        try:
            threading.Thread(target=work, args=item, daemon=True).start()
        except RuntimeError:  # out of threads
            set_job(item[0], state="error", finished=time.time(),
                    error="server is busy right now — try again in a minute")
            with jobs_lock:
                running.pop(item[0], None)


def work(jid: str, url: str, req: "DownloadRequest") -> None:
    """One slot, one job. Whatever happens in there, the slot is given back."""
    try:
        run_job(jid, url, req)
    finally:
        with jobs_lock:
            running.pop(jid, None)
            job = jobs.get(jid)
            if job and "finished" not in job:
                job.update(state="error", error="something broke — try again",
                           finished=time.time())
            keep = job and job["state"] == "done"
        if not keep:  # crashed, or cancelled at the very last moment
            wipe(WORK / jid)
        pump()


# network hiccups worth another go; a 404 or a locked track won't get better
FLAKY = re.compile(
    r"http error (429|5\d\d)|too many requests|timed? ?out|handshake|unexpected.eof|"
    r"eof occurred|connection (was )?(reset|aborted)|forcibly closed|remote end closed|"
    r"incompleteread|incomplete read|bytes read|empty reply|recv failure|curl: \((28|35|52|56)\)",
    re.I)
HOPELESS = re.compile(
    r"http error 4(?!29|08)\d\d|\bdrm\b|private (video|track)|geo.?restrict|"
    r"certificate verify|not available (in|from) your", re.I)


def is_flaky(e: BaseException) -> bool:
    msg = str(e)
    if isinstance(e, Refused) or HOPELESS.search(msg):
        return False
    return isinstance(e, (TimeoutError, ConnectionError)) or bool(FLAKY.search(msg))


# half-finished bits yt-dlp and ffmpeg may leave lying around
SCRAPS = re.compile(r"\.(part|ytdl)$|\.part-Frag\d+|\.temp\.\w+$", re.I)


def usable_files(folder: Path) -> list[Path]:
    files = sorted(p for p in folder.rglob("*") if p.is_file() and not SCRAPS.search(p.name))
    # thumbnails are only there to be embedded — don't ship them
    return [p for p in files if p.suffix.lower() not in (".webp", ".jpg", ".jpeg", ".png")] or files


def entry_title(entry: dict[str, Any], n: int) -> str:
    if entry.get("title"):
        return str(entry["title"])
    # soundcloud often lists only a link; its last bit is close to the name
    url = entry.get("url") or ""
    slug = urllib.parse.urlparse(url).path.rstrip("/").rpartition("/")[2]
    if "://api" in url or not re.search(r"[a-z]", slug, re.I):
        return f"track {n}"
    return urllib.parse.unquote(slug).replace("-", " ")


class YdlLog:
    """Keeps yt-dlp quiet. It logs every step, so it's also a fine place to stop it."""

    def __init__(self, check: Callable[[], None]) -> None:
        self.check = check

    def debug(self, msg: str) -> None:
        self.check()

    info = warning = error = lambda self, msg: None


def run_job(jid: str, url: str, req: "DownloadRequest") -> None:
    stop = cancel_event(jid)
    outdir = WORK / jid
    from_sc = soundcloud.is_soundcloud(url)
    used = 0  # bytes of finished playlist tracks
    sizes: dict[str, float] = {}  # what's being fetched now: file -> bytes
    current: dict[str, Any] = {}  # latest metadata yt-dlp showed us

    def check() -> None:
        if stop.is_set():
            raise Cancelled()

    def hook(d: dict[str, Any]) -> None:
        check()
        current.update(d.get("info_dict") or {})
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            # estimates can be way off, so only real numbers count here
            sizes[d.get("filename") or ""] = max(done, d.get("total_bytes") or 0)
            if used + sum(sizes.values()) > MAX_SIZE:
                raise TooBig(f"file is too big (the limit is {MAX_SIZE / 1024**3:g} GB)")
            set_job(
                jid,
                state="downloading",
                progress=round(done / total * 100, 1) if total else None,
                downloaded=done,
                total=total or None,
                speed=d.get("speed"),
                eta=d.get("eta"),
                filename=Path(d.get("filename") or "").name,
            )
        elif d.get("status") == "finished":
            set_job(jid, state="processing", progress=100.0, speed=None, eta=None)

    def pp_hook(d: dict[str, Any]) -> None:
        check()
        if d.get("status") == "started":
            set_job(jid, state="processing", step=d.get("postprocessor"))

    def pause(seconds: float) -> None:
        set_job(jid, state="retrying", progress=None, speed=None, eta=None)
        stop.wait(seconds)
        check()

    def with_retries(step: Callable[[bool], Any], tries: int = TRIES) -> Any:
        """Run step(last_try), again after a pause if the network let us down."""
        for attempt in range(1, tries + 1):
            check()
            sizes.clear()
            set_job(jid, state="resolving", attempt=attempt)
            try:
                return step(attempt == tries)
            except Exception as e:  # noqa: BLE001
                check()  # a cancel can surface as any odd error
                limited = soundcloud.is_rate_limited(str(e)) and not isinstance(e, Refused)
                if attempt >= (TRIES if limited else tries) or not (limited or is_flaky(e)):
                    raise
            pause((LIMIT_WAITS if limited else RETRY_WAITS)[attempt - 1])

    def make_opts(whole: bool) -> dict[str, Any]:
        opts = base_opts()
        opts.update(build_format(req.mode, req.quality, req.audioFormat, req.videoFormat))
        with_cookies(opts, req.cookiesFrom)
        opts["noplaylist"] = not whole
        # each job has its own directory, so the site's id isn't needed to keep
        # names unique — unless one page holds several files, then we count
        opts["paths"] = {"home": str(outdir)}
        opts["outtmpl"] = "%(playlist_index&{} - |)s%(title).150B.%(ext)s"
        opts["progress_hooks"] = [hook]
        opts["postprocessor_hooks"] = [pp_hook]
        opts["logger"] = YdlLog(check)
        if req.subtitles:
            opts["writesubtitles"] = True
            opts["writeautomaticsub"] = True
            opts["subtitleslangs"] = ["en.*", "-live_chat"]
            opts["embedsubtitles"] = req.mode != "audio"
        if from_sc:
            soundcloud.tune(opts, whole)
        # its long waits should end the moment somebody cancels
        waits = dict(opts.get("retry_sleep_functions") or {})
        for kind, fn in waits.items():
            waits[kind] = lambda n, fn=fn: pause(fn(n=n))
        opts["retry_sleep_functions"] = waits
        # playlists: only list the tracks, get_tracks() fetches them one by one,
        # which is how we know what failed and can retry just that
        opts["extract_flat"] = "in_playlist"
        opts["allow_playlist_files"] = False
        opts["ignoreerrors"] = False
        return opts

    def get_tracks(opts: dict[str, Any], entries: list[Any]) -> tuple[list, list]:
        """Fetch a playlist's tracks in order. Returns (got, failed)."""
        nonlocal used
        got: list[tuple[int, list[Path]]] = []
        failed: list[dict[str, Any]] = []
        todo = deque((e or {}, 0) for e in entries)
        paths: dict[str, str] = {}
        opts = {**opts, "paths": paths, "outtmpl": "%(title).150B.%(ext)s"}
        seen: set[tuple[str, str]] = set()
        n = flaky_streak = 0
        give_up = ""

        with open_ydl(opts) as ydl:
            while todo:
                check()
                entry, depth = todo.popleft()
                if from_sc and entry.get("id") and entry.get("ie_key"):
                    # a profile lists reposts and whole sets, so tracks can repeat
                    key = (entry["ie_key"], str(entry["id"]))
                    if key in seen:
                        continue
                    seen.add(key)
                n += 1
                set_job(jid, items_total=n + len(todo), items_done=len(got), progress=None,
                        failed=[{"title": f["title"], "reason": f["reason"]} for f in failed])
                folder = outdir / f"{n:04d}"
                paths["home"] = str(folder)
                current.clear()

                def step(last: bool) -> Any:
                    if not entry:
                        raise RuntimeError("not available")
                    return ydl.process_ie_result(
                        dict(entry), download=True, extra_info={"playlist_index": n})

                try:
                    if used >= MAX_SIZE:
                        give_up = give_up or f"skipped, the {MAX_SIZE / 1024**3:g} GB limit was reached"
                    if give_up:
                        raise Refused(give_up)
                    # when everything times out, stop being stubborn about each one
                    info = with_retries(step, TRIES if flaky_streak < 2 else 1) or {}
                    flaky_streak = 0
                    files = usable_files(folder)
                    inner = list(info.get("entries") or [])
                    if inner and not files:  # a list in a list (someone's albums)
                        if depth >= 3:
                            raise RuntimeError("too many lists inside lists")
                        todo.extendleft((e or {}, depth + 1) for e in reversed(inner))
                        n -= 1
                        continue
                    if not files:
                        raise RuntimeError("nothing was downloaded")
                    files = [tidy_name(p) for p in files]
                    used += sum(p.stat().st_size for p in files)
                    got.append((n, files))
                except Cancelled:
                    raise
                except Exception as e:  # noqa: BLE001
                    check()
                    reason = short_error(str(e), url)
                    if isinstance(e, TooBig) and sum(sizes.values()) <= MAX_SIZE:
                        # fits on its own, just not next to the rest
                        reason = give_up = f"skipped, the {MAX_SIZE / 1024**3:g} GB limit was reached"
                    if isinstance(e, Refused):
                        pass
                    elif soundcloud.is_rate_limited(str(e)):
                        # still limited after the long waits: don't sit through
                        # them again for every track that's left
                        give_up = ("skipped, the site says we're asking too often — "
                                   "try the rest again in ten minutes or so")
                    elif is_flaky(e):
                        flaky_streak += 1
                        if flaky_streak >= 4:
                            give_up = "skipped, the site stopped answering"
                    else:
                        flaky_streak = 0
                    title = entry.get("title") or current.get("title") or entry_title(entry, n)
                    failed.append({"n": n, "title": whole_chars(title), "reason": reason})
                    wipe(folder)
        set_job(jid, items_total=n, items_done=len(got), attempt=1,
                failed=[{"title": f["title"], "reason": f["reason"]} for f in failed])
        return got, failed

    def pack(title: str, got: list, failed: list, total: int) -> Path:
        zpath = outdir / f"{sanitize(title)}.zip"
        width = max(2, len(str(total)))
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_STORED) as z:
            for n, files in got:
                for p in files:
                    check()
                    z.write(p, f"{n:0{width}d} - {p.name}" if n else p.name)
                    p.unlink(missing_ok=True)  # don't keep everything twice
            if failed:
                lines = [f"{len(failed)} of {total} tracks couldn't be downloaded:", ""]
                for f in failed:
                    lines += [f"{f['n']:0{width}d} - {f['title']}", f"     {f['reason']}", ""]
                z.writestr("not downloaded.txt", "\r\n".join(lines))
        return zpath

    try:
        check()
        outdir.mkdir(parents=True, exist_ok=True)
        set_job(jid, state="resolving")
        if from_sc:
            url = soundcloud.expand(url)  # short links hide what they point to
        whole = req.playlist or (from_sc and soundcloud.is_collection(url))
        opts = make_opts(whole)

        def via_ytdlp() -> dict[str, Any]:
            with open_ydl(opts) as ydl:
                info = ydl.extract_info(url, download=not whole)
                if whole and info and info.get("entries") is None:
                    # "whole playlist" was ticked but it's a single thing
                    info = ydl.process_ie_result(
                        ydl.sanitize_info(info, remove_private_keys=True), download=True)
            if not info:
                raise RuntimeError("couldn't read anything from that link")
            return info

        def via_http(allow_html: bool) -> dict[str, Any]:
            direct_fetch(url, outdir, jid, allow_html=allow_html)
            return {}

        def fetch(last: bool) -> dict[str, Any]:
            # each route covers the other's blind spots: yt-dlp knows media sites but
            # mangles plain files; a raw fetch gets anything but can't parse a page
            if is_plain_file(url):
                first, second = lambda: via_http(True), via_ytdlp
            else:
                first, second = via_ytdlp, lambda: via_http(False)
            try:
                return first()
            except (Cancelled, Refused):
                raise
            except Exception as e:  # noqa: BLE001
                check()
                if from_sc or isinstance(e, Stalled) or (is_flaky(e) and not last):
                    raise
                wipe(outdir)
                outdir.mkdir(parents=True, exist_ok=True)
                try:
                    return second()
                except (Cancelled, Refused):
                    raise
                except Exception:
                    raise e from None  # the original complaint is the useful one

        info = with_retries(fetch)
        title = whole_chars(info.get("title") or "download")
        if info:
            set_job(jid, title=title)

        note = None
        entries = info.get("entries")
        # pages with several videos built in come back already downloaded
        if entries is not None and not any((e or {}).get("requested_downloads") for e in entries):
            if not entries:
                raise RuntimeError("that playlist is empty")
            got, failed = get_tracks(opts, list(entries))
            total = len(got) + len(failed)
            if not got:
                reason = failed[0]["reason"]
                raise RuntimeError(reason if total == 1 else
                                   f"none of the {total} tracks could be downloaded. "
                                   f"the first one: {reason}")
            if failed:
                note = (f"{len(failed)} of {total} tracks couldn't be downloaded — "
                        'the zip has a list in "not downloaded.txt"')
        else:
            files = usable_files(outdir)
            if not files:
                raise RuntimeError("nothing was downloaded")
            got, failed, total = [(0, files)], [], 1
            if from_sc:
                note = soundcloud.info_note(info)

        count = sum(len(files) for _, files in got)
        set_job(jid, state="processing", progress=100.0, speed=None, eta=None)
        final = pack(title, got, failed, total) if count > 1 or failed else got[0][1][0]
        final = tidy_name(final)

        # never hand over a file we haven't looked at
        check()
        set_job(jid, state="scanning", progress=100.0)
        verdict, detail = scan_file(final, stop)
        if verdict == "infected":
            raise RuntimeError(f"that file is infected ({detail}) — it was deleted, not served")

        size = final.stat().st_size
        with jobs_lock:
            check()
            if jid in jobs:
                jobs[jid].update(
                    state="done", progress=100.0, path=str(final), filename=final.name,
                    size=size, count=count, scan=verdict, note=note, finished=time.time())
    except Cancelled:
        pass
    except Exception as e:  # noqa: BLE001 — surface whatever yt-dlp says
        wipe(outdir, patient=True)  # nothing worth keeping
        set_job(jid, state="error", error=friendly_error(str(e), url), finished=time.time())
    finally:
        if stop.is_set():
            wipe(outdir, patient=True)


def whole_chars(text: Any) -> Any:
    """Sites cut titles through the middle of an emoji. Half of one can't be sent
    to the browser, or be in a file name on Linux."""
    return text.encode("utf-8", "replace").decode() if isinstance(text, str) else text


def dodge_reserved(name: str) -> str:
    """Windows keeps names like NUL and AUX for itself, whatever the extension."""
    name = whole_chars(name)
    return re.sub(r"^(con|prn|aux|nul|com\d|lpt\d)(?=\s*(\.|$))", r"\1_", name, flags=re.I)


def sanitize(name: str) -> str:
    # the last few flip the reading direction, which can disguise an extension
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\u202a-\u202e\u2066-\u2069]', "_", name)
    name = whole_chars(name).strip().rstrip(". ")
    if len(name) > 120 or len(name.encode()) > 240:  # linux stops at 255 bytes
        # shorten the name, never the extension
        ext = re.search(r"\.\w{1,10}$", name)
        tail = ext.group(0) if ext else ""
        name = name[:120 - len(tail)].encode()[:240 - len(tail.encode())].decode(errors="ignore")
        name = name.rstrip(". ") + tail
    return dodge_reserved(name) or "download"


# phrasings that all really mean "this site wants you signed in"
BLOCKED = (
    "http error 403", "403: forbidden", "sign in to confirm", "only images are available",
    "requested format is not available", "private video", "login required",
    "confirm your age", "members-only", "unable to download video data",
)


def hide_paths(msg: str) -> str:
    """Visitors don't need to know where things live on this machine: keep only
    the file's name."""
    def name(m: re.Match[str]) -> str:
        return re.split(r"[\\/]+", m.group("path"))[-1]

    start = (r"(?<![\w/:.])(?P<path>(?:[A-Za-z]:[\\/]|\\\\|"
             r"/(?:home|root|tmp|var|usr|opt|etc|app|srv|mnt|data|run|proc|private|Users)/)")
    msg = re.sub(r"(?<=(['\"]))" + start + r"(?:(?!\1)[^\n])*)(?=\1)", name, msg)
    # without quotes a space may end the path or be part of it; ours we know
    for root in (WORK, ROOT, Path.home()):
        parts = [re.escape(p) for p in re.split(r"[\\/]+", str(root)) if p]
        if parts:
            msg = re.sub(r"(?<![\w/:.])[\\/]*" + r"[\\/]+".join(parts)
                         + r"[\\/]+(?:[0-9a-f]{16}[\\/]+)?(?:\d{4}[\\/]+)?", "", msg, flags=re.I)
    return re.sub(start + r"[^\s'\"]*)", name, msg)


def clean_error(msg: str) -> str:
    msg = hide_paths(msg)
    msg = re.sub(r"\x1b\[[0-9;]*m", "", msg)
    msg = re.sub(r"^ERROR:\s*", "", msg.strip())
    msg = re.sub(r"[;.]?\s*please report this issue on .*", "", msg, flags=re.I | re.S)
    low = msg.lower()

    if not msg:
        return "something broke — try again"
    if re.search(r"http error (404|410)", low):
        return "there's nothing at that link (404) — it was removed, or the link has a typo"
    if re.search(r"http error 429|too many requests", low):
        return "the site says we're asking too often — wait a few minutes and try again"
    if "unable to obtain file audio codec" in low:
        return "this link has no audio track — try auto or mute mode instead"
    if "could not copy" in low and "cookie" in low:
        return (
            "couldn't read that browser's cookies — it locks the database while it's open.\n\n"
            "quit the browser completely (check the tray) and try again."
        )
    if "drm" in low:
        return (
            "this track is DRM-protected — the site only offers it as an encrypted "
            "stream, so there's no file to fetch. nothing to fix on our end; most "
            "other tracks work normally."
        )
    if "unsupported url" in low:
        return "no extractor for that site — a direct link to the media file may still work"
    if any(b in low for b in BLOCKED):
        return (
            msg[:280]
            + '\n\nthe site is refusing anonymous downloads. open settings, set "cookies '
            "from browser\" to a browser you're signed in with, and try again."
        )
    return msg[:600]


def friendly_error(msg: str, url: str) -> str:
    return (soundcloud.is_soundcloud(url) and soundcloud.explain(msg)) or clean_error(msg)


def short_error(msg: str, url: str) -> str:
    """One line, for the list of tracks a playlist skipped."""
    line = friendly_error(msg, url).splitlines()[0]
    line = re.sub(r"^\[[\w:+.-]+\]\s*(\S+:\s)?", "", line)
    return line if len(line) <= 200 else line[:199] + "…"


# ---------------------------------------------------------------------- API

class InfoRequest(BaseModel):
    url: str
    cookiesFrom: str | None = None


class DownloadRequest(BaseModel):
    url: str
    mode: Literal["auto", "audio", "mute"] = "auto"
    quality: str = "max"
    audioFormat: str = "mp3"
    videoFormat: str = "auto"
    playlist: bool = False
    subtitles: bool = False
    cookiesFrom: str | None = None


def check_url(url: str) -> str:
    url = url.strip()
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    if not re.match(r"^https?://[^\s/]+\.[^\s/]+", url, re.I):
        raise HTTPException(400, "that doesn't look like a link")
    if not host_is_public(url):
        raise HTTPException(400, "that address is on a private network")
    return soundcloud.clean_url(url)


@app.post("/api/info")
def api_info(req: InfoRequest) -> dict[str, Any]:
    url = check_url(req.url)
    opts = with_cookies(base_opts(), req.cookiesFrom)
    opts["extract_flat"] = "in_playlist"
    from_sc = soundcloud.is_soundcloud(url)
    try:
        if from_sc:
            url = soundcloud.expand(url)
            soundcloud.tune(opts, soundcloud.is_collection(url))
        with open_ydl(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(422, friendly_error(str(e), url)) from e
    if not info:
        raise HTTPException(422, "couldn't read anything from that link")
    return {**summarize(info), "note": soundcloud.info_note(info) if from_sc else None}


@app.post("/api/download")
def api_download(req: DownloadRequest, request: Request) -> dict[str, str]:
    url = check_url(req.url)
    janitor()

    # public instances need a leash: a few at once, the rest waits in line
    who = (request.headers.get("x-forwarded-for", "").split(",")[0].strip()
           or (request.client.host if request.client else "?"))
    jid = uuid.uuid4().hex[:16]
    with jobs_lock:
        mine = sum(1 for j in jobs.values() if j.get("who") == who and "finished" not in j)
        if mine >= MAX_QUEUE:
            raise HTTPException(429, f"you already have {mine} downloads going — "
                                     "let a few finish first")
        if len(waiting) >= MAX_WAITING:
            raise HTTPException(429, "the line is full right now — try again in a few minutes")
        jobs[jid] = {"state": "queued", "progress": None, "created": time.time(),
                     "url": url, "who": who, "attempt": 1, "items_total": None,
                     "items_done": None, "failed": [], "note": None}
        waiting.append((jid, url, req))
    pump()
    return {"id": jid}


@app.get("/api/job/{jid}")
def api_job(jid: str) -> JSONResponse:
    # never echo the requester's IP back out
    hide = ("path", "created", "finished", "who")
    with jobs_lock:
        if jid not in jobs:
            raise HTTPException(404, "unknown job")
        job = {k: v for k, v in jobs[jid].items() if k not in hide}
        if job["state"] == "queued":
            place = next((i for i, w in enumerate(waiting, 1) if w[0] == jid), None)
            if place:
                job["position"] = place
    return JSONResponse(job)


class ServedFile(FileResponse):
    """Calls when_sent once the whole file went out — not when the visitor's
    connection dropped halfway, so they can still try again."""

    when_sent: Callable[[], None] | None = None

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        sent = False

        async def watch(message: Any) -> None:
            nonlocal sent
            await send(message)
            if message["type"] != "http.response.start" and not message.get("more_body"):
                sent = True

        await super().__call__(scope, receive, watch)
        if sent and self.when_sent:
            await run_in_threadpool(self.when_sent)


@app.get("/api/file/{jid}")
def api_file(jid: str, request: Request) -> FileResponse:
    with jobs_lock:
        job = jobs.get(jid)
    if not job or job.get("state") != "done":
        raise HTTPException(404, "file isn't ready")
    path = Path(job["path"])
    if not path.exists():
        raise HTTPException(410, "file expired — download it again")
    set_job(jid, finished=time.time())  # a slow download shouldn't expire halfway

    def cleanup() -> None:
        wipe(WORK / jid)
        with jobs_lock:
            jobs.pop(jid, None)

    resp = ServedFile(path, filename=path.name, media_type="application/octet-stream")
    if "range" not in request.headers:
        # asking for a piece isn't having it all: leave those to the janitor
        resp.when_sent = cleanup
    return resp


@app.delete("/api/job/{jid}")
def api_cancel(jid: str) -> dict[str, bool]:
    """Stop the download, wherever it is, and remove its files."""
    with jobs_lock:
        jobs.pop(jid, None)
        for item in [w for w in waiting if w[0] == jid]:
            waiting.remove(item)
        slot = running.get(jid)
        if slot:
            slot["cancel"].set()  # its thread cleans up once it has let go
    if not slot and re.fullmatch(r"[0-9a-f]{16}", jid):
        wipe(WORK / jid)
    return {"ok": True}


@app.get("/api/health")
def api_health() -> dict[str, Any]:
    """Versions, plus whether the PO token helper is up (matters for YouTube)."""
    import urllib.request

    try:
        urllib.request.urlopen("http://127.0.0.1:4416/ping", timeout=1.5)
        pot = True
    except Exception:  # noqa: BLE001
        pot = False
    tool = scanner()
    return {
        "ytdlp": yt_dlp.version.__version__,
        "potProvider": pot,
        "jobs": len(jobs),
        "scanner": Path(tool).stem if tool else None,
        "scanMode": SCAN_MODE,
    }


app.mount("/", StaticFiles(directory=WEB, html=True), name="web")


if __name__ == "__main__":
    import uvicorn

    host = os.environ.get("INEEDIT_HOST", "127.0.0.1")
    port = int(os.environ.get("INEEDIT_PORT", "7788"))
    print(f"\n  ineedit -> http://{host}:{port}\n")
    uvicorn.run(app, host=host, port=port, log_level="warning")
