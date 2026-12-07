// Demo mode: a pretend backend that runs in the browser, so the app can be shown on a public
// website without downloading anything. Built only with VITE_DEMO=1 (see README, "Demo site").
// It answers the same /api requests as api.py, with made-up songs whose downloads tick along.

const now = () => Date.now() / 1000;
const HOME = '/Users/you';
const MUSIC = `${HOME}/Music/musicdl`;
const SONG_SECONDS = 2.5;           // how long one pretend song takes to "download"

const ARTISTS = ['Nova Reyes', 'The Paper Kites Club', 'Lumen Drift', 'Kofi Ama', 'Sable & Stone', 'Juniper Vale', 'Midnight Arcade', 'Rosa Quill'];
const WORDS = ['Neon', 'Summer', 'Echoes', 'Golden', 'Afterglow', 'Static', 'Velvet', 'Signals', 'Paper', 'Hearts', 'Tides', 'Satellite', 'Honey', 'Gravity', 'Lanterns', 'Orbit'];
const pick = (list, n) => list[n % list.length];
const songName = (n) => `${pick(WORDS, n * 7 + 3)} ${pick(WORDS, n * 5 + 1)}`;
const tracksFor = (seed, count) => Array.from({ length: count }, (_, i) => {
  const n = seed * 31 + i;
  return { name: songName(n), artist: pick(ARTISTS, n), input: `https://open.spotify.com/track/demo${seed}x${i}`,
    duration: 150 + (n * 37) % 120, image: null };
});

const LIBRARY = {
  spotify: [
    { name: 'Liked Songs', input: 'spotify:saved', count: 48, kind: 'liked', image: null, owner: null },
    { name: 'Late Night Drive', id: 'p1', input: 'https://open.spotify.com/playlist/demo1', count: 24, kind: 'playlist', image: null, owner: 'you' },
    { name: 'Gym Bangers', id: 'p2', input: 'https://open.spotify.com/playlist/demo2', count: 31, kind: 'playlist', image: null, owner: 'you' },
    { name: 'Sunday Morning', id: 'p3', input: 'https://open.spotify.com/playlist/demo3', count: 17, kind: 'playlist', image: null, owner: 'a friend' },
  ],
  soundcloud: [
    { name: 'Likes', input: 'https://soundcloud.com/you/likes', count: 36, kind: 'liked', image: null, owner: null },
    { name: 'Bedroom Edits', id: 's1', input: 'https://soundcloud.com/you/sets/bedroom-edits', count: 12, kind: 'playlist', image: null, owner: 'you' },
  ],
};

const folders = { [HOME]: ['Desktop', 'Documents', 'Downloads', 'Music'], [`${HOME}/Music`]: ['musicdl'],
  [MUSIC]: ['Gym Bangers', 'Late Night Drive'] };

let nextId = 1;
let lastTick = now();
let autostart = false;
let intervalHours = 12;
const jobs = [];
const watches = [{ id: 1, service: 'spotify', kind: 'playlist', list_id: 'p1', input: LIBRARY.spotify[1].input,
  name: 'Late Night Drive', format: 'mp3', output: `${MUSIC}/Late Night Drive`, split: false, created: now() - 86400 * 3,
  last_checked: now() - 3600 * 2, next_check: now() + 3600 * 10, last_new: 2, last_error: null, checking: false,
  songs: 24, downloaded: 23, pending: 0, failed: [{ song: 'demo-failed', title: 'Kofi Ama - Paper Orbit', status: 'failed' }] }];

function classify(item) {
  const spotify = item.match(/(?:open\.spotify\.com\/(?:intl-[a-z]{2}\/)?|spotify:)(track|album|playlist|artist)[/:]/i);
  if (/^spotify:(saved|liked)$/i.test(item)) return { source: 'spotify', kind: 'collection' };
  if (spotify) return { source: 'spotify', kind: spotify[1].toLowerCase() === 'track' ? 'track' : 'collection' };
  if (/soundcloud\.com/i.test(item)) return { source: 'soundcloud', kind: /\/sets\/|\/likes$/.test(item) ? 'collection' : 'track' };
  return { source: 'search', kind: 'track' };
}

