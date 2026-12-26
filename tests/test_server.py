"""How the server behaves, checked through its API. Offline: see conftest.py."""

import asyncio
import io
import os
import socket
import sys
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import server
from conftest import WORK

UNFINISHED = ("queued", "resolving", "downloading", "processing", "retrying", "scanning")


@pytest.fixture
def api():
    client = TestClient(server.app, client=("127.0.0.1", 50000))
    ids = []

    def start(url, who="1.1.1.1", ok=True, **body):
        r = client.post("/api/download", json={"url": url, **body},
                        headers={"x-forwarded-for": who})
        if not ok:
            return r
        assert r.status_code == 200, r.text
        ids.append(r.json()["id"])
        return ids[-1]

    def job(jid):
        r = client.get(f"/api/job/{jid}")
        assert r.status_code == 200, r.text
        return r.json()

    def wait(jid, *states, timeout=15):
        end = time.time() + timeout
        while time.time() < end:
            j = job(jid)
            if j["state"] in states:
                return j
            assert j["state"] in UNFINISHED or j["state"] in states, j
            time.sleep(0.02)
        pytest.fail(f"never got to {states}: {job(jid)}")

    yield SimpleNamespace(client=client, start=start, job=job, wait=wait)
    for jid in ids:
        client.delete(f"/api/job/{jid}")


def media(name):
    return f"https://media.example/{name}"


