# downloading stuff is fun

Paste a link, get the file. A media downloader that runs on your own machine —
nothing is uploaded, no account, no ads, no watermarks.

**Live site: [downloadingstuffis.fun](https://downloadingstuffis.fun)** ·
**Source: [github.com/daronthedragon/downloading-stuff-is-fun](https://github.com/daronthedragon/downloading-stuff-is-fun)**

[![downloading stuff is fun](docs/screenshot.png)](https://downloadingstuffis.fun)

Backed by [yt-dlp](https://github.com/yt-dlp/yt-dlp) (1800+ sites: YouTube, SoundCloud, TikTok,
Instagram, X, Twitch, Reddit, Vimeo, Bandcamp, …) and ffmpeg.

**Not just media.** Media sites go through yt-dlp; anything
else — a PDF, a zip, an image, any direct link — falls through to a plain fetch, with the real
file type detected from its contents so it lands with a name that opens.

**Files are virus scanned** with ClamAV, if it's installed, before they're handed over. Anything
infected is deleted and never served.

## Site, or run it yourself?

|  | Site | Local |
| --- | --- | --- |
| Works on phones | ✅ | ❌ |
| Any file behind a link (pdf, zip, image…) | ✅ | ✅ |
| Virus scanned | ✅ | if ClamAV installed |
| Nothing to install | ✅ | ❌ |
| SoundCloud, Vimeo, Reddit, X, direct links | ✅ | ✅ |
| **YouTube** | ❌ blocked | ✅ works |
| Your own logins for private/age-gated media | ❌ | ✅ |

YouTube refuses downloads coming from servers, so the site can't do it — but the app runs from
your own connection, where it works normally. Everything else works either way.

## Run it yourself

The site can't fetch YouTube (Google blocks servers), but your own machine can. Clone it:

```bash
git clone https://github.com/daronthedragon/downloading-stuff-is-fun.git
cd downloading-stuff-is-fun
```

then double-click `start.bat`, or run it from a terminal (Windows only):

```bat
.\start.bat
```

First run builds a virtualenv and installs dependencies, then opens
<http://127.0.0.1:7788>. After that it skips straight to starting.

`start.bat` also repairs itself: if the install is broken or half finished, or the requirements
changed, it reinstalls what's needed. If this copy is already running it just opens the page.

If something else is on port 7788 (another program, or another or older copy of this app),
`start.bat` leaves it alone, tells you, and uses the next free port. The browser extension only
knows 7788, so it keeps talking to the other one until you close it.

Requires Python 3.11+ and ffmpeg on PATH (`winget install Gyan.FFmpeg`).

If YouTube asks you to prove you're not a bot, `build-pot.bat` sets up an optional helper that can
get past it. Run `start.bat` once first. It needs [Node](https://nodejs.org).

## How to use it

1. **Paste a link**, or a whole list of them — any page with media on it.
2. **Pick a mode:**
   - **auto** — video + audio together (mp4)
   - **audio** — audio only, converted to mp3/opus/m4a/flac/wav, tagged with cover art
   - **mute** — video with no sound
3. **Hit download.** You'll see live progress — percent, size, speed, time left — then each file
   saves through your browser. It may ask if the page can download several files: say allow.

Open **settings** for quality cap, output container, subtitles, whole playlists/albums
(delivered as a zip), and which browser to borrow cookies from. Your choices are remembered.

### Several at once

Extra links wait in line and start by themselves, oldest first. With `start.bat`, three run at a
time. You can add more while others run, cancel any of them, and retry the ones that failed.

If the network drops out or a site is briefly overloaded, a download gets up to three tries. A
dead link or a locked track isn't retried, since asking again won't change the answer.

### Playlists

Tracks are fetched one by one and zipped in order. If some can't be downloaded you still get the
rest, plus a `not downloaded.txt` in the zip saying which ones are missing and why. The job only
fails if no track worked.

### SoundCloud

- **Tracks, sets, albums, profiles and likes** all work. Paste the link; anything that's a list
  comes as a zip without ticking the playlist box. Short `on.soundcloud.com` links and private
  share links (ending in `/s-...`) work too.
- **It's always audio.** You get the best quality SoundCloud offers for that track, converted to
  the format you picked. Choose **original (no re-encode)** to keep it exactly as it came.
- **The artist's own upload** is used when they've turned on downloads. SoundCloud only gives it
  to people who are signed in, so pick your browser under cookies.
- **Previews aren't songs.** For some tracks SoundCloud only hands out a 30 second preview. Those
  are reported as failed, never saved as if they were the full thing.
- **Go+ tracks aren't supported.** They're streamed encrypted, so there's no file to fetch.
- **Big lists take a while.** SoundCloud limits how often you can ask, so long lists are
  deliberately slowed down a little.

### When a site says no

Most failures mean the site wants you signed in.

1. **Settings → cookies from browser.** Pick a browser you're logged into; the app reuses that
   session. **Quit the browser completely first** — it locks its cookie database while running.
   Chromium 127+ also ties cookie encryption to the browser, so if extraction still fails,
   export a `cookies.txt` with a browser extension instead and point the app at it, in Command
   Prompt (in PowerShell the first line is `$env:INEEDIT_COOKIES_FILE = "C:\path\to\cookies.txt"`):

   ```bat
   set INEEDIT_COOKIES_FILE=C:\path\to\cookies.txt
   .\start.bat
   ```

   It's used for every download where no browser is picked. Treat that file like a password.
   It applies to every visitor's downloads, so don't use it on a copy other people can reach.
2. **Close the app and run `update.bat`.** Sites change constantly and most breakage is just a stale extractor.
3. **Paid and subscription audio can't be downloaded.** Spotify, Apple Music, Tidal and Amazon
   Music are encrypted end to end, and paid tiers like SoundCloud Go+ serve an encrypted stream
   instead of a file. There's nothing there to fetch — that's how they're built, and this tool
   won't try to get around it.
4. **Live streams have to finish first.** Try again once the stream is over.

## Browser extension

`extension/` is a companion for a local instance: click the toolbar button on any page and it
hands that tab's URL to the app running on `127.0.0.1:7788`. The badge shows progress, or how many
are left when you send several, and the files land in your Downloads folder. Right-click gives you
video or audio-only.

It contains no downloading logic of its own — it's a remote control for the app.

Load it in Chrome or Edge: `chrome://extensions` → enable **Developer mode** → **Load unpacked**
→ pick the `extension` folder. The app has to be running.

Note the server only accepts cross-origin calls from browser extensions, never from ordinary web pages — otherwise any site you visited could drive your
downloader.

## API

The frontend is just a client of these — script against them if you like.

| endpoint | does |
| --- | --- |
| `POST /api/info` `{url, cookiesFrom}` | title, uploader, duration, thumbnail, available heights, `note` |
| `POST /api/download` `{url, mode, quality, audioFormat, videoFormat, playlist, subtitles, cookiesFrom}` | puts a job in line, returns `{id}` |
| `GET /api/job/{id}` | state, percent, bytes, speed, eta, and the fields below |
| `GET /api/file/{id}` | the finished file (deleted from disk once sent) |
| `DELETE /api/job/{id}` | stop a job, waiting or running, and remove its files |
| `GET /api/health` | yt-dlp version, scanner status, PO helper status |

A job's `state` is `queued`, `resolving`, `downloading`, `processing`, `retrying`, `scanning`,
`done` or `error`. Along with it:

| field | is |
| --- | --- |
| `position` | place in line, only while queued |
| `attempt` | which try this is, 1 to 3 |
| `items_total`, `items_done` | playlist tracks, `null` for a single file |
| `failed` | tracks a playlist skipped: `[{title, reason}]` |
| `note` | a remark about a finished job, or `null` |
| `error` | what went wrong, when the state is `error` |

`POST /api/download` answers 429 when you already have `INEEDIT_MAX_QUEUE` unfinished jobs, or when
`INEEDIT_MAX_WAITING` jobs are waiting in total. Send bodies as `Content-Type: application/json`.

Files land in a temp dir and are removed the moment you download them. Leftovers older than an
hour are swept the next time a download starts.

## Config

| env var | default |
| --- | --- |
| `INEEDIT_HOST` | `127.0.0.1` |
| `INEEDIT_HOSTS` | unset, any name — comma list of addresses the app answers to (`start.bat` sets `127.0.0.1,localhost`) |
| `INEEDIT_PORT` | `7788` |
| `INEEDIT_WORKDIR` | system temp `/ineedit` |
| `INEEDIT_JOB_TTL` | `3600` seconds |
| `INEEDIT_MAX_JOBS` | `4` — jobs running at once, overall |
| `INEEDIT_MAX_PER_IP` | `1` — jobs running at once per visitor (`start.bat` sets `3`) |
| `INEEDIT_MAX_QUEUE` | `20` — unfinished jobs per visitor, waiting ones included (`start.bat` sets `200`) |
| `INEEDIT_MAX_WAITING` | `500` — jobs waiting in line, everyone's together |
| `INEEDIT_MAX_SIZE_GB` | `4` — biggest download; a whole playlist counts as one |
| `INEEDIT_COOKIES_FILE` | unset — a `cookies.txt` to use when no browser is picked |
| `INEEDIT_SCAN` | `auto` (`required` refuses unscanned files, `off` disables; with `auto`, a file is still handed over if the scan itself fails) |
| `INEEDIT_ALLOW_PRIVATE` | unset — LAN/loopback URLs are refused (SSRF guard) |

**Keep it on localhost.** There's no authentication — anyone who can reach the port can make
your machine fetch arbitrary URLs. To expose it, put a reverse proxy with auth in front.

`INEEDIT_HOSTS` stops a web page from reaching your copy through a domain of its own. If you change
`INEEDIT_HOST` so other devices can connect, set it too, to the names or addresses they'll use, and
keep `127.0.0.1` in the list. For example: `127.0.0.1,localhost,192.168.1.20`.

Values you set yourself win over the ones in `start.bat`.

## Tests

```bat
.venv\Scripts\python.exe -m pip install pytest httpx
.venv\Scripts\python.exe -m pytest tests
```

They run offline and take a minute or two.

## Help

Found a bug or a site that won't work?
[Open an issue](https://github.com/daronthedragon/downloading-stuff-is-fun/issues).

## Legal

This is a tool; what you point it at is on you. Download things you own, things licensed to
allow it, or things you have permission to take. Taking copyrighted material you have no rights
to generally breaks the site's terms of service and may break copyright law where you live.
DRM-protected content is not supported and won't be.

## License

[AGPL-3.0](LICENSE) — use it, modify it, run it. If you distribute a modified version or run it
as a service, your changes have to stay open under the same license.