function addJob(input, { title = null, output = MUSIC, format = 'mp3', status = 'queued', top = false, done = 0, total = null } = {}) {
  const queued = jobs.filter((job) => job.status === 'queued').map((job) => job.position);
  const position = !queued.length ? 0 : top ? Math.min(...queued) - 1 : Math.max(...queued) + 1;
  const { source, kind } = classify(input);
  const job = { id: nextId++, input, title, source, kind, format, output, split: false, status, done,
    total: total ?? (kind === 'collection' ? 8 + (nextId * 7) % 20 : 1), log: [], added: now(), started: null, finished: null, position };
  if (status === 'done' || status === 'failed') { job.started = now() - 60; job.finished = now() - 30; }
  if (status === 'failed') job.log = ['! No match found for this song on YouTube Music'];
  jobs.push(job);
  return job;
}

// Starting queue, so there's something to look at straight away.
addJob('Midnight Arcade - Golden Static', { status: 'done', done: 1 });
addJob('Rosa Quill - Velvet Tides', { status: 'failed', done: 0 });
addJob('https://open.spotify.com/playlist/demo2', { title: 'Gym Bangers', output: `${MUSIC}/Gym Bangers`, status: 'running', done: 0, total: 12 });
addJob('Nova Reyes - Satellite Hearts');
addJob('https://soundcloud.com/you/sets/bedroom-edits', { title: 'Bedroom Edits', output: `${MUSIC}/Bedroom Edits` });
addJob('Lumen Drift - Honey Gravity');
addJob('https://open.spotify.com/album/demo4', { title: 'Juniper Vale - Lanterns (Album)' });
addJob('Sable & Stone - Paper Orbit');
addJob('Kofi Ama - Neon Signals');
jobs.find((job) => job.status === 'running').started = now();

// Move the pretend downloads along: one at a time, front of the queue first, like the real worker.
function tick() {
  let budget = now() - lastTick;
  lastTick = now();
  while (budget > 0) {
    let job = jobs.find((item) => item.status === 'running');
    if (!job) {
      const queued = jobs.filter((item) => item.status === 'queued').sort((a, b) => a.position - b.position || a.id - b.id);
      if (!queued.length) return;
      job = queued[0];
      Object.assign(job, { status: 'running', started: now(), progress: 0 });
    }
    const used = Math.min(budget, (job.total - job.done) * SONG_SECONDS - (job.progress || 0));
    job.progress = (job.progress || 0) + used;
    budget -= used;
    const done = Math.min(job.total, Math.floor(job.progress / SONG_SECONDS));
    for (let n = job.done; n < done; n += 1) {
      const name = job.source === 'search' ? job.input : `${pick(ARTISTS, job.id + n)} - ${songName(job.id + n)}`;
      job.log.push(`Downloaded "${name}": https://music.youtube.com/watch?v=demo`);
    }
    if (job.kind === 'collection' && !job.log.some((line) => line.startsWith('Found'))) job.log.unshift(`Found ${job.total} songs in ${job.title || 'playlist'} (Playlist)`);
    job.done = done;
    if (job.done >= job.total) Object.assign(job, { status: 'done', finished: now() });
  }
}

const watchState = () => ({ intervalHours, choices: [1, 3, 6, 12, 24, 168], watches, autostart: { enabled: autostart, system: 'Demo' } });
const demoOnly = (message) => { throw new Error(message); };