def until(check, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        if check():
            return True
        time.sleep(0.02)
    return False


def unzip(api, jid):
    r = api.client.get(f"/api/file/{jid}")
    assert r.status_code == 200
    return zipfile.ZipFile(io.BytesIO(r.content))


# ------------------------------------------------------------------- the queue

def test_extra_jobs_wait_in_order(api, site):
    site.hold("a", "b", "c")
    a, b, c = (api.start(media(n)) for n in "abc")
    api.wait(a, "downloading")
    assert (api.job(b)["state"], api.job(b)["position"]) == ("queued", 1)
    assert (api.job(c)["state"], api.job(c)["position"]) == ("queued", 2)

    site.release("a")
    api.wait(a, "done")
    api.wait(b, "downloading")
    assert (api.job(c)["state"], api.job(c)["position"]) == ("queued", 1)
    site.release()
    api.wait(c, "done")
    assert site.started == ["a", "b", "c"]


def test_overall_limit_and_no_visitor_blocks_another(api, site):
    site.hold("a1", "a2", "b1", "c1")
    a1 = api.start(media("a1"), who="1.1.1.1")
    a2 = api.start(media("a2"), who="1.1.1.1")
    b1 = api.start(media("b1"), who="2.2.2.2")
    c1 = api.start(media("c1"), who="3.3.3.3")
    api.wait(a1, "downloading")
    api.wait(b1, "downloading")  # not stuck behind a2
    assert api.job(a2)["state"] == api.job(c1)["state"] == "queued"
    time.sleep(0.2)
    assert sorted(site.started) == ["a1", "b1"]
    site.release()
    for j in (a1, a2, b1, c1):
        api.wait(j, "done")


def test_429_only_when_the_queue_is_full(api, site):
    site.hold("q0")
    ids = [api.start(media(f"q{i}")) for i in range(4)]
    assert api.start(media("q4"), ok=False).status_code == 429
    api.start(media("other"), who="9.9.9.9")  # someone else is still welcome
    site.release("q0")
    api.wait(ids[0], "done")
    api.start(media("q5"))


def test_a_crash_gives_the_slot_back(api, site):
    site.errors["boom"] = [RuntimeError("boom")]
    bad = api.start(media("boom"))
    good = api.start(media("fine"))
    assert "boom" in api.wait(bad, "error", timeout=30)["error"]
    api.wait(good, "done")


# --------------------------------------------------------------------- retries

def test_timeout_is_retried(api, site):
    site.errors["slow"] = ["The read operation timed out", None]
    jid = api.start(media("slow"))
    j = api.wait(jid, "done", timeout=30)
    assert site.tries.count("slow") == 2
    assert j["attempt"] == 2


def test_404_is_not_retried(api, site):
    site.errors["gone"] = ["Unable to download webpage: HTTP Error 404: Not Found"]
    jid = api.start(media("gone"))
    j = api.wait(jid, "error")
    assert j["error"]
    assert site.tries.count("gone") == 1


# ---------------------------------------------------------------------- cancel

def test_cancel_running_and_queued(api, site):
    site.hold("run")
    run, wait = api.start(media("run")), api.start(media("wait"))
    api.wait(run, "downloading")
    assert (WORK / run).exists()

    api.client.delete(f"/api/job/{wait}")
    api.client.delete(f"/api/job/{run}")
    for jid in (run, wait):
        assert api.client.get(f"/api/job/{jid}").status_code == 404
        assert until(lambda: not (WORK / jid).exists())  # noqa: B023

    # the slot is free again without the gate ever opening, so it really stopped
    nxt = api.start(media("next"))
    api.wait(nxt, "done")
    assert site.started == ["run", "next"]
    assert not (WORK / run).exists() and not (WORK / wait).exists()


# ------------------------------------------------------------------- playlists

def test_playlist_with_some_failures(api, site):
    site.lists["mix"] = ["one", "two", "three"]
    site.titles.update(one="First", two="Second", three="Third")
    site.errors["two"] = ["HTTP Error 404: Not Found"]
    jid = api.start(media("mix"), playlist=True)
    j = api.wait(jid, "done", timeout=30)
    assert j["items_total"] == 3
    assert [f["title"] for f in j["failed"]] == ["Second"]
    assert j["failed"][0]["reason"]

    z = unzip(api, jid)
    names = z.namelist()
    assert "not downloaded.txt" in names
    assert sum(n.endswith(".mp4") for n in names) == 2
    assert "Second" in z.read("not downloaded.txt").decode("utf-8-sig")


def test_playlist_where_nothing_works(api, site):
    site.lists["dead"] = ["x", "y"]
    site.errors.update(x=["HTTP Error 404: Not Found"], y=["HTTP Error 404: Not Found"])
    jid = api.start(media("dead"), playlist=True)
    assert api.wait(jid, "error", timeout=30)["error"]
    assert not (WORK / jid).exists()


def test_same_title_twice_keeps_both(api, site):
    site.lists["twins"] = ["t1", "t2"]
    site.titles.update(t1="Intro", t2="Intro")
    jid = api.start(media("twins"), playlist=True)
    api.wait(jid, "done", timeout=30)
    z = unzip(api, jid)
    songs = [n for n in z.namelist() if n.endswith(".mp4")]
    assert len(set(songs)) == 2
    assert len({z.read(n) for n in songs}) == 2


def test_soundcloud_set_is_a_playlist_without_asking(api, site):
    site.lists["someone/sets/tunes"] = ["s1", "s2"]
    jid = api.start("https://soundcloud.com/someone/sets/tunes")
    j = api.wait(jid, "done", timeout=30)
    assert (j["items_total"], j["items_done"], j["failed"]) == (2, 2, [])


@pytest.mark.parametrize("name", ["aux", "NUL"])
def test_names_windows_keeps_for_itself(api, site, name):
    site.titles["one"] = name
    site.lists[name] = ["one", "two"]
    single = api.start(media("one"))
    assert api.wait(single, "done")["size"] > 0
    assert api.client.get(f"/api/file/{single}").content.endswith(b"one")
    jid = api.start(media(name), playlist=True)
    assert api.wait(jid, "done")["size"] > 0
    assert len(unzip(api, jid).namelist()) == 2


def test_cookies_file_lasts_the_whole_job(api, site, tmp_path, monkeypatch):
    jar = tmp_path / "cookies.txt"
    jar.write_text("# Netscape HTTP Cookie File\n"
                   ".media.example\tTRUE\t/\tFALSE\t2000000000\tsid\tabc\n")
    monkeypatch.setattr(server, "COOKIES_FILE", str(jar))
    site.lists["private"] = ["p1", "p2"]
    site.errors["p2"] = ["The read operation timed out", None]
    jid = api.start(media("private"), playlist=True)
    assert api.wait(jid, "done", timeout=30)["failed"] == []
    assert site.cookies == {"p1": "abc", "p2": "abc"}


# --------------------------------------------------------------------- cleanup

def test_janitor_leaves_unfinished_jobs_alone(api, site, monkeypatch):
    site.hold("long")
    long, queued = api.start(media("long")), api.start(media("later"))
    api.wait(long, "downloading")
    stale = WORK / "0123456789abcdef"  # shaped like a job, belongs to none
    stale.mkdir()
    for d in (stale, WORK / long):
        os.utime(d, (1, 1))
    time.sleep(0.05)
    monkeypatch.setattr(server, "JOB_TTL", 0.01)  # all three jobs are older than this
    api.start(media("nudge"), who="2.2.2.2")    # a new job wakes the janitor
    assert until(lambda: not stale.exists())
    assert (WORK / long).exists()
    assert api.job(queued)["state"] == "queued"
    monkeypatch.setattr(server, "JOB_TTL", 3600)
    site.release()
    api.wait(long, "done")
    api.wait(queued, "done")


def test_file_is_deleted_once_served(api, site):
    jid = api.start(media("song"))
    api.wait(jid, "done")
    r = api.client.get(f"/api/file/{jid}")
    assert r.status_code == 200 and r.content.endswith(b"song")
    assert until(lambda: not (WORK / jid).exists())
    assert api.client.get(f"/api/file/{jid}").status_code == 404


# ---------------------------------------------------------------------- safety

@pytest.mark.parametrize("url", [
    "http://127.0.0.1/a.pdf", "http://localhost.:80/a.pdf", "http://169.254.169.254/latest",
    "http://192.168.1.1/x.zip", "http://10.0.0.8/", "http://[::1]/a.pdf",
    "http://0.0.0.0/a.pdf", "http://[::ffff:127.0.0.1]/a.pdf",
])
def test_private_addresses_are_refused(api, url):
    assert api.start(url, ok=False).status_code == 400
    assert api.client.post("/api/info", json={"url": url}).status_code == 400


def test_plain_file(api, site, network):
    network.routes["/doc.pdf"] = (200, {"Content-Type": "application/pdf"}, b"%PDF-1.4 hi")
    jid = api.start("http://files.example/doc.pdf")
    assert api.wait(jid, "done")["filename"] == "doc.pdf"
    assert api.client.get(f"/api/file/{jid}").content == b"%PDF-1.4 hi"


def test_redirect_to_this_machine_is_refused(api, site, network):
    network.routes["/ok.pdf"] = (302, {"Location": f"http://127.0.0.1:{network.port}/secret"}, b"")
    network.routes["/secret"] = (200, {"Content-Type": "application/pdf"}, b"%PDF secret")
    jid = api.start("http://files.example/ok.pdf")
    api.wait(jid, "error", timeout=30)
    assert "/ok.pdf" in [p for _, p in network.hits]   # the redirect was really followed up
    assert "/secret" not in [p for _, p in network.hits]


def test_page_redirecting_to_this_machine_is_never_asked(api, network):
    # no fake site here: the real yt-dlp gets the page, and must not follow it home
    network.routes["/page"] = (302, {"Location": f"http://127.0.0.1:{network.port}/secret"}, b"")
    network.routes["/secret"] = (200, {"Content-Type": "text/html"}, b"<title>secret</title>")
    jid = api.start("http://files.example/page")
    api.wait(jid, "error", timeout=30)
    assert "/page" in [p for _, p in network.hits]
    assert "/secret" not in [p for _, p in network.hits]


def test_infected_file_is_never_served(api, site, monkeypatch):
    monkeypatch.setattr(server.shutil, "which",
                        lambda n, *a, **k: "clamscan" if n == "clamscan" else None)
    real = server.subprocess.Popen
    monkeypatch.setattr(server.subprocess, "Popen", lambda cmd, **k: real(
        [sys.executable, "-c", "print('x.mp4: Eicar-Test FOUND'); raise SystemExit(1)"], **k))
    jid = api.start(media("virus"))
    assert "infected" in api.wait(jid, "error")["error"]
    assert api.client.get(f"/api/file/{jid}").status_code == 404
    assert not (WORK / jid).exists()


def test_cancel_during_a_scan_frees_the_slot(api, site, monkeypatch):
    monkeypatch.setattr(server.shutil, "which",
                        lambda n, *a, **k: "clamscan" if n == "clamscan" else None)
    real = server.subprocess.Popen
    monkeypatch.setattr(server.subprocess, "Popen", lambda cmd, **k: real(
        [sys.executable, "-c", "import time; time.sleep(30)"], **k))
    jid = api.start(media("slow-scan"))
    api.wait(jid, "scanning")
    api.client.delete(f"/api/job/{jid}")
    until = time.time() + 5
    while server.running and time.time() < until:
        time.sleep(0.05)
    assert not server.running
    assert not (WORK / jid).exists()


def test_live_stream_never_reaches_ffmpeg_or_a_private_address(api, network, monkeypatch):
    # no ENDLIST means live, which yt-dlp would give to ffmpeg to fetch unchecked
    network.routes["/a.m3u8"] = (200, {"Content-Type": "application/vnd.apple.mpegurl"}, (
        "#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\n"
        f"http://127.0.0.1:{network.port}/secret\n").encode())
    network.routes["/secret"] = (200, {"Content-Type": "video/mp2t"}, b"secret")
    jid = api.start("http://files.example/a.m3u8")
    assert "live stream" in api.wait(jid, "error", timeout=30)["error"]
    assert "/secret" not in [p for _, p in network.hits]


def test_asking_for_a_piece_keeps_the_file(api, site):
    jid = api.start(media("pieces"))
    api.wait(jid, "done")
    assert api.client.get(f"/api/file/{jid}", headers={"Range": "bytes=0-1"}).status_code == 206
    assert api.client.get(f"/api/file/{jid}").status_code == 200
    assert api.client.get(f"/api/file/{jid}").status_code == 404


def test_scan_required_but_no_scanner(api, site, monkeypatch):
    monkeypatch.setattr(server, "SCAN_MODE", "required")
    monkeypatch.setattr(server.shutil, "which", lambda *a, **k: None)
    jid = api.start(media("unscanned"))
    assert "scan" in api.wait(jid, "error")["error"]
    assert api.client.get(f"/api/file/{jid}").status_code == 404


@pytest.mark.parametrize("origin,allowed", [
    ("chrome-extension://abcdefghijklmnop", True),
    ("moz-extension://1234-abcd", True),
    ("https://evil.example", False),
    ("http://127.0.0.1:9999", False),
    ("null", False),
])
def test_cors_is_for_extensions_only(api, origin, allowed):
    r = api.client.options("/api/download", headers={
        "origin": origin, "access-control-request-method": "POST"})
    assert (r.headers.get("access-control-allow-origin") == origin) is allowed


# ------------------------------------------------------- bugs found in review

def test_interrupted_transfer_keeps_the_file(api, site):
    jid = api.start(media("big"))
    api.wait(jid, "done")
    path = Path(server.jobs[jid]["path"])
    path.write_bytes(b"x" * 5_000_000)

    async def drop_halfway():
        started = asyncio.Event()

        async def receive():
            await started.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body":
                started.set()
                await asyncio.sleep(0.01)

        await server.app({
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1", "method": "GET", "scheme": "http", "root_path": "",
            "path": f"/api/file/{jid}", "raw_path": b"", "query_string": b"", "headers": [],
            "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 80),
        }, receive, send)

    asyncio.run(drop_halfway())
    assert path.exists()
    assert len(api.client.get(f"/api/file/{jid}").content) == 5_000_000
    assert not (WORK / jid).exists()


def test_cancel_between_done_and_giving_back_the_slot(api, site, monkeypatch):
    real, finished, go = server.run_job, threading.Event(), threading.Event()

    def run_job(*args):
        real(*args)
        finished.set()
        go.wait(10)

    monkeypatch.setattr(server, "run_job", run_job)
    jid = api.start(media("late"))
    assert finished.wait(10)
    api.client.delete(f"/api/job/{jid}")
    go.set()
    assert until(lambda: jid not in server.running)
    assert until(lambda: not (WORK / jid).exists(), 5)


def test_playlist_of_one_leaves_no_folder_behind(api, site):
    site.lists["lonely"] = ["only"]
    jid = api.start(media("lonely"), playlist=True)
    api.wait(jid, "done")
    assert api.client.get(f"/api/file/{jid}").status_code == 200
    assert not (WORK / jid).exists()


@pytest.fixture
def trickle(monkeypatch):
    """A server that sends a byte now and then (/slow), nothing after the headers
    (/stuck), or not even all of the headers (/headers)."""
    over = threading.Event()

    class Slow(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "100000")
            if "headers" in self.path:
                self.flush_headers()
            else:
                self.end_headers()
            while not over.wait(0.05):
                try:
                    if "stuck" not in self.path:
                        self.wfile.write(b"x")
                except OSError:
                    break

        def log_message(self, *a):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Slow)
    threading.Thread(target=httpd.serve_forever, args=(0.02,), daemon=True).start()
    monkeypatch.setattr(server, "ALLOW_PRIVATE", True)
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    over.set()
    httpd.shutdown()
    httpd.server_close()
    until(lambda: not server.running)


