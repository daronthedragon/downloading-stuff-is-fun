// Thin remote for the local app — this extension downloads nothing itself, it
// just hands a URL to http://127.0.0.1:7788 and reports back.

const API = 'http://127.0.0.1:7788';
const TITLE = 'download this page';
const POLL_MS = 1000;
const MAX_MISSES = 15;  // failed polls in a row before we call the app gone

const badge = (text, color = '#555') => {
  chrome.action.setBadgeText({ text });
  chrome.action.setBadgeBackgroundColor({ color });
};

const notify = (title, message) =>
  chrome.notifications.create({
    type: 'basic',
    iconUrl: chrome.runtime.getURL('icon.png'),
    title,
    message: String(message).slice(0, 400),
  });

// ---------------------------------------------------------------- jobs
// Chrome stops this worker whenever it feels idle, so running jobs also live in
// session storage, and an alarm wakes us up to carry on.

const jobs = new Map();      // id -> { url, mode, misses, state, progress, ... }
const starting = new Set();  // links being handed over right now
let polling = false;

const loaded = chrome.storage.session.get('jobs').then(({ jobs: saved }) => {
  for (const [id, job] of saved || []) jobs.set(id, job);
});

const save = () => chrome.storage.session.set({ jobs: [...jobs] });

function describe(job) {
  if (job.state === 'queued') return job.position ? `waiting, number ${job.position} in line` : 'waiting';
  if (job.state === 'resolving') return 'looking it up';
  if (job.state === 'retrying') return 'hit a snag, trying again';
  if (job.state === 'processing') return 'converting';
  if (job.state === 'scanning') return 'virus scan';
  const parts = [];
  if (job.items_total) parts.push(`${job.items_done || 0} of ${job.items_total}`);
  if (job.progress != null) parts.push(`${Math.round(job.progress)}%`);
  return ['downloading', ...parts].join(' ');
}

// one job: its percent. several: how many are left.
function show() {
  const live = [...jobs.values()];
  if (!live.length) return;
  const [job] = live;
  if (live.length > 1) badge(String(live.length));
  else if (job.state === 'downloading' && job.progress != null) badge(`${Math.round(job.progress)}`);
  else badge(job.state === 'processing' || job.state === 'scanning' ? '···' : '…');
  chrome.action.setTitle({
    title: live.slice(0, 8).map(j => `${j.filename || j.url} (${describe(j)})`).join('\n'),
  });
}

function flash(text, color) {
  if (jobs.size) return show();  // others still going, keep their count up
  badge(text, color);
  chrome.action.setTitle({ title: TITLE });
  setTimeout(() => { if (!jobs.size) badge(''); }, 5000);
}

async function drop(id) {
  jobs.delete(id);
  await save();
}

// ---------------------------------------------------------------- server

// the app's own words for what went wrong
async function reason(r) {
  const data = await r.json().catch(() => null);
  const detail = data?.detail;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail) && detail.length) return detail.map(d => d.msg).join(', ');
  return `the app answered with error ${r.status}.`;
}

const isSoundCloud = url => {
  try { return /(^|\.)soundcloud\.com$/i.test(new URL(url).hostname); } catch { return false; }
};

async function send(url, mode) {
  if (!url || !/^https?:/i.test(url)) {
    notify('nothing to download', 'that page has no link to work with.');
    return;
  }
  if (isSoundCloud(url)) mode = 'audio';  // there's no video there
  await loaded;

  const key = `${mode} ${url}`;  // a double click is still one download
  if (starting.has(key) || [...jobs.values()].some(j => `${j.mode} ${j.url}` === key)) return;
  starting.add(key);
  if (!jobs.size) badge('…');
  try {
    let r;
    try {
      r = await fetch(`${API}/api/download`, {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ url, mode, quality: 'max', audioFormat: 'mp3' }),
      });
    } catch {
      flash('!', '#c33');
      notify('app not running', 'start the app (start.bat), then try again.');
      return;
    }
    const id = r.ok && (await r.json().catch(() => null))?.id;
    if (!id) {
      flash('!', '#c33');
      notify('could not download', await reason(r));
      return;
    }
    jobs.set(id, { url, mode, misses: 0, state: 'queued', progress: null });
    await save();
  } finally {
    starting.delete(key);
  }
  poll();
}

