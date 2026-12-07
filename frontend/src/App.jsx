import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

const LINK_RE = /(https?:\/\/(?:open\.spotify\.com|(?:www\.|m\.|on\.)?soundcloud\.com)\/[^\s"'<>]+|spotify:(?:track|album|playlist|artist):[A-Za-z0-9]+)/gi;
const FORMATS = ['mp3', 'flac', 'm4a', 'opus', 'ogg', 'wav'];
const activeStatuses = new Set(['queued', 'running']);
const QUEUE_PREVIEW_LIMIT = 5;
const JOB_DRAG_TYPE = 'application/x-musicdl-job'; // dragging a queue item, not dropping links in

// Demo builds (VITE_DEMO=1) answer from a pretend backend in the browser; normal builds leave it out.
const DEMO = import.meta.env.VITE_DEMO === '1';
const DOWNLOAD_URL = import.meta.env.VITE_DOWNLOAD_URL || '#';

async function request(path, options) {
  if (DEMO) return (await import('./demo.js')).demoRequest(path, options);
  const response = await fetch(path, options);
  let data = {};
  try { data = await response.json(); } catch { /* non-JSON error */ }
  if (!response.ok) throw new Error(data.error || data.detail || `Request failed (${response.status})`);
  return data;
}

function extract(text, allowSearch = false) {
  const links = [...new Set((text.match(LINK_RE) || []).map((item) => item.replace(/[),.]+$/, '')))];
  if (links.length || !allowSearch) return links;
  return text.split(/\n|;/).map((item) => item.trim()).filter(Boolean);
}

function ago(seconds) {
  if (!seconds) return 'never';
  const diff = Math.round(Date.now() / 1000 - seconds); const size = Math.abs(diff);
  const text = size < 90 ? 'a minute' : size < 5400 ? `${Math.round(size / 60)} min` : size < 129600 ? `${Math.round(size / 3600)} h` : `${Math.round(size / 86400)} days`;
  return diff >= 0 ? `${text} ago` : `in ${text}`;
}
const intervalLabel = (hours) => hours === 168 ? 'week' : `${hours} hour${hours === 1 ? '' : 's'}`;
const plural = (count, word) => `${count} ${word}${count === 1 ? '' : 's'}`;

// What a queue item is called. Spotify links get their real name from the backend (job.title)
// a moment after they're queued; until then show what kind of link it is rather than the raw URL.
const SPOTIFY_KINDS = { playlist: 'playlist', album: 'album', artist: 'artist', track: 'song' };
function jobLabel(job) {
  if (job.title) return job.title;
  if (/^spotify:(saved|liked)$/i.test(job.input)) return 'Spotify Liked Songs';
  if (job.source === 'search') return job.input;
  const spotify = job.input.match(/(?:open\.spotify\.com\/(?:intl-[a-z]{2}\/)?|spotify:)(track|album|playlist|artist)[/:]/i);
  if (spotify) return `Spotify ${SPOTIFY_KINDS[spotify[1].toLowerCase()]}`;
  return job.input.replace(/^https?:\/\/(www\.)?/, '').replace(/\?.*$/, '');
}

function Modal({ title, children, onClose, className = '' }) {
  return <div className="overlay" onMouseDown={(event) => event.target === event.currentTarget && onClose()}>
    <section className={`dialog ${className}`} role="dialog" aria-modal="true" aria-label={title}>
      {children}
    </section>
  </div>;
}

function App() {
  const [snapshot, setSnapshot] = useState({ jobs: [], defaultOutput: '', ffmpeg: true });
  const [accounts, setAccounts] = useState([]);
  const [outDir, setOutDir] = useState(() => { try { return localStorage.getItem('out') || ''; } catch { return ''; } });
  const [format, setFormat] = useState(() => { try { return localStorage.getItem('fmt') || 'mp3'; } catch { return 'mp3'; } });
  const [split, setSplit] = useState(() => { try { return localStorage.getItem('split') === '1'; } catch { return false; } });
  const [text, setText] = useState('');
  const [toast, setToast] = useState('');
  const [modal, setModal] = useState('');
  const [busy, setBusy] = useState(false);
  const [openLogs, setOpenLogs] = useState(() => new Set());
  const [showAllQueued, setShowAllQueued] = useState(false);
  const [draggedJob, setDraggedJob] = useState(null);
  const [dropTarget, setDropTarget] = useState(null);
  const [folderPath, setFolderPath] = useState('');
  const [folderInfo, setFolderInfo] = useState(null);
  const [folderName, setFolderName] = useState('');
  const [folderError, setFolderError] = useState('');
  const [setupService, setSetupService] = useState('');
  const [clientId, setClientId] = useState('');
  const [clientSecret, setClientSecret] = useState('');
  const [setupError, setSetupError] = useState('');
  const [token, setToken] = useState('');
  const [tokenError, setTokenError] = useState('');
  const [browserStatus, setBrowserStatus] = useState({ state: 'idle' });
  const [libraryService, setLibraryService] = useState('');
  const [libraryItems, setLibraryItems] = useState([]);
  const [libraryEntry, setLibraryEntry] = useState(null);
  const [tracks, setTracks] = useState([]);
  const [picked, setPicked] = useState(() => new Set());
  const [lastClick, setLastClick] = useState(-1);
  const [libraryFilter, setLibraryFilter] = useState('');
  const [libraryError, setLibraryError] = useState('');
  const [libraryLoading, setLibraryLoading] = useState(false);
  const [watchState, setWatchState] = useState({ watches: [], intervalHours: 12, choices: [], autostart: {} });
  const [openFailures, setOpenFailures] = useState(() => new Set());
  const dragDepth = useRef(0);
  const trackRequestId = useRef(0);
  const [dragging, setDragging] = useState(false);
  const toastTimer = useRef();
  const browserTimer = useRef();

  const notify = useCallback((message, ms = 2500) => {
    setToast(message);
    clearTimeout(toastTimer.current);
    toastTimer.current = setTimeout(() => setToast(''), ms);
  }, []);

  const refresh = useCallback(async () => {
    const data = await request('/api/state');
    setSnapshot(data);
    setOutDir((current) => {
      if (current) return current;
      try { return localStorage.getItem('out') || data.defaultOutput; } catch { return data.defaultOutput; }
    });
  }, []);

  const loadAccounts = useCallback(async () => {
    const data = await request('/api/accounts');
    setAccounts(data.accounts || []);
  }, []);

  useEffect(() => {
    let alive = true;
    const tick = async () => {
      try {
        const data = await request('/api/state');
        if (alive) {
          setSnapshot(data);
          setOutDir((current) => {
            if (current) return current;
            try { return localStorage.getItem('out') || data.defaultOutput; } catch { return data.defaultOutput; }
          });
        }
      } catch { /* backend can be starting while the frontend dev server is already open */ }
    };
    tick();
    const timer = setInterval(tick, 1000);
    loadAccounts().catch((error) => { if (alive) setToast(`Couldn't load accounts: ${error.message}`); });
    return () => { alive = false; clearInterval(timer); clearTimeout(toastTimer.current); clearTimeout(browserTimer.current); };
  }, [loadAccounts]);

  useEffect(() => {
    const params = new URLSearchParams(location.search);
    if (params.has('connected')) notify(`Connected ${params.get('connected') === 'spotify' ? 'Spotify' : 'SoundCloud'}${params.get('as') ? ` as ${params.get('as')}` : ''}`);
    if (params.has('auth_error')) notify(`Couldn't connect: ${params.get('auth_error')}`, 7000);
    if (params.has('connected') || params.has('auth_error')) history.replaceState(null, '', '/');
  }, [notify]);

  /* watched playlists: re-checked on a schedule, new songs queued automatically (watcher.py) */
  const loadWatches = useCallback(async () => {
    try { setWatchState(await request('/api/watches')); } catch { /* backend may be restarting */ }
  }, []);
  useEffect(() => {
    void loadWatches();
    const timer = setInterval(() => { void loadWatches(); }, 5000);
    return () => clearInterval(timer);
  }, [loadWatches]);
  const watchPost = async (path, body) => {
    try {
      setWatchState(await request(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }));
      return true;
    } catch (error) { notify(error.message, 5000); return false; }
  };
  const refreshSoon = () => setTimeout(() => { void loadWatches(); void refresh().catch(() => {}); }, 1500);
  const watchFor = (service, entry) => watchState.watches.find((watch) => watch.service === service && watch.input === entry.input);
  const toggleWatch = async (entry) => {
    const existing = watchFor(libraryService, entry);
    if (existing) {
      if (!window.confirm(`Stop watching "${entry.name}"? Songs already downloaded stay where they are.`)) return;
      if (await watchPost('/api/watches/remove', { id: existing.id })) notify(`Stopped watching ${entry.name}`);
      return;
    }
    const ok = await watchPost('/api/watches', { service: libraryService, kind: entry.kind, listId: entry.id || '', input: entry.input,
      name: entry.name, format, output: outDir || snapshot.defaultOutput, split });
    if (ok) { notify(`Watching ${entry.name}: songs you don't have yet will download now, then new ones every ${watchState.intervalHours} h`, 5000); refreshSoon(); }
  };

  const setOutput = (value) => {
    setOutDir(value);
    try { localStorage.setItem('out', value); } catch { /* storage may be disabled */ }
  };

  const add = async (items, titles = {}, folder = '', top = false) => {
    if (!items.length) { notify('No Spotify or SoundCloud links found'); return; }
    try {
      const data = await request('/api/jobs', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ items, titles, folder, format, output: outDir || snapshot.defaultOutput, split, top }) });
      notify(data.added.length ? `Added ${data.added.length} to the ${top ? 'top of the ' : ''}queue` : 'Already in the queue');
      await refresh();
    } catch (error) { notify(error.message); }
  };

  const post = async (path, body = {}) => {
    try {
      const data = await request(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      if (data.accounts) setAccounts(data.accounts);
      await refresh();
      return data;
    } catch (error) { notify(error.message); return null; }
  };

  // Cancel removes the item from the queue: hide it straight away, then let the backend confirm.
  const cancelJob = async (id) => {
    setSnapshot((current) => ({ ...current, jobs: (current.jobs || []).filter((job) => job.id !== id) }));
    await post('/api/cancel', { id });
  };

  // Put the queued downloads in a new order (ids front to back): show it straight away, then save it.
  const reorderQueue = async (ids) => {
    const rank = new Map(ids.map((id, index) => [id, index]));
    const slots = (snapshot.jobs || []).filter((job) => rank.has(job.id)).map((job) => job.position).sort((a, b) => a - b);
    setSnapshot((current) => ({ ...current, jobs: (current.jobs || []).map((job) => rank.has(job.id) ? { ...job, position: slots[rank.get(job.id)] } : job) }));
    await post('/api/reorder', { ids });
  };
  const moveJob = (ids, id, index) => {
    const order = ids.filter((item) => item !== id);
    order.splice(Math.max(0, Math.min(index, order.length)), 0, id);
    if (order.some((item, i) => item !== ids[i])) void reorderQueue(order);
  };

  const handleDrop = async (event) => {
    event.preventDefault(); dragDepth.current = 0; setDragging(false);
    if (modal || event.dataTransfer.types.includes(JOB_DRAG_TYPE)) return;
    let contents = '';
    for (const file of event.dataTransfer.files || []) {
      if (/\.(txt|csv|m3u8?)$/i.test(file.name) || file.type.startsWith('text')) contents += `\n${await file.text()}`;
    }
    contents += `\n${event.dataTransfer.getData('text/uri-list')}\n${event.dataTransfer.getData('text/plain')}\n${event.dataTransfer.getData('text/html')}`;
    await add(extract(contents));
  };

  useEffect(() => {
    const enter = (event) => { event.preventDefault(); if (event.dataTransfer?.types.includes(JOB_DRAG_TYPE)) return; dragDepth.current += 1; setDragging(true); };
    const leave = (event) => { event.preventDefault(); dragDepth.current = Math.max(0, dragDepth.current - 1); if (!dragDepth.current) setDragging(false); };
    const over = (event) => event.preventDefault();
    const drop = (event) => { void handleDrop(event); };
    const paste = (event) => {
      const target = event.target;
      if (target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement || modal) return;
      const items = extract(event.clipboardData.getData('text'));
      if (items.length) { event.preventDefault(); void add(items); }
    };
    document.addEventListener('dragenter', enter); document.addEventListener('dragleave', leave);
    document.addEventListener('dragover', over); document.addEventListener('drop', drop); document.addEventListener('paste', paste);
    return () => {
      document.removeEventListener('dragenter', enter); document.removeEventListener('dragleave', leave);
      document.removeEventListener('dragover', over); document.removeEventListener('drop', drop); document.removeEventListener('paste', paste);
    };
  }, [modal, outDir, format, split, snapshot.defaultOutput]);

  const browseTo = async (path = '') => {
    setFolderError('');
    try {
      const data = await request(`/api/browse${path ? `?path=${encodeURIComponent(path)}` : ''}`);
      setFolderPath(data.path); setFolderInfo(data);
      if (data.error) setFolderError(`Can't open this folder: ${data.error}`);
    } catch (error) { setFolderError(error.message); }
  };

  const showFolderPicker = () => { setModal('folder'); void browseTo(outDir || snapshot.defaultOutput); };
  const joinPath = (base, child) => `${base.replace(/[\\/]+$/, '')}${base.includes('\\') ? '\\' : '/'}${child}`;
  const makeFolder = async () => {
    if (!folderName.trim()) return;
    try {
      const data = await request('/api/mkdir', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: folderPath, name: folderName.trim() }) });
      setFolderName(''); await browseTo(data.path); notify(`Created ${data.path.split(/[\\/]/).pop()}`);
    } catch (error) { setFolderError(error.message); }
  };

  const openSetup = (service) => { setSetupService(service); setClientId(''); setClientSecret(''); setSetupError(''); setModal('setup'); };
  const saveSetup = async () => {
    if (!clientId.trim()) return;
    setBusy(true);
    try {
      const data = await request('/api/accounts/setup', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ service: setupService, clientId: clientId.trim(), clientSecret: clientSecret.trim() }) });
      setAccounts(data.accounts); location.href = `/auth/${setupService}/login`;
    } catch (error) { setSetupError(error.message); } finally { setBusy(false); }
  };

  const saveToken = async () => {
    if (!token.trim()) return;
    setBusy(true); setTokenError('');
    try {
      const data = await request('/api/accounts/token', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ service: 'soundcloud', token: token.trim() }) });
      setAccounts(data.accounts); setModal(''); setToken(''); notify(`Connected SoundCloud as ${data.displayName}`);
    } catch (error) { setTokenError(error.message); } finally { setBusy(false); }
  };

  const startBrowserLogin = async () => {
    setModal('browser'); setBrowserStatus({ state: 'running', message: 'Opening a login window...', available: true });
    try { const data = await request('/api/accounts/browser-login', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' }); pollBrowser(data); }
    catch (error) { setBrowserStatus({ state: 'error', message: error.message, available: true }); }
  };
  const pollBrowser = (status) => {
    clearTimeout(browserTimer.current); setBrowserStatus(status);
    if (status.state === 'done') {
      setModal(''); void loadAccounts(); notify(`Connected SoundCloud${status.displayName ? ` as ${status.displayName}` : ''}`); return;
    }
    if (status.state !== 'running') return;
    browserTimer.current = setTimeout(async () => {
      try { pollBrowser(await request('/api/accounts/browser-login')); }
      catch { pollBrowser(status); }
    }, 1000);
  };
  const cancelBrowserLogin = async () => {
    clearTimeout(browserTimer.current); setModal('');
    await request('/api/accounts/browser-login', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ cancel: true }) }).catch(() => {});
  };

  const openLibrary = async (service) => {
    trackRequestId.current += 1;
    setLibraryService(service); setLibraryItems([]); setLibraryEntry(null); setTracks([]);
    setLibraryFilter(''); setLibraryError(''); setLibraryLoading(true); setModal('library');
    try { const data = await request(`/api/library?service=${service}`); setLibraryItems(data.items || []); }
    catch (error) { setLibraryError(error.message); }
    finally { setLibraryLoading(false); }
  };
  const openTracks = async (entry) => {
    const requestId = ++trackRequestId.current;
    setLibraryEntry(entry); setTracks([]); setPicked(new Set()); setLastClick(-1); setLibraryFilter('');
    setLibraryError(''); setLibraryLoading(true);
    const kind = entry.kind === 'uploads' ? 'uploads' : entry.kind === 'liked' ? 'liked' : 'playlist';
    try {
      const query = new URLSearchParams({ service: libraryService, kind, id: entry.id || '' });
      const data = await request(`/api/library/tracks?${query}`);
      if (requestId === trackRequestId.current) setTracks(data.tracks || []);
    } catch (error) { if (requestId === trackRequestId.current) setLibraryError(error.message); }
    finally { if (requestId === trackRequestId.current) setLibraryLoading(false); }
  };

  const filteredItems = useMemo(() => {
    const query = libraryFilter.trim().toLowerCase();
    return libraryItems.map((item, index) => ({ item, index })).filter(({ item }) =>
      !query || item.name.toLowerCase().includes(query) || (item.owner || '').toLowerCase().includes(query));
  }, [libraryItems, libraryFilter]);
  const filteredTracks = useMemo(() => {
    const query = libraryFilter.trim().toLowerCase();
    return tracks.map((track, index) => ({ track, index })).filter(({ track }) =>
      !query || track.name.toLowerCase().includes(query) || (track.artist || '').toLowerCase().includes(query));
  }, [tracks, libraryFilter]);
  const toggleTrack = (index, shiftKey) => {
    const next = new Set(picked); const turnOn = !next.has(index);
    if (shiftKey && lastClick >= 0) {
      const visible = filteredTracks.map(({ index: visibleIndex }) => visibleIndex);
      const from = visible.indexOf(lastClick); const to = visible.indexOf(index);
      if (from >= 0 && to >= 0) visible.slice(Math.min(from, to), Math.max(from, to) + 1).forEach((i) => turnOn ? next.add(i) : next.delete(i));
    } else if (turnOn) next.add(index); else next.delete(index);
    setPicked(next); setLastClick(index);
  };
  const selectVisible = (checked) => {
    const next = new Set(picked);
    filteredTracks.forEach(({ index }) => checked ? next.add(index) : next.delete(index));
    setPicked(next);
  };
  const chooseSelected = async () => {
    const chosen = [...picked].sort((a, b) => a - b).map((index) => tracks[index]);
    const titles = Object.fromEntries(chosen.map((track) => [track.input, track.artist ? `${track.artist} - ${track.name}` : track.name]));
    await add(chosen.map((track) => track.input), titles, libraryEntry.name);
    setPicked(new Set());
  };

  const jobs = snapshot.jobs || [];
  const counts = Object.fromEntries(['running', 'queued', 'done', 'failed'].map((status) => [status, jobs.filter((job) => job.status === status).length]));
  const downloadingJobs = jobs.filter((job) => job.status === 'running');
  const queuedJobs = jobs.filter((job) => job.status === 'queued').sort((a, b) => (a.position ?? a.id) - (b.position ?? b.id) || a.id - b.id);
  const queuedIds = queuedJobs.map((job) => job.id);
  const finishedJobs = jobs.filter((job) => job.status === 'done' || job.status === 'failed' || job.status === 'cancelled');
  const visibleQueuedJobs = showAllQueued ? queuedJobs : queuedJobs.slice(0, QUEUE_PREVIEW_LIMIT);
  const connectedAccount = (service) => accounts.find((account) => account.service === service);
  const closeModal = () => setModal('');

  return <main className={`app ${dragging ? 'is-dragging' : ''}`}>
    <div className="shell">
      {DEMO && <div className="demo-banner"><span><strong>Live demo.</strong> Try anything: drop links, reorder the queue, browse the sample library. Nothing is really downloaded.</span>
        <a className="button small" href={DOWNLOAD_URL}>Get the app ↓</a></div>}
      <header className="hero">
        <div><div className="eyebrow"><span className="pulse" /> LOCAL MUSIC TOOL</div><h1>Drop<span>&amp;</span>Download</h1>
          <p>Spotify · SoundCloud · songs or playlists</p></div>
        <div className="hero-mark" aria-hidden="true">♫</div>
      </header>

      <section className="account-grid" aria-label="Connected accounts">
        {accounts.map((account) => <article className="account-card" key={account.service}>
          <div className="account-top"><span className={`service-tag ${account.service}`}>{account.name}</span>
            {account.connected ? <span className={`connection ${account.needsReconnect ? 'warn' : ''}`}><i />{account.needsReconnect ? 'Login needs renewing' : `Connected${account.method === 'token' ? ' with token' : ''}`}</span> : <span className="connection"><i />Public links work</span>}</div>
          <div className="account-identity">
            {account.avatarUrl ? <img className="avatar" src={account.avatarUrl} alt="" /> : <span className="avatar fallback">{(account.displayName || account.name || '?').trim()[0].toUpperCase()}</span>}
            <div className="identity-copy"><strong>{account.connected ? account.displayName : 'Not connected'}</strong><small>{account.connected ? 'Private playlists and likes available' : 'Connect to browse your library'}</small></div>
          </div>
          <div className="account-actions">
            {account.connected && !account.needsReconnect && <button className="button small" onClick={() => openLibrary(account.service)}>Your library</button>}
            {account.connected && account.needsReconnect && (account.browserLogin ? <button className="button small" onClick={startBrowserLogin}>Log in again</button> : account.method === 'token' ? <button className="button small" onClick={() => { setToken(''); setTokenError(''); setModal('token'); }}>Paste new token</button> : account.loginConfigured ? <a className="button small" href={`/auth/${account.service}/login`}>Reconnect</a> : <button className="button small" onClick={() => openSetup(account.service)}>Reconnect</button>)}
            {!account.connected && (account.browserLogin ? <button className="button small" onClick={startBrowserLogin}>Log in with {account.name}</button> : account.loginConfigured ? <a className="button small" href={`/auth/${account.service}/login`}>Log in with {account.name}</a> : <button className="button small" onClick={() => openSetup(account.service)}>Log in with {account.name}</button>)}
            {!account.connected && account.tokenPaste && <button className="button secondary small" onClick={() => { setToken(''); setTokenError(''); setModal('token'); }}>Other ways</button>}
            {account.loginConfigured && !account.browserLogin && <button className="button secondary small" onClick={() => openSetup(account.service)}>Setup</button>}
            {account.connected && <button className="button secondary small" onClick={async () => {
              if (!window.confirm(`Disconnect ${account.name}? The saved login is deleted from this computer.`)) return;
              await post('/api/accounts/disconnect', { service: account.service }); notify(`${account.name} disconnected`);
            }}>Disconnect</button>}
          </div>
        </article>)}
        {!accounts.length && <div className="account-card muted-card">Loading your accounts…</div>}
      </section>

      {!snapshot.ffmpeg && <div className="warning"><strong>FFmpeg wasn't found.</strong> Downloads need it. Run <code>spotdl --download-ffmpeg</code>, then refresh.</div>}

      <section className="dropzone" onClick={() => document.getElementById('entry').focus()}>
        <div className="vinyl"><span /></div><h2>Drop songs or playlists here</h2>
        <p>Drag links from Spotify or SoundCloud, drop a text file, or paste a link below.</p>
        {dragging && <div className="drop-hint">Release to add to your queue</div>}
      </section>
      <form className="add-form" onSubmit={(event) => { event.preventDefault(); if (text.trim()) { void add(extract(text, true), {}, '', event.nativeEvent.submitter?.name === 'top'); setText(''); } }}>
        <input id="entry" value={text} onChange={(event) => setText(event.target.value)} placeholder="Paste links, or type Artist - Title" autoComplete="off" />
        <select aria-label="Audio format" value={format} onChange={(event) => { setFormat(event.target.value); try { localStorage.setItem('fmt', event.target.value); } catch { /* ignore */ } }}>
          {FORMATS.map((item) => <option key={item} value={item}>{item.toUpperCase()}</option>)}
        </select>
        <button className="button secondary add-top-button" type="submit" name="top" title="Download these before everything already waiting">Add to top</button>
        <button className="button add-button" type="submit">Add to queue <span>↗</span></button>
      </form>

      <section className="destination">
        <div className="folder-icon">▰</div><div className="destination-copy"><small>DOWNLOADING TO</small><strong title={outDir || snapshot.defaultOutput}>{outDir || snapshot.defaultOutput || 'Loading…'}</strong></div>
        <div className="destination-actions"><button className="button secondary small" onClick={showFolderPicker}>Change folder</button><button className="button secondary small" onClick={() => void post('/api/open', { output: outDir })}>Open</button></div>
      </section>
      <label className="check-row"><input type="checkbox" checked={split} onChange={(event) => { setSplit(event.target.checked); try { localStorage.setItem('split', event.target.checked ? '1' : '0'); } catch { /* ignore */ } }} /> Sort into Spotify / SoundCloud subfolders</label>

      {watchState.watches.length > 0 && <section className="watch-section">
        <div className="section-heading"><div><div className="eyebrow">AUTOMATIC DOWNLOADS</div><h2>Watching <span className="queue-total">{watchState.watches.length}</span></h2></div>
          <label className="queue-stats">Check for new songs every{' '}
            <select className="interval-select" value={String(watchState.intervalHours)} onChange={async (event) => { if (await watchPost('/api/watches/interval', { hours: Number(event.target.value) })) notify('Saved'); }}>
              {(watchState.choices || []).map((hours) => <option key={hours} value={String(hours)}>{intervalLabel(hours)}</option>)}
            </select></label>
        </div>
        <div className="job-list">
          {watchState.watches.map((watch) => {
            const due = (watch.next_check || 0) * 1000 <= Date.now();
            const facts = [`${plural(watch.songs, 'song')} seen`, watch.downloaded ? `${watch.downloaded} downloaded` : '', watch.pending ? `${watch.pending} waiting` : '',
              watch.failed.length ? `${watch.failed.length} failed` : '', watch.checking ? 'checking now…' : watch.last_checked ? `checked ${ago(watch.last_checked)}` : '',
              watch.checking ? '' : due ? 'checking soon' : `next ${ago(watch.next_check)}`, watch.last_new ? `last check found ${watch.last_new} new` : ''].filter(Boolean).join(' · ');
            const failuresOpen = openFailures.has(watch.id);
            return <article className="job-card watch-card" key={watch.id}>
              <div className="job-main"><span className={`service-tag ${watch.service}`}>{watch.service}</span>
                <div className="job-title"><strong title={`Saving to ${watch.output}`}>{watch.name}</strong><small>{facts}</small></div>
                <button className="button secondary tiny" disabled={watch.checking} onClick={async () => { if (await watchPost('/api/watches/check', { id: watch.id })) { notify('Checking for new songs…'); refreshSoon(); } }}>Check now</button>
                {watch.failed.length > 0 && <button className="button secondary tiny" onClick={async () => { if (await watchPost('/api/watches/retry', { id: watch.id })) { notify('Trying the failed songs again'); refreshSoon(); } }}>Retry failed ({watch.failed.length})</button>}
                <button className="button secondary tiny" onClick={() => { if (window.confirm(`Stop watching "${watch.name}"? Songs already downloaded stay where they are.`)) void watchPost('/api/watches/remove', { id: watch.id }); }}>Stop</button>
              </div>
              {watch.last_error && <p className="watch-error">Last check failed: {watch.last_error}. Trying again {ago(watch.next_check)}.</p>}
              {watch.failed.length > 0 && <div className="job-meta"><button className="log-toggle" onClick={() => setOpenFailures((old) => { const next = new Set(old); next.has(watch.id) ? next.delete(watch.id) : next.add(watch.id); return next; })}>
                {failuresOpen ? 'Hide failed songs −' : `${plural(watch.failed.length, 'song')} didn't download. Not retried automatically +`}</button></div>}
              {failuresOpen && <ul className="watch-failures">{watch.failed.map((song) => <li key={song.song}>{song.title || song.song}{song.status === 'cancelled' ? ' (cancelled)' : ''}</li>)}</ul>}
            </article>;
          })}
        </div>
        <label className="check-row"><input type="checkbox" checked={!!watchState.autostart?.enabled} onChange={(event) => void watchPost('/api/autostart', { enabled: event.target.checked })} />
          Start this app in the background when I log in{watchState.autostart?.system === 'Windows' ? ' to Windows' : ''}, so new songs download even when this page is closed</label>
      </section>}

      <section className="queue-section">
        <div className="section-heading"><div><div className="eyebrow">DOWNLOAD MANAGER</div><h2>Your queue <span className="queue-total">{jobs.length}</span></h2></div>
          <div className="queue-tools"><span className="queue-stats">{jobs.length ? `${counts.running} running · ${counts.queued} queued · ${counts.done} done${counts.failed ? ` · ${counts.failed} failed` : ''}` : 'Ready when you are'}</span>
            <button className="button secondary small" onClick={() => void post('/api/clear')}>Clear finished</button></div>
        </div>
        {!jobs.length ? <div className="empty-state"><span>◌</span><strong>Your queue is clear</strong><p>Drop a playlist or add a search to get started.</p></div> : <div className="queue-grid">
          <div className="queue-column">
            <div className="queue-column-heading"><div className="eyebrow">CURRENTLY DOWNLOADING</div><span className="queue-total">{downloadingJobs.length}</span></div>
            {downloadingJobs.length ? <div className="job-list">
              {downloadingJobs.map((job) => {
                const percent = job.total ? Math.min(100, Math.round(job.done / job.total * 100)) : 0;
                const isOpen = openLogs.has(job.id);
                const label = jobLabel(job);
                return <article className="job-card" key={job.id}>
                  <div className="job-main"><span className={`service-tag ${job.source}`}>{job.source}</span><div className="job-title"><strong title={job.input}>{label}</strong><small>{job.kind === 'collection' ? 'Playlist' : 'Song'} · {job.format.toUpperCase()}</small></div><span className="status running">running</span></div>
                  <div className={`progress ${!job.total ? 'indeterminate' : ''}`}><i style={{ width: `${percent}%` }} /></div>
                  <div className="job-meta"><span>{job.total ? `${job.done} / ${job.total} tracks · ` : job.done ? `${job.done} tracks · ` : ''}{job.output.split(/[\\/]/).filter(Boolean).pop() || job.output}</span>
                    {job.log.length > 0 && <button className="log-toggle" onClick={() => setOpenLogs((old) => { const next = new Set(old); next.has(job.id) ? next.delete(job.id) : next.add(job.id); return next; })}>{isOpen ? 'Hide log −' : `View log +${job.log.length}`}</button>}</div>
                  {isOpen && <pre className="job-log">{job.log.join('\n')}</pre>}
                </article>;
              })}
            </div> : <div className="queue-empty">Nothing downloading right now</div>}
          </div>
          <div className="queue-column">
            <div className="queue-column-heading"><div className="eyebrow">QUEUED NEXT</div><span className="queue-total">{queuedJobs.length}</span></div>
            {queuedJobs.length ? <div className="job-list">
              {visibleQueuedJobs.map((job, index) => {
                const isOpen = openLogs.has(job.id);
                const label = jobLabel(job);
                const dragClass = draggedJob === job.id ? ' dragging-job' : dropTarget === job.id && draggedJob !== null ? ' drop-target' : '';
                return <article className={`job-card queued-card${dragClass}`} key={job.id} draggable
                  onDragStart={(event) => { event.dataTransfer.setData(JOB_DRAG_TYPE, String(job.id)); event.dataTransfer.effectAllowed = 'move'; setDraggedJob(job.id); }}
                  onDragEnd={() => { setDraggedJob(null); setDropTarget(null); }}
                  onDragOver={(event) => { if (draggedJob === null) return; event.preventDefault(); event.dataTransfer.dropEffect = 'move'; setDropTarget(job.id); }}
                  onDrop={(event) => { if (draggedJob === null) return; event.preventDefault(); event.stopPropagation(); moveJob(queuedIds, draggedJob, queuedIds.indexOf(job.id)); setDraggedJob(null); setDropTarget(null); }}>
                  <div className="job-main"><span className="drag-handle" title="Drag to reorder" aria-hidden="true">⠿</span><span className="queue-position">{index + 1}</span><span className={`service-tag ${job.source}`}>{job.source}</span><div className="job-title"><strong title={job.input}>{label}</strong><small>{job.kind === 'collection' ? 'Playlist' : 'Song'} · {job.format.toUpperCase()}</small></div>
                    <div className="reorder-buttons">
                      <button className="button secondary tiny" disabled={index === 0} title="Download this next" onClick={() => moveJob(queuedIds, job.id, 0)}>Top</button>
                      <button className="button secondary tiny" disabled={index === 0} aria-label="Move up" title="Move up" onClick={() => moveJob(queuedIds, job.id, index - 1)}>↑</button>
                      <button className="button secondary tiny" disabled={index === queuedIds.length - 1} aria-label="Move down" title="Move down" onClick={() => moveJob(queuedIds, job.id, index + 1)}>↓</button>
                    </div>
                    <button className="button secondary tiny" onClick={() => void cancelJob(job.id)}>Cancel</button></div>
                  <div className="job-meta"><span>{job.output.split(/[\\/]/).filter(Boolean).pop() || job.output}</span>
                    {job.log.length > 0 && <button className="log-toggle" onClick={() => setOpenLogs((old) => { const next = new Set(old); next.has(job.id) ? next.delete(job.id) : next.add(job.id); return next; })}>{isOpen ? 'Hide log −' : `View log +${job.log.length}`}</button>}</div>
                  {isOpen && <pre className="job-log">{job.log.join('\n')}</pre>}
                </article>;
              })}
              {queuedJobs.length > QUEUE_PREVIEW_LIMIT && <button className="button secondary small queue-expand" onClick={() => setShowAllQueued((shown) => !shown)}>{showAllQueued ? 'Show less' : `Show ${queuedJobs.length - QUEUE_PREVIEW_LIMIT} more`}</button>}
            </div> : <div className="queue-empty">No songs waiting in the queue</div>}
            {finishedJobs.length > 0 && <div className="finished-list">
              <div className="queue-column-heading finished-heading"><div className="eyebrow">RECENT RESULTS</div><span className="queue-total">{finishedJobs.length}</span></div>
              {finishedJobs.map((job) => {
                const isOpen = openLogs.has(job.id);
                const label = jobLabel(job);
                return <article className="job-card" key={job.id}>
                  <div className="job-main"><span className={`service-tag ${job.source}`}>{job.source}</span><div className="job-title"><strong title={job.input}>{label}</strong><small>{job.kind === 'collection' ? 'Playlist' : 'Song'} · {job.format.toUpperCase()}</small></div>
                    <span className={`status ${job.status}`}>{job.status}</span>
                    {(job.status === 'failed' || job.status === 'cancelled') && <button className="button secondary tiny" onClick={() => void post('/api/retry', { id: job.id })}>Retry</button>}
                  </div>
                  {job.status === 'done' && <div className="progress"><i style={{ width: '100%' }} /></div>}
                  <div className="job-meta"><span>{job.total ? `${job.done} / ${job.total} tracks · ` : job.done ? `${job.done} tracks · ` : ''}{job.output.split(/[\\/]/).filter(Boolean).pop() || job.output}</span>
                    {job.log.length > 0 && <button className="log-toggle" onClick={() => setOpenLogs((old) => { const next = new Set(old); next.has(job.id) ? next.delete(job.id) : next.add(job.id); return next; })}>{isOpen ? 'Hide log −' : `View log +${job.log.length}`}</button>}</div>
                  {isOpen && <pre className="job-log">{job.log.join('\n')}</pre>}
                </article>;
              })}
            </div>}
          </div>
        </div>}
      </section>
      <footer>Downloads run on this computer. Respect artists’ rights and the services’ terms.</footer>
    </div>
    {toast && <div className="toast" role="status">{toast}</div>}

    {modal === 'folder' && <Modal title="Choose download folder" onClose={closeModal}>
      <div className="dialog-head"><div className="eyebrow">DESTINATION</div><h2>Choose where to save</h2><p className="path-line">{folderPath}</p>
        <div className="quick-links">{folderInfo && [['Home', folderInfo.home], ['Music', folderInfo.music], ...(folderInfo.roots || []).map((root) => [root, root])].map(([label, path]) => <button key={label} className="button secondary tiny" onClick={() => void browseTo(path)}>{label}</button>)}</div>
      </div>
      <div className="directory-list">
        {folderInfo?.parent && <button className="directory" onClick={() => void browseTo(folderInfo.parent)}><span>↰</span> Up one level</button>}
        {folderInfo?.dirs?.map((name) => <button className="directory" key={name} onClick={() => void browseTo(joinPath(folderPath, name))}><span>▰</span>{name}<span className="directory-arrow">›</span></button>)}
        {!folderInfo?.dirs?.length && <div className="list-empty">No folders here. You can use this folder or create one below.</div>}
      </div>
      {folderError && <p className="inline-error">{folderError}</p>}
      <div className="new-folder"><input value={folderName} onChange={(event) => setFolderName(event.target.value)} onKeyDown={(event) => event.key === 'Enter' && void makeFolder()} placeholder="New folder name" /><button className="button secondary" onClick={() => void makeFolder()}>Create folder</button></div>
      <div className="dialog-actions"><button className="button secondary" onClick={closeModal}>Cancel</button><button className="button" onClick={() => { setOutput(folderPath); closeModal(); notify(`Saving to ${folderPath}`); }}>Use this folder</button></div>
    </Modal>}

    {modal === 'setup' && (() => {
      const account = connectedAccount(setupService); if (!account) return null;
      const spotify = setupService === 'spotify';
      return <Modal title={`Set up ${account.name} login`} onClose={closeModal}>
        <div className="dialog-head"><div className="eyebrow">ONE-TIME SETUP</div><h2>Connect {account.name}</h2><p>The service needs to know about this app before you can log in.</p></div>
        <div className="setup-instructions"><ol>{spotify ? <><li>Create an app in the <a href="https://developer.spotify.com/dashboard" target="_blank" rel="noreferrer">Spotify developer dashboard</a>.</li><li>Add this exact Redirect URI and enable Web API:<div className="copy-uri"><code>{account.redirectUri}</code><button className="button secondary tiny" onClick={() => navigator.clipboard.writeText(account.redirectUri).then(() => notify('Copied redirect URI')).catch(() => notify('Could not copy automatically'))}>Copy</button></div></li><li>Paste the app’s Client ID below.</li></> : <><li>Register an app at <a href="https://soundcloud.com/you/apps" target="_blank" rel="noreferrer">SoundCloud apps</a>.</li><li>Set its Redirect URI to:<div className="copy-uri"><code>{account.redirectUri}</code><button className="button secondary tiny" onClick={() => navigator.clipboard.writeText(account.redirectUri).then(() => notify('Copied redirect URI')).catch(() => notify('Could not copy automatically'))}>Copy</button></div></li><li>Paste the app’s Client ID and Client Secret below.</li></>}</ol></div>
        <div className="form-stack"><input value={clientId} onChange={(event) => setClientId(event.target.value)} placeholder="Client ID" autoComplete="off" />{account.needsSecret && <input value={clientSecret} onChange={(event) => setClientSecret(event.target.value)} placeholder="Client Secret" type="password" autoComplete="off" />}</div>
        {setupError && <p className="inline-error">{setupError}</p>}
        <div className="dialog-actions">{account.tokenPaste && <button className="button secondary" onClick={() => { setToken(''); setTokenError(''); setModal('token'); }}>Use a token instead</button>}<span className="spacer" /><button className="button secondary" onClick={closeModal}>Cancel</button><button className="button" disabled={busy} onClick={() => void saveSetup()}>{busy ? 'Saving…' : 'Save and log in'}</button></div>
      </Modal>;
    })()}

    {modal === 'token' && <Modal title="Connect SoundCloud with a token" onClose={closeModal}>
      <div className="dialog-head"><div className="eyebrow">SOUNDCLOUD</div><h2>Connect with a token</h2><p>In your browser, open SoundCloud cookies in Developer Tools and copy the <strong>oauth_token</strong> value. It stays on this computer.</p></div>
      <div className="form-stack"><input value={token} onChange={(event) => setToken(event.target.value)} placeholder="oauth_token" autoComplete="off" /></div>{tokenError && <p className="inline-error">{tokenError}</p>}
      <div className="dialog-actions"><button className="button secondary" onClick={() => { setModal('setup'); setSetupService('soundcloud'); setSetupError(''); }}>Use an API app</button><span className="spacer" /><button className="button secondary" onClick={closeModal}>Cancel</button><button className="button" disabled={busy} onClick={() => void saveToken()}>{busy ? 'Checking…' : 'Connect'}</button></div>
    </Modal>}

    {modal === 'browser' && <Modal title="Log in with SoundCloud" onClose={closeModal}>
      <div className="dialog-head"><div className="eyebrow">SECURE SIGN-IN</div><h2>Log in with SoundCloud</h2><p>A separate browser window opens on soundcloud.com. Sign in there; your normal browser profile is not used.</p></div>
      <div className="browser-message"><div className={`vinyl mini ${browserStatus.state === 'running' ? 'spinning' : ''}`}><span /></div><div>{browserStatus.message || (browserStatus.state === 'error' ? 'Could not open the login window.' : 'Waiting for sign-in…')}</div></div>
      {browserStatus.state === 'error' && <p className="inline-error">{browserStatus.message}</p>}
      <div className="dialog-actions"><button className="button secondary" onClick={async () => { await cancelBrowserLogin(); setToken(''); setModal('token'); }}>Other ways</button><span className="spacer" />{browserStatus.state === 'running' ? <button className="button secondary" onClick={() => void cancelBrowserLogin()}>Cancel</button> : <button className="button secondary" onClick={closeModal}>Close</button>}{browserStatus.state !== 'running' && browserStatus.available && <button className="button" onClick={() => void startBrowserLogin()}>Try again</button>}</div>
    </Modal>}

    {modal === 'library' && <Modal title="Your library" onClose={closeModal} className="library-dialog">
      <div className="dialog-head library-head"><div className="library-title-row">{libraryEntry && <button className="button secondary tiny" onClick={() => { setLibraryEntry(null); setLibraryFilter(''); setLibraryError(''); }}>← Back</button>}<div className="eyebrow">YOUR LIBRARY</div></div>
        <h2>{libraryEntry?.name || `Your ${connectedAccount(libraryService)?.name || ''} library`}</h2><p>{libraryEntry ? `${tracks.length} songs · click to select, shift-click for a range` : connectedAccount(libraryService)?.displayName}</p>
        <input className="library-search" value={libraryFilter} onChange={(event) => setLibraryFilter(event.target.value)} placeholder={libraryEntry ? 'Filter songs' : 'Filter playlists'} />
      </div>
      <div className="library-list">
        {libraryLoading && <div className="list-empty">Loading…</div>}
        {!libraryLoading && libraryError && <div className="inline-error">{libraryError}</div>}
        {!libraryLoading && !libraryError && !libraryEntry && (filteredItems.length ? filteredItems.map(({ item, index }) => <div className="library-item" key={`${item.input}-${index}`}>
          {item.image ? <img className="cover" src={item.image} alt="" loading="lazy" /> : <span className={`cover ${item.kind === 'liked' ? 'liked-cover' : ''}`}>♫</span>}
          <div className="library-item-copy"><strong>{item.name}</strong><small>{item.count != null ? `${item.count} tracks` : ''}{item.owner ? ` · by ${item.owner}` : ''}</small></div>
          <button className="button secondary tiny" onClick={() => void openTracks(item)}>Choose songs</button>
          <button className={`button tiny ${watchFor(libraryService, item) ? 'watching' : 'secondary'}`} title={`Check this playlist every ${intervalLabel(watchState.intervalHours)} and download new songs automatically`} onClick={() => void toggleWatch(item)}>{watchFor(libraryService, item) ? '● Watching' : 'Watch'}</button>
          <button className="button tiny" onClick={() => { void add([item.input], { [item.input]: item.name }); }}>Download all</button>
        </div>) : <div className="list-empty">{libraryItems.length ? 'No matches.' : 'Nothing here yet.'}</div>)}
        {!libraryLoading && !libraryError && libraryEntry && (filteredTracks.length ? filteredTracks.map(({ track, index }) => <button className={`track-item ${picked.has(index) ? 'selected' : ''}`} key={`${track.input}-${index}`} onClick={(event) => toggleTrack(index, event.shiftKey)}>
          <span className="track-check">{picked.has(index) ? '✓' : ''}</span><span className="track-number">{index + 1}</span>{track.image ? <img className="cover track-cover" src={track.image} alt="" loading="lazy" /> : <span className="cover track-cover">♫</span>}
          <span className="track-copy"><strong>{track.name}</strong><small>{track.artist}</small></span><span className="duration">{track.duration ? `${Math.floor(track.duration / 60)}:${String(track.duration % 60).padStart(2, '0')}` : ''}</span>
        </button>) : <div className="list-empty">{tracks.length ? 'No matches.' : 'No songs in here.'}</div>)}
      </div>
      {libraryEntry ? <div className="dialog-actions picks-actions"><label className="select-all"><input type="checkbox" checked={filteredTracks.length > 0 && filteredTracks.every(({ index }) => picked.has(index))} onChange={(event) => selectVisible(event.target.checked)} /> Select {libraryFilter ? 'shown' : 'all'}</label><span className="spacer" /><button className="button secondary" onClick={() => void add([libraryEntry.input], { [libraryEntry.input]: libraryEntry.name })}>Download all</button><button className="button" disabled={!picked.size} onClick={() => void chooseSelected()}>{picked.size ? `Download ${picked.size} selected` : 'Download selected'}</button></div> : <div className="dialog-actions"><span className="spacer" /><button className="button secondary" onClick={closeModal}>Close</button></div>}
    </Modal>}
  </main>;
}

export default App;