@pytest.mark.parametrize("path", ["slow.pdf", "stuck.pdf", "headers.pdf"])
def test_cancel_a_file_that_hardly_moves(api, trickle, path):
    jid = api.start(f"{trickle}/{path}")
    api.wait(jid, "resolving" if "headers" in path else "downloading")
    time.sleep(0.3)
    api.client.delete(f"/api/job/{jid}")
    assert until(lambda: jid not in server.running, 3)


@pytest.mark.parametrize("path", ["slow.pdf", "headers.pdf"])
def test_give_up_on_a_file_that_hardly_moves(api, trickle, path, monkeypatch):
    monkeypatch.setattr(server, "SLOW", (1024, 1), raising=False)
    monkeypatch.setattr(server, "RETRY_WAITS", (0, 0))
    jid = api.start(f"{trickle}/{path}")
    assert "next to nothing" in api.wait(jid, "error", timeout=12)["error"]


def test_slow_but_steady_is_left_alone(api, trickle, monkeypatch):
    monkeypatch.setattr(server, "SLOW", (5, 1), raising=False)  # it sends about 20 a second
    jid = api.start(f"{trickle}/slow.pdf")
    api.wait(jid, "downloading")
    time.sleep(2.5)
    j = api.job(jid)
    assert (j["state"], j["attempt"]) == ("downloading", 1)