export async function demoRequest(path, options = {}) {
  await new Promise((resolve) => setTimeout(resolve, 120));     // feel like a real request
  const url = new URL(path, 'http://demo');
  const body = options.body ? JSON.parse(options.body) : {};
  const route = `${options.method || 'GET'} ${url.pathname}`;
  tick();
  switch (route) {
    case 'GET /api/state':
      return { jobs: [...jobs].sort((a, b) => b.id - a.id).map((job) => ({ ...job, log: job.log.slice(-80) })), defaultOutput: MUSIC, ffmpeg: true };
    case 'GET /api/accounts':
      return { accounts: [
        { service: 'spotify', name: 'Spotify', loginConfigured: true, connected: true, method: 'oauth', displayName: 'Demo listener', avatarUrl: null, needsReconnect: false },
        { service: 'soundcloud', name: 'SoundCloud', loginConfigured: false, browserLogin: true, tokenPaste: true, connected: true, method: 'browser', displayName: 'demo-beats', avatarUrl: null, needsReconnect: false },
      ] };
    case 'GET /api/library':
      return { items: LIBRARY[url.searchParams.get('service')] || [] };
    case 'GET /api/library/tracks': {
      const service = url.searchParams.get('service'); const id = url.searchParams.get('id') || url.searchParams.get('kind');
      const entry = (LIBRARY[service] || []).find((item) => (item.id || item.kind) === id) || { count: 10 };
      return { tracks: tracksFor(id.length + id.charCodeAt(id.length - 1), entry.count) };
    }
    case 'POST /api/jobs': {
      const active = new Map(jobs.filter((job) => job.status === 'queued' || job.status === 'running').map((job) => [job.input, job]));
      const items = [...new Set(body.items || [])].filter((item) => !active.has(item));
      const added = (body.top ? [...items].reverse() : items).map((item) => addJob(item, { title: body.titles?.[item] || null,
        format: body.format, output: body.folder ? `${body.output}/${body.folder}` : body.output, top: body.top }).id);
      return { added: body.top ? added.reverse() : added };
    }
    case 'POST /api/reorder': {
      const moving = body.ids.map((id) => jobs.find((job) => job.id === id && job.status === 'queued')).filter(Boolean);
      const slots = moving.map((job) => job.position).sort((a, b) => a - b);
      moving.forEach((job, index) => { job.position = slots[index]; });
      return { ok: true };
    }
    case 'POST /api/cancel': {
      const index = jobs.findIndex((job) => job.id === body.id && job.status === 'queued');
      if (index >= 0) jobs.splice(index, 1);
      return { ok: true, removed: index >= 0 };
    }
    case 'POST /api/retry': {
      const job = jobs.find((item) => item.id === body.id && item.status === 'failed');
      if (job) {
        const queued = jobs.filter((item) => item.status === 'queued').map((item) => item.position);
        Object.assign(job, { status: 'queued', done: 0, log: [], progress: 0, started: null, finished: null, position: queued.length ? Math.max(...queued) + 1 : 0 });
      }
      return { ok: true };
    }
    case 'POST /api/clear':
      for (let i = jobs.length - 1; i >= 0; i -= 1) if (jobs[i].status === 'done' || jobs[i].status === 'failed') jobs.splice(i, 1);
      return { ok: true };
    case 'GET /api/browse': {
      const current = url.searchParams.get('path') || MUSIC;
      const known = folders[current] ? current : MUSIC;
      return { path: known, parent: known === '/' ? null : known.replace(/\/[^/]+$/, '') || '/', dirs: folders[known] || [],
        home: HOME, music: `${HOME}/Music`, roots: ['/'] };
    }
    case 'POST /api/mkdir': {
      const parent = body.path || MUSIC; const made = `${parent}/${body.name}`;
      folders[parent] = [...new Set([...(folders[parent] || []), body.name])].sort(); folders[made] = folders[made] || [];
      return { ok: true, path: made };
    }
    case 'GET /api/watches':
      return watchState();
    case 'POST /api/watches': {
      watches.push({ id: watches.length + 1, service: body.service, kind: body.kind, input: body.input, name: body.name, format: body.format,
        output: `${body.output}/${body.name}`, last_checked: now(), next_check: now() + intervalHours * 3600, last_new: 0, last_error: null,
        checking: false, songs: 0, downloaded: 0, pending: 0, failed: [] });
      return watchState();
    }
    case 'POST /api/watches/remove':
      watches.splice(watches.findIndex((watch) => watch.id === body.id) >>> 0, 1);
      return watchState();
    case 'POST /api/watches/check': {
      const watch = watches.find((item) => item.id === body.id);
      if (watch) Object.assign(watch, { last_checked: now(), next_check: now() + intervalHours * 3600, last_new: 0 });
      return watchState();
    }
    case 'POST /api/watches/retry': {
      const watch = watches.find((item) => item.id === body.id);
      if (watch) { watch.failed.forEach((song) => addJob(song.title, { output: watch.output })); watch.failed = []; }
      return watchState();
    }
    case 'POST /api/watches/interval':
      intervalHours = body.hours;
      watches.forEach((watch) => { watch.next_check = (watch.last_checked || now()) + intervalHours * 3600; });
      return watchState();
    case 'POST /api/autostart':
      autostart = !!body.enabled;
      return watchState();
    case 'POST /api/open':
      return demoOnly('This is the demo: in the app this opens the folder on your computer.');
    case 'POST /api/accounts/disconnect':
      return demoOnly('The demo accounts stay connected. In the app, Disconnect deletes your saved login.');
    default:
      return demoOnly('That part needs the app running on your computer. Download it to try it for real.');
  }
}