// a name chrome.downloads accepts: no folders, no reserved names, not too long
function safeName(name) {
  let s = String(name || '')
    .replace(/[\\/:*?"<>|~\p{Cc}\p{Cf}]/gu, '_')
    .replace(/^[.\s]+|[.\s]+$/g, '');
  if (/^(con|prn|aux|nul|com\d|lpt\d)(\.|$)/i.test(s)) s = '_' + s;
  if (s.length > 150) {
    const ext = s.match(/\.\w{1,8}$/)?.[0] || '';
    s = s.slice(0, 150 - ext.length).replace(/[\ud800-\udbff]$/, '').trimEnd() + ext;
  }
  return s;
}

async function fetchFile(id, job) {
  const url = `${API}/api/file/${id}`;
  const filename = safeName(job.filename);
  try {
    await chrome.downloads.download(filename ? { url, filename, conflictAction: 'uniquify' } : { url });
  } catch {
    await chrome.downloads.download({ url });  // chrome disliked the name: let the app name it
  }
}

async function finish(id, job) {
  await drop(id);  // first, so a restart can't save the same file twice
  try {
    await fetchFile(id, job);
  } catch (e) {
    flash('!', '#c33');
    notify('could not save the file', e?.message || 'the browser refused the download.');
    return;
  }
  flash('✓', '#2a7');
  const failed = job.failed || [];
  const lines = [];
  if (job.note) lines.push(job.note);
  if (failed.length) {
    lines.push(`${failed.length} ${failed.length === 1 ? "track didn't" : "tracks didn't"} make it:`);
    for (const f of failed.slice(0, 3)) lines.push(`${f.title || 'untitled'} (${f.reason || 'unknown reason'})`);
    if (failed.length > 3) lines.push(`and ${failed.length - 3} more, listed in the zip`);
  }
  if (lines.length) notify(failed.length ? 'saved, with gaps' : 'saved', lines.join('\n'));
}

async function check(id) {
  const old = jobs.get(id);
  if (!old) return;
  let job;
  try {
    const r = await fetch(`${API}/api/job/${id}`, { signal: AbortSignal.timeout(10000) });
    if (r.status === 404) {
      await drop(id);
      flash('!', '#c33');
      notify('download is gone', 'it was removed, or the app was restarted. send the page again if you still want it.');
      return;
    }
    if (!r.ok) throw new Error(await reason(r));
    job = await r.json();
  } catch {
    if (++old.misses < MAX_MISSES) return;
    await drop(id);
    flash('!', '#c33');
    notify('lost the app', 'it stopped answering. start it again (start.bat), then send the page again.');
    return;
  }

  if (job.state === 'done') return finish(id, job);
  if (job.state === 'error') {
    await drop(id);
    flash('!', '#c33');
    notify('could not download', job.error || 'unknown error');
    return;
  }
  const { state, progress, position, items_total, items_done, filename } = job;
  jobs.set(id, { ...old, misses: 0, state, progress, position, items_total, items_done, filename });
}

// one loop for every job, so ten downloads don't mean ten timers
async function poll() {
  await loaded;
  if (polling || !jobs.size) return;
  polling = true;
  chrome.alarms.create('poll', { periodInMinutes: 0.5 });
  try {
    while (jobs.size) {
      show();
      await new Promise(r => setTimeout(r, POLL_MS));
      await Promise.all([...jobs.keys()].map(check));
      await save();
    }
  } finally {
    polling = false;
  }
  if (jobs.size) return poll();
  chrome.alarms.clear('poll');
}

// ---------------------------------------------------------------- events

chrome.alarms.onAlarm.addListener(() => loaded.then(() => {
  if (jobs.size) poll();
  else { chrome.alarms.clear('poll'); badge(''); }
}));

chrome.action.onClicked.addListener(tab => send(tab.url, 'auto'));

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({ id: 'dl-video', title: 'Download this (video)', contexts: ['page', 'link', 'video'] });
    chrome.contextMenus.create({ id: 'dl-audio', title: 'Download this (audio only)', contexts: ['page', 'link', 'video', 'audio'] });
  });
});

chrome.contextMenus.onClicked.addListener((info, tab) => {
  // players often have a blob: source, which means nothing outside the page
  const url = [info.linkUrl, info.srcUrl, info.pageUrl, tab?.url].find(u => /^https?:/i.test(u || ''));
  send(url, info.menuItemId === 'dl-audio' ? 'audio' : 'auto');
});

poll();  // pick up anything left from before the worker was stopped