def test_the_line_has_an_end_whoever_you_claim_to_be(api, site, monkeypatch):
    monkeypatch.setattr(server, "MAX_WAITING", 2, raising=False)
    site.hold("w0", "w1")
    ids = [api.start(media(f"w{i}"), who=f"5.5.5.{i}") for i in range(4)]
    r = api.start(media("w4"), who="5.5.5.4", ok=False)
    assert r.status_code == 429 and "line is full" in r.json()["detail"]
    api.client.delete(f"/api/job/{ids[3]}")
    api.start(media("w5"), who="5.5.5.5")


@pytest.mark.parametrize("host,ok", [
    ("127.0.0.1:7788", True), ("LocalHost", True), ("[::1]:7788", True),
    ("evil.example:7788", False), ("127.0.0.1.evil.example", False), ("", False),
    ("evil.example@127.0.0.1", False),
])
def test_only_known_hosts_when_asked_to(api, monkeypatch, host, ok):
    ask = lambda: api.client.get("/api/job/none", headers={"host": host}).status_code  # noqa: E731
    assert ask() == 404
    monkeypatch.setattr(server, "HOSTS", {"127.0.0.1", "localhost", "::1"}, raising=False)
    assert ask() == (404 if ok else 403)


@pytest.mark.parametrize("url", ["ws://127.0.0.1/x", "wss://a.example/x", "ftp://a.example/x",
                                 "//127.0.0.1/x"])
