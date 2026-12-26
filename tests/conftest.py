"""Offline test rig: real yt-dlp with one made-up site, and a made-up network.

Nothing here touches the internet. server.py reads INEEDIT_* when it is
imported, so they have to be set before any test file imports it.
"""

import os
import shutil
import socket
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

for key in [k for k in os.environ if k.startswith("INEEDIT_")]:
    del os.environ[key]
WORK = Path(tempfile.mkdtemp(prefix="ineedit-test-"))
os.environ.update(
    INEEDIT_WORKDIR=str(WORK),
    INEEDIT_MAX_JOBS="2",
    INEEDIT_MAX_PER_IP="1",
    INEEDIT_MAX_QUEUE="4",
    INEEDIT_SCAN="auto",
)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
import yt_dlp  # noqa: E402
from yt_dlp.extractor.common import InfoExtractor  # noqa: E402
from yt_dlp.utils import DownloadError, ExtractorError  # noqa: E402

RealYDL = yt_dlp.YoutubeDL
PUBLIC_IP = "93.184.216.34"


def pytest_sessionfinish(session, exitstatus):
    shutil.rmtree(WORK, ignore_errors=True)


class Site:
    """The made-up media site. Tests script it, then look at what was asked of it."""

    def __init__(self):
        self.titles = {}   # track name -> title
        self.errors = {}   # track name -> errors to raise, one per try, last one sticks
        self.lists = {}    # collection path -> [track names]
        self.gates = {}    # track name -> Event the download waits for
        self.tries = []    # every track looked up, in order
        self.started = []  # every track whose download began, in order
        self.cookies = {}  # track name -> the "sid" cookie yt-dlp held for it

    def hold(self, *names):
        for n in names:
            self.gates[n] = threading.Event()

    def release(self, *names):
        for n in names or list(self.gates):
            self.gates[n].set()


class FakeIE(InfoExtractor):
    IE_NAME = "madeup"
    _VALID_URL = r"https?://(?:media\.example|soundcloud\.com)/(?P<id>.+)"
    site = None

    def _real_extract(self, url):
        name = self._match_id(url).strip("/")
        if name in self.site.lists:
            return self.playlist_result(
                [self.url_result(f"https://media.example/{t}", FakeIE, t, self.site.titles.get(t, t))
                 for t in self.site.lists[name]],
                name, name)
        self.site.tries.append(name)
        errs = self.site.errors.get(name)
        if errs:
            err = errs.pop(0) if len(errs) > 1 else errs[0]
            if isinstance(err, str):
                raise ExtractorError(err, expected=True)
            if err is not None:
                raise err
        return {
            "id": name, "title": self.site.titles.get(name, name), "ext": "mp4",
            "url": f"https://media.example/files/{name}.mp4",
            "webpage_url": url, "height": 720, "vcodec": "h264", "acodec": "aac",
        }


@pytest.fixture
def site(monkeypatch):
    s = Site()
    ie = type("FakeIE", (FakeIE,), {"site": s, "ie_key": classmethod(lambda c: "Fake")})

    class FakeYDL(RealYDL):
        """Real yt-dlp logic, minus the network and ffmpeg."""

        def __init__(self, params=None, auto_init=True):
            params = dict(params or {})
            params["postprocessors"] = []
            params["writethumbnail"] = False
            params["cachedir"] = False
            super().__init__(params, auto_init=False)
            self.add_info_extractor(ie(self))

        def dl(self, name, info, subtitle=False, test=False):
            s.started.append(info["id"])
            s.cookies[info["id"]] = next((c.value for c in self.cookiejar if c.name == "sid"), None)
            part = Path(name + ".part")
            part.parent.mkdir(parents=True, exist_ok=True)
            part.write_bytes(b"half")
            gate = s.gates.get(info["id"])
            until = time.time() + 20
            while True:
                for hook in self.params.get("progress_hooks") or []:
                    hook({"status": "downloading", "filename": name, "info_dict": info,
                          "downloaded_bytes": 4, "total_bytes": 8})
                if gate is None or gate.wait(0.02):
                    break
                if time.time() > until:
                    raise DownloadError("test gate was never opened")
            part.replace(name)
            Path(name).write_bytes(b"\0\0\0\x18ftypisom " + info["id"].encode())
            for hook in self.params.get("progress_hooks") or []:
                hook({"status": "finished", "filename": name, "info_dict": info})
            return True, True

    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    yield s
    s.release()


@pytest.fixture(autouse=True)
def network(monkeypatch):
    """Names ending in .example live at a public address that is really a local
    test server. Any other outside address is refused on the spot."""
    routes, hits = {}, []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append((self.headers.get("Host"), self.path))
            status, headers, body = routes.get(self.path, (404, {}, b"nope"))
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, args=(0.02,), daemon=True).start()

    real_lookup, real_connect = socket.getaddrinfo, socket.socket.connect
    real_peer = socket.socket.getpeername
    pretend = {}

    def lookup(host, p, *a, **kw):
        name = (host.decode() if isinstance(host, bytes) else str(host)).rstrip(".")
        host = name
        if name.endswith(".example") or name in ("soundcloud.com", PUBLIC_IP):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, int(p or 0)))]
        if name in ("localhost", "0.0.0.0") or name[:1].isdigit() or ":" in name:
            return real_lookup(host, p, *a, **kw)
        raise socket.gaierror(11001, "no such host in the tests")

    def connect(self, addr):
        if addr[0] == PUBLIC_IP and addr[1] == 80:
            real_connect(self, ("127.0.0.1", port))
            pretend[self.fileno()] = addr
            return None
        if not str(addr[0]).startswith(("127.", "::1", "localhost")):
            raise ConnectionRefusedError("no internet in the tests")
        pretend.pop(self.fileno(), None)
        return real_connect(self, addr)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "getpeername",
                        lambda self: pretend.get(self.fileno()) or real_peer(self))

    class Net:
        pass

    net = Net()
    net.routes, net.hits, net.port = routes, hits, port
    yield net
    httpd.shutdown()
    httpd.server_close()