def test_other_ways_to_an_address_are_refused(url):
    with server.open_ydl(server.base_opts()) as ydl, pytest.raises(server.Refused):
        ydl.urlopen(url)


def test_data_addresses_still_work():
    with server.open_ydl(server.base_opts()) as ydl:
        assert ydl.urlopen("data:text/plain,hi").read() == b"hi"


def test_stream_pieces_on_a_private_ftp_are_never_asked(api, network):
    visits = []
    with socket.create_server(("127.0.0.1", 0)) as ftp:
        def listen():
            try:
                while True:
                    conn, _ = ftp.accept()
                    visits.append(1)
                    conn.close()
            except OSError:
                pass

        threading.Thread(target=listen, daemon=True).start()
        network.routes["/v.m3u8"] = (200, {"Content-Type": "application/vnd.apple.mpegurl"}, (
            "#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXTINF:4,\n"
            f"ftp://127.0.0.1:{ftp.getsockname()[1]}/secret.ts\n#EXT-X-ENDLIST\n").encode())
        jid = api.start("http://files.example/v.m3u8")
        err = api.wait(jid, "error", timeout=40)["error"]
    assert not visits
    assert "kind of address" in err


def test_rtmp_never_reaches_an_outside_program():
    from yt_dlp.downloader.rtmp import RtmpFD
    with pytest.raises(server.Refused):
        RtmpFD.real_download(None, "x", {"url": "rtmp://127.0.0.1/x"})


def test_errors_do_not_show_local_paths(api, site):
    site.errors["full"] = [OSError(28, "No space left on device",
                                   str(WORK / "0123456789abcdef" / "my song.mp4"))]
    jid = api.start(media("full"))
    err = api.wait(jid, "error")["error"]
    assert "No space left" in err and "my song.mp4" in err
    assert "ineedit-test" not in err and "0123456789abcdef" not in err


@pytest.mark.parametrize("msg,want", [
    (f"unable to open {WORK / 'a b.mp4'}: denied", "unable to open a b.mp4: denied"),
    ("no database in \"/home/bob smith/.mozilla/x\"", 'no database in "x"'),
    ("ffmpeg: /usr/local/bin/ffmpeg crashed", "ffmpeg: ffmpeg crashed"),
    ("bad C:\\Users\\bob\\x.txt here", "bad x.txt here"),
    ("odd page https://a.example/home/bob/x.html", "odd page https://a.example/home/bob/x.html"),
])
def test_paths_in_errors_become_plain_names(msg, want):
    assert server.clean_error(msg) == want


def test_work_folder_swept_away_by_a_temp_cleaner(api, site, monkeypatch, tmp_path):
    monkeypatch.setattr(server, "WORK", tmp_path / "gone")
    jid = api.start(media("back"))
    api.wait(jid, "done")


def test_long_foreign_titles_fit_in_a_file_name(api, site):
    # linux counts bytes, 255 of them at most
    site.lists["曲" * 150] = ["k1", "k2"]
    jid = api.start(media("曲" * 150), playlist=True)
    name = api.wait(jid, "done")["filename"]
    assert name.endswith(".zip") and len(name.encode()) <= 255
    assert len(server.sanitize("é" * 200 + ".flac").encode()) <= 251
    assert server.sanitize("é" * 200 + ".flac").endswith(".flac")


def test_title_cut_through_an_emoji(api, site):
    site.titles["half"] = "party \ud83d"
    site.lists["halves"] = ["half", "gone"]
    site.titles["gone"] = "lost \ud83d"
    site.errors["gone"] = ["HTTP Error 404: Not Found"]
    client = TestClient(server.app, raise_server_exceptions=False)
    assert client.post("/api/info", json={"url": media("half")}).status_code == 200
    for body in ({"url": media("half")}, {"url": media("halves"), "playlist": True}):
        jid = client.post("/api/download", json=body).json()["id"]
        assert until(lambda: "finished" in server.jobs[jid])  # noqa: B023
        r = client.get(f"/api/job/{jid}")
        assert r.status_code == 200 and r.json()["state"] == "done", r.json()
        assert client.get(f"/api/file/{jid}").status_code == 200


def test_names_cannot_hide_their_real_extension():
    assert server.sanitize("song\u202e3pm.exe") == "song_3pm.exe"
