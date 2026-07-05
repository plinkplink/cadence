'use strict';

// --- tiny helpers -----------------------------------------------------------

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

async function api(path, opts) {
  const res = await fetch(path, opts);
  if (!res.ok) {
    let detail = res.status;
    try { detail = (await res.json()).detail || detail; } catch (_) {}
    throw new Error(detail);
  }
  return res.status === 204 ? null : res.json();
}

// Our own confirm box (a styled modal) instead of window.confirm — the native dialog can be
// permanently silenced in Firefox ("don't show this again"), which would let a destructive action
// fire with no prompt. Returns a Promise<boolean>; resolves false on Cancel / Esc / backdrop click.
function confirmDialog({ title = 'Confirm', message = '', okLabel = 'OK', danger = false } = {}) {
  return new Promise((resolve) => {
    const modal = $('#confirm-modal');
    const ok = $('#confirm-ok');
    const cancel = $('#confirm-cancel');
    $('#confirm-title').textContent = title;
    $('#confirm-msg').textContent = message;
    ok.textContent = okLabel;
    ok.classList.toggle('danger', danger);
    modal.classList.remove('hidden');
    ok.focus();
    const cleanup = (result) => {
      modal.classList.add('hidden');
      ok.removeEventListener('click', onOk);
      cancel.removeEventListener('click', onCancel);
      modal.removeEventListener('click', onBackdrop);
      document.removeEventListener('keydown', onKey);
      resolve(result);
    };
    const onOk = () => cleanup(true);
    const onCancel = () => cleanup(false);
    const onBackdrop = (e) => { if (e.target === modal) cleanup(false); };
    const onKey = (e) => {
      if (e.key === 'Escape') cleanup(false);
      if (e.key === 'Enter') cleanup(true);
    };
    ok.addEventListener('click', onOk);
    cancel.addEventListener('click', onCancel);
    modal.addEventListener('click', onBackdrop);
    document.addEventListener('keydown', onKey);
  });
}

function toast(msg, isErr) {
  const t = $('#toast');
  t.textContent = msg;
  t.classList.toggle('err', !!isErr);
  t.classList.add('show');
  clearTimeout(toast._t);
  toast._t = setTimeout(() => t.classList.remove('show'), 2600);
}

function fmtDur(sec) {
  if (sec == null) return '–';
  const s = Math.round(sec);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}
const fmt1 = (v) => (v == null ? '–' : Number(v).toFixed(1));
const fmtMB = (b) => (b == null ? '–' : `${(b / 1e6).toFixed(1)} MB`);
const fmtGB = (b) => `${(b / 1e9).toFixed(2)} GB`;
const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (c) => (
  { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const artUrl = (id) => `/api/tracks/${id}/art`;

// Feedback ratings (the R1 recommendation signal) and the quick reason chips.
const FEEDBACK = [
  { v: -1, icon: '👎', title: 'downvote — drops from the player next sync' },
  { v: 1, icon: '👍', title: 'upvote' },
  { v: 2, icon: '🔥', title: 'banger' },
];
const REASON_TAGS = ['too_repetitive', 'great_highs', 'too_poppy', 'buildup_too_long', 'wrong_energy'];

function feedbackButtons(t) {
  return `<span class="fb" data-id="${t.id}">` + FEEDBACK.map((f) =>
    `<button data-fb="${f.v}" class="icon fb-btn${t.feedback === f.v ? ' on' : ''}" title="${esc(f.title)}">${f.icon}</button>`
  ).join('') + '</span>';
}

// --- tabs --------------------------------------------------------------------

$$('#tabs button').forEach((btn) => btn.addEventListener('click', () => {
  $$('#tabs button').forEach((b) => b.classList.toggle('active', b === btn));
  const tab = btn.dataset.tab;
  $$('.tab').forEach((s) => s.classList.toggle('active', s.id === `tab-${tab}`));
  if (tab === 'library') loadLibrary();
  if (tab === 'audition') loadAuditions();
  if (tab === 'playlist') { if (!bandPresets.length) loadPresets(); loadSaved(); }
  if (tab === 'settings') { loadPrompt(); loadTaste(); loadMetrics(); loadMonitor(); }
}));

// --- queue (compact header read-out, auto-refreshed) -------------------------

async function loadQueue() {
  try {
    const data = await api('/api/stats/queue-summary');
    // Only surface non-zero statuses to stay compact, with total always pinned at the end.
    const parts = Object.entries(data.counts)
      .filter(([, n]) => n > 0)
      .map(([k, n]) => `<span class="q-stat"><b>${n}</b> ${k}</span>`);
    parts.push(`<span class="q-stat total"><b>${data.total}</b> total</span>`);
    $('#queue-readout').innerHTML = parts.join('');
  } catch (e) { /* leave last good view */ }
}

// --- library -----------------------------------------------------------------

let libTracks = [];
let viewMode = 'grid';
let sortCol = null;       // null = server order (newest first)
let sortDir = 'asc';
const NUMERIC = new Set(['bpm', 'loudness_lufs', 'duration_sec', 'library_bytes']);

async function loadLibrary() {
  const params = new URLSearchParams();
  const q = $('#f-q').value.trim();
  const status = $('#f-status').value;
  const bmin = $('#f-bpm-min').value;
  const bmax = $('#f-bpm-max').value;
  const genre = $('#f-genre').value.trim();
  if (q) params.set('q', q);
  if (status) params.set('status', status);
  if (bmin) params.set('bpm_min', bmin);
  if (bmax) params.set('bpm_max', bmax);
  if (genre) params.set('genre', genre);
  // Auditions live in the Audition tab only — never mixed into the Library.
  params.set('exclude_auditions', '1');
  if ($('#f-hide-down').checked) params.set('hide_downvoted', '1');
  try {
    const data = await api(`/api/tracks?${params}`);
    libTracks = data.tracks;
    $('#lib-count').textContent = `${data.tracks.length} of ${data.total}`;
    renderLibrary();
    loadStorage();
  } catch (e) { toast(`library: ${e.message}`, true); }
}

function sortedTracks() {
  if (!sortCol) return libTracks;
  const dir = sortDir === 'asc' ? 1 : -1;
  const num = NUMERIC.has(sortCol);
  return [...libTracks].sort((a, b) => {
    const x = a[sortCol], y = b[sortCol];
    if (x == null && y == null) return 0;
    if (x == null) return 1;            // nulls always last
    if (y == null) return -1;
    if (num) return (x - y) * dir;
    return String(x).localeCompare(String(y), undefined, { sensitivity: 'base' }) * dir;
  });
}

function renderLibrary() {
  $('#lib-table').classList.toggle('hidden', viewMode !== 'list');
  $('#lib-grid').classList.toggle('hidden', viewMode !== 'grid');
  $$('#lib-table thead th[data-sort]').forEach((th) => {
    const active = th.dataset.sort === sortCol;
    th.dataset.dir = active ? sortDir : '';
  });
  viewMode === 'list' ? renderList() : renderGrid();
}

function renderList() {
  $('#lib-table tbody').innerHTML = sortedTracks().map((t) => `
    <tr data-id="${t.id}">
      <td>${esc(t.artist || t.channel || '')}</td>
      <td>${esc(t.title || t.raw_title || '')}</td>
      <td class="num">${fmt1(t.bpm)}</td>
      <td class="num">${fmt1(t.loudness_lufs)}</td>
      <td class="num">${fmtDur(t.duration_sec)}</td>
      <td class="num">${fmtMB(t.library_bytes)}</td>
      <td>${esc(t.audio_format || '')}</td>
      <td><span class="status ${esc(t.status)}">${esc(t.status)}</span></td>
      <td class="actions">
        ${feedbackButtons(t)}
        <button data-edit="${t.id}" class="icon" title="Edit">✎</button>
        <button data-del="${t.id}" class="icon" title="Delete">🗑</button>
      </td>
    </tr>`).join('');
  // List rows keep their explicit ✎/🗑 buttons; clicking the row body enlarges the cover.
  wireRows('#lib-table tbody tr', openLightbox);
}

function renderGrid() {
  $('#lib-grid').innerHTML = sortedTracks().map((t) => `
    <div class="track-card" data-id="${t.id}">
      <div class="cover" style="background-image:url('${artUrl(t.id)}')"></div>
      <div class="meta">
        <div class="t" title="${esc(t.title || '')}">${esc(t.title || t.raw_title || '')}</div>
        <div class="a muted" title="${esc(t.artist || '')}">${esc(t.artist || t.channel || '')}</div>
        <div class="facts muted">${fmt1(t.bpm)} bpm · ${fmtDur(t.duration_sec)} · ${fmtMB(t.library_bytes)}</div>
        <div class="card-fb">${feedbackButtons(t)}</div>
      </div>
    </div>`).join('');
  // Cards have no overlay buttons now — clicking the card opens the editor (delete lives there).
  wireRows('#lib-grid .track-card', openEdit);
}

function wireRows(sel, onRowClick) {
  $$(`${sel} [data-edit]`).forEach((b) => b.addEventListener('click', (e) => {
    e.stopPropagation(); openEdit(b.dataset.edit);
  }));
  $$(`${sel} [data-del]`).forEach((b) => b.addEventListener('click', (e) => {
    e.stopPropagation(); deleteTrack(b.dataset.del);
  }));
  $$(`${sel} [data-fb]`).forEach((b) => b.addEventListener('click', (e) => {
    e.stopPropagation(); setFeedback(b.closest('.fb').dataset.id, Number(b.dataset.fb));
  }));
  $$(sel).forEach((row) => row.addEventListener('click', () => onRowClick(row.dataset.id)));
}

async function setFeedback(id, value) {
  const t = libTracks.find((x) => String(x.id) === String(id));
  const next = (t && t.feedback === value) ? null : value;   // re-click the active rating to clear it
  try {
    await api(`/api/tracks/${id}/feedback`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      // preserve any reason chips / notes already on the row — this only changes the rating
      body: JSON.stringify({ feedback: next, reason_tags: (t && t.reason_tags) || [], notes: (t && t.notes) || null }),
    });
    if (t) t.feedback = next;
    toast(next === -1 ? 'downvoted — leaves the player next sync' : (next == null ? 'rating cleared' : 'saved'));
    // hide-downvoted is a server filter, so a fresh downvote must round-trip to drop the row
    if (next === -1 && $('#f-hide-down').checked) loadLibrary();
    else renderLibrary();
  } catch (e) { toast(`feedback: ${e.message}`, true); }
}

async function deleteTrack(id, fromModal) {
  // The track may live in either list (the shared editor opens over Library or Audition cards).
  const t = libTracks.find((x) => String(x.id) === String(id))
    || audTracks.find((x) => String(x.id) === String(id));
  const label = t ? `${t.artist || ''} — ${t.title || t.raw_title || id}` : `track ${id}`;
  const isAudition = fromModal && editIsAudition;
  const ok = await confirmDialog({
    title: 'Delete track?',
    message: `“${label}” — removes the library file and drops it from the player at the next sync. This can't be undone.`,
    okLabel: 'Delete', danger: true,
  });
  if (!ok) return;
  try {
    await api(`/api/tracks/${id}`, { method: 'DELETE' });
    if (fromModal) closeEdit();   // confirmed above, so it's safe to tear the modal down now
    toast('deleted');
    // Refresh the list the deleted track belonged to (an audition is excluded from the Library).
    if (isAudition) { loadAuditions(); updateAuditionBadge(); }
    else loadLibrary();
  } catch (e) { toast(`delete: ${e.message}`, true); }
}

// view toggle + sortable headers + filters
$('#view-list').addEventListener('click', () => { viewMode = 'list'; setToggle(); renderLibrary(); });
$('#view-grid').addEventListener('click', () => { viewMode = 'grid'; setToggle(); renderLibrary(); });
function setToggle() {
  $('#view-list').classList.toggle('active', viewMode === 'list');
  $('#view-grid').classList.toggle('active', viewMode === 'grid');
}
$$('#lib-table thead th[data-sort]').forEach((th) => th.addEventListener('click', () => {
  const col = th.dataset.sort;
  if (sortCol === col) sortDir = sortDir === 'asc' ? 'desc' : 'asc';
  else { sortCol = col; sortDir = NUMERIC.has(col) ? 'desc' : 'asc'; }
  renderLibrary();
}));
$('#f-apply').addEventListener('click', loadLibrary);
$('#f-hide-down').addEventListener('change', loadLibrary);
$('#f-q').addEventListener('keydown', (e) => { if (e.key === 'Enter') loadLibrary(); });
$('#f-genre').addEventListener('keydown', (e) => { if (e.key === 'Enter') loadLibrary(); });

async function loadStorage() {
  try {
    const s = await api('/api/stats/storage');
    $('#storage').textContent =
      `Library ${fmtGB(s.library_bytes)} · Device ~${fmtGB(s.device_projected_bytes)} / ${fmtGB(s.device_cap_bytes)}`;
  } catch (e) { /* non-critical */ }
}

// --- cover lightbox ----------------------------------------------------------

function openLightbox(id) {
  const img = $('#lightbox-img');
  img.onerror = () => { $('#lightbox').classList.add('hidden'); toast('no cover for this track'); };
  img.src = `${artUrl(id)}?t=${Date.now()}`;
  $('#lightbox').classList.remove('hidden');
}
$('#lightbox').addEventListener('click', () => $('#lightbox').classList.add('hidden'));

// --- combined editor: cover + audio + trim ----------------------------------

let editId = null;
// Editor title: "Artist — Title" with a hover pencil that swaps in two inline inputs + Save.
function renderTitle(t) {
  const artist = t.artist || '';
  const title = t.title || t.raw_title || '';
  const h3 = $('#edit-track');
  h3.innerHTML =
    `<span id="et-text">${esc(artist || '—')} — ${esc(title || '—')}</span>` +
    `<button id="et-edit" class="icon" title="Edit artist / title">✎</button>`;
  $('#et-edit').addEventListener('click', () => beginTitleEdit(t.id, artist, title));
}

function beginTitleEdit(id, artist, title) {
  const h3 = $('#edit-track');
  h3.innerHTML =
    `<span class="et-form">` +
    `<input id="et-artist" placeholder="artist"> — <input id="et-title" placeholder="title">` +
    `<button id="et-save">Save</button>` +
    `<button id="et-cancel" class="icon" title="Cancel">✕</button>` +
    `<span id="et-err" class="err"></span>` +
    `</span>`;
  $('#et-artist').value = artist;
  $('#et-title').value = title;
  $('#et-artist').focus();
  $('#et-save').addEventListener('click', () => saveTitle(id));
  $('#et-cancel').addEventListener('click', () => openEdit(id));   // reload to discard
  h3.querySelectorAll('input').forEach((inp) => inp.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') saveTitle(id);
    if (e.key === 'Escape') openEdit(id);
  }));
}

async function saveTitle(id) {
  const artist = $('#et-artist').value.trim();
  const title = $('#et-title').value.trim();
  const err = $('#et-err');
  if (err) err.textContent = '';
  if (!artist || !title) { if (err) err.textContent = 'artist and title are required'; return; }
  try {
    await api(`/api/tracks/${id}/tags`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ artist, title }),
    });
    toast('saved — re-fetching tags for the new name');
    renderTitle({ id, artist, title });
    loadLibrary();
  } catch (e) {
    // Keep the form open so the user can fix a clash (409) or other error in place.
    if (err) err.textContent = e.message; else toast(`save: ${e.message}`, true);
  }
}

// R2 worker-derived attributes, read-only: "genre · subgenre · mood" + Last.fm crowd tags.
function attrLine(t) {
  const desc = [t.genre, t.subgenre, t.mood].filter(Boolean).map(esc).join(' · ');
  const lf = Array.isArray(t.lastfm_tags) && t.lastfm_tags.length
    ? `<span class="lf-tags">${t.lastfm_tags.map((x) => `<span class="lf-tag">${esc(x)}</span>`).join('')}</span>` : '';
  if (!desc && !lf) return '<span class="muted">not characterized yet</span>';
  return [desc, lf].filter(Boolean).join(' &nbsp;·&nbsp; ');
}

// "Why this track" panel (R4b): the recommender's case for a ranked audition — score, the seed it
// came from (provenance), and the one-line reasoning. Its own block, the seam to grow later into a
// verbose reranker / chat over a music-understanding model. Empty (hidden) when the track is unscored.
function renderWhyPanel(t) {
  const panel = $('#edit-why');
  if (t.candidate_score == null) { panel.classList.add('hidden'); panel.innerHTML = ''; return; }
  const s = Number(t.candidate_score);
  const cls = s > 0 ? 'score-pos' : s < 0 ? 'score-neg' : '';
  const prov = t.discovered_via ? provenance(t.discovered_via) : 'discovered candidate';
  const reason = t.score_why ? `<div class="why-reason">${esc(t.score_why)}</div>` : '';
  // Roadmap #1: the calibrated decile label ("≈ top-decile match"), keeping the raw score alongside.
  const label = t.score_label ? `<span class="why-pct muted">${esc(t.score_label)}</span>` : '';
  panel.innerHTML =
    `<div class="why-head">Why this audition` +
    `<span class="why-score ${cls}">★ ${s.toFixed(2)}</span>${label}</div>` +
    `<div class="why-prov muted">discovered ${prov}</div>` + reason;
  panel.classList.remove('hidden');
}

let editFb = { feedback: null, reason_tags: [] };
let editIsAudition = false;   // audition context: feedback save refreshes the queue + closes
async function openEdit(id) {
  editId = id;
  $('#trim-err').textContent = '';
  $('#fb-status').textContent = '';
  try {
    const t = await api(`/api/tracks/${id}`);
    editIsAudition = t.source_kind === 'audition';
    renderTitle(t);
    $('#edit-attrs').innerHTML = attrLine(t);
    renderWhyPanel(t);
    $('#edit-art').onerror = () => { $('#edit-art').classList.add('no-art'); };
    $('#edit-art').classList.remove('no-art');
    $('#edit-art').src = `${artUrl(id)}?t=${Date.now()}`;
    $('#edit-audio').src = `/api/tracks/${id}/audio`;
    // Trim editor is for device-export tracks only — an audition isn't on the device yet.
    $('#trim-editor').classList.toggle('hidden', editIsAudition);
    $('#trim-start').value = Number(t.trim_start_sec ?? 0).toFixed(2);
    $('#trim-end').value = Number(t.trim_end_sec ?? (t.duration_sec ?? 0)).toFixed(2);
    $('#trim-dur').textContent = `duration: ${fmtDur(t.duration_sec)} (${fmt1(t.duration_sec)}s)`;
    editFb = { feedback: t.feedback ?? null, reason_tags: Array.isArray(t.reason_tags) ? [...t.reason_tags] : [] };
    $('#edit-notes').value = t.notes || '';
    renderEditFb();
    $('#edit-modal').classList.remove('hidden');
  } catch (e) { toast(`edit: ${e.message}`, true); }
}

function renderEditFb() {
  $('#edit-fb').innerHTML = FEEDBACK.map((f) =>
    `<button data-efb="${f.v}" class="icon fb-btn${editFb.feedback === f.v ? ' on' : ''}" title="${esc(f.title)}">${f.icon}</button>`).join('');
  $('#edit-chips').innerHTML = REASON_TAGS.map((c) =>
    `<button data-chip="${c}" class="chip${editFb.reason_tags.includes(c) ? ' on' : ''}">${c.replace(/_/g, ' ')}</button>`).join('');
  $$('#edit-fb [data-efb]').forEach((b) => b.addEventListener('click', () => {
    const v = Number(b.dataset.efb);
    editFb.feedback = editFb.feedback === v ? null : v;     // toggle the rating off on re-click
    renderEditFb();
  }));
  $$('#edit-chips [data-chip]').forEach((b) => b.addEventListener('click', () => {
    const c = b.dataset.chip;
    const i = editFb.reason_tags.indexOf(c);
    if (i >= 0) editFb.reason_tags.splice(i, 1); else editFb.reason_tags.push(c);
    renderEditFb();
  }));
}

$('#fb-save').addEventListener('click', async () => {
  try {
    const res = await api(`/api/tracks/${editId}/feedback`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        feedback: editFb.feedback,
        reason_tags: editFb.reason_tags,
        notes: $('#edit-notes').value.trim() || null,
      }),
    });
    $('#fb-status').textContent = 'saved';
    if (editIsAudition) {
      // A promote (👍/🔥) or drop (👎) settles the verdict — the card leaves the queue, so refresh
      // the audition list + its badge and close (a promoted track now shows up in the Library).
      toast(res && res.promoted ? 'kept — added to your library, syncs to the player' : 'feedback saved');
      closeEdit();
      loadAuditions();
      updateAuditionBadge();
    } else {
      toast('feedback saved');
      loadLibrary();
    }
  } catch (e) { $('#fb-status').textContent = e.message; }
});

$('#edit-cancel').addEventListener('click', closeEdit);
function closeEdit() {
  const a = $('#edit-audio'); a.pause(); a.removeAttribute('src'); a.load();
  $('#edit-modal').classList.add('hidden');
}

// Click the modal cover to enlarge it (the lightbox now lives behind the editor, not the rows).
$('#edit-art').addEventListener('click', () => { if (editId) openLightbox(editId); });
$('#edit-delete').addEventListener('click', () => { if (editId) deleteTrack(editId, true); });

$('#trim-start-here').addEventListener('click', () => { $('#trim-start').value = $('#edit-audio').currentTime.toFixed(2); });
$('#trim-end-here').addEventListener('click', () => { $('#trim-end').value = $('#edit-audio').currentTime.toFixed(2); });

$('#trim-save').addEventListener('click', async () => {
  try {
    await api(`/tracks/${editId}/trim`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        trim_start_sec: Number($('#trim-start').value),
        trim_end_sec: Number($('#trim-end').value),
      }),
    });
    toast('trim saved');
    loadLibrary();
  } catch (e) { $('#trim-err').textContent = e.message; }
});

$('#edit-art-file').addEventListener('change', async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  try {
    await api(`/api/tracks/${editId}/art`, {
      method: 'POST',
      headers: { 'Content-Type': file.type || 'application/octet-stream' },
      body: file,
    });
    $('#edit-art').classList.remove('no-art');
    $('#edit-art').src = `${artUrl(editId)}?t=${Date.now()}`;   // cache-bust the new cover
    toast('cover updated');
    loadLibrary();
  } catch (err) { toast(`cover: ${err.message}`, true); }
  e.target.value = '';
});

// --- audition loop (R3 discovery) -------------------------------------------

let audTracks = [];

async function loadAuditions() {
  try {
    // Unrated auditions only: hide_downvoted drops the ones you've dropped; a kept (upvoted)
    // track is promoted to source_kind='manual' server-side, so it leaves this list too.
    const data = await api('/api/tracks?source_kind=audition&hide_downvoted=1');
    audTracks = data.tracks;
    $('#aud-count').textContent = audTracks.length ? `${audTracks.length} waiting` : '';
    renderAuditions();
  } catch (e) { toast(`auditions: ${e.message}`, true); }
}

// "lastfm:similar:Noisia" -> "via Noisia · Last.fm"; "lastfm:tag:neurofunk" -> "via #neurofunk · Last.fm"
function provenance(via) {
  if (!via) return '';
  const p = String(via).split(':');
  if (p[0] === 'lastfm' && p[1] === 'similar' && p[2]) return `via ${esc(p.slice(2).join(':'))} · Last.fm`;
  if (p[0] === 'lastfm' && p[1] === 'tag' && p[2]) return `via #${esc(p.slice(2).join(':'))} · Last.fm`;
  return esc(via);
}

// R4b: the taste-ranking score + a one-line "why" the recommender surfaced this candidate.
// candidate_score is null until the worker has enriched + scored the track (BPM/tags arrive first).
function scoreLine(t) {
  if (t.candidate_score == null) return '<div class="score muted">ranking…</div>';
  const s = Number(t.candidate_score);
  const cls = s > 0 ? 'score-pos' : s < 0 ? 'score-neg' : '';
  const why = t.score_why ? ` · ${esc(t.score_why)}` : '';
  const label = t.score_label ? ` · ${esc(t.score_label)}` : '';   // roadmap #1 calibrated decile
  return `<div class="score muted ${cls}" title="${esc(t.score_why || '')}">★ ${s.toFixed(2)}${label}${why}</div>`;
}

function renderAuditions() {
  $('#aud-empty').classList.toggle('hidden', audTracks.length > 0);
  // Play from 0:00 and let the user scrub — no media fragment to the detected drop anymore.
  $('#aud-grid').innerHTML = audTracks.map((t) => `
    <div class="track-card aud-card" data-id="${t.id}">
      <div class="cover" style="background-image:url('${artUrl(t.id)}')"></div>
      <div class="meta">
        <div class="t" title="${esc(t.title || '')}">${esc(t.title || t.raw_title || '')}</div>
        <div class="a muted" title="${esc(t.artist || '')}">${esc(t.artist || t.channel || '')}</div>
        <div class="facts muted">${fmt1(t.bpm)} bpm · ${fmtDur(t.duration_sec)}</div>
        <div class="prov muted">${provenance(t.discovered_via)}</div>
        ${scoreLine(t)}
        <audio class="aud-audio" controls preload="none" src="/api/tracks/${t.id}/audio"></audio>
        <div class="card-fb">${feedbackButtons(t)}</div>
      </div>
    </div>`).join('');
  // The card body opens the full editor modal (player + why + feedback + delete); the inline
  // player + thumbs stay for quick triage, so both stop propagation to not also open the modal.
  $$('#aud-grid [data-fb]').forEach((b) => b.addEventListener('click', (e) => {
    e.stopPropagation();
    auditionFeedback(b.closest('.fb').dataset.id, Number(b.dataset.fb));
  }));
  $$('#aud-grid .aud-audio').forEach((a) => a.addEventListener('click', (e) => e.stopPropagation()));
  $$('#aud-grid .aud-card').forEach((card) => card.addEventListener('click', () => openEdit(card.dataset.id)));
}

async function auditionFeedback(id, value) {
  const t = audTracks.find((x) => String(x.id) === String(id));
  const next = (t && t.feedback === value) ? null : value;
  try {
    const res = await api(`/api/tracks/${id}/feedback`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ feedback: next, reason_tags: (t && t.reason_tags) || [], notes: (t && t.notes) || null }),
    });
    if (res && res.promoted) toast('kept — added to your library, syncs to the player');
    else if (next === -1) toast('dropped');
    else toast(next == null ? 'rating cleared' : 'saved');
    loadAuditions();   // promoted/dropped cards leave the queue on reload
    updateAuditionBadge();
  } catch (e) { toast(`feedback: ${e.message}`, true); }
}

// The unrated-audition count on the nav tab — a nudge to triage the queue. Updated on app start
// and after a refill / rating (the only things that change it). Hidden at zero.
async function updateAuditionBadge() {
  try {
    const { count } = await api('/api/discover/pending');
    const badge = $('#aud-badge');
    badge.textContent = count > 0 ? count : '';
    badge.classList.toggle('hidden', count === 0);
  } catch (e) { /* non-critical */ }
}

$('#aud-refill').addEventListener('click', async () => {
  const btn = $('#aud-refill');
  btn.disabled = true; btn.textContent = '↻ Refilling…';
  try {
    const r = await api('/api/discover/refill', { method: 'POST' });
    toast(`refill: +${r.enqueued} new (${r.candidates} candidates from ${r.seeds} artists + ${r.tag_seeds} tags)`);
    loadAuditions();
    updateAuditionBadge();
  } catch (e) { toast(`refill: ${e.message}`, true); }
  finally { btn.disabled = false; btn.textContent = '↻ Refill audition queue'; }
});

// --- playlist builder --------------------------------------------------------

let lastBuild = null;
let bandPresets = [];

async function loadPresets() {
  try {
    const { presets } = await api('/api/playlist/bands');
    bandPresets = presets;
    $('#p-preset').innerHTML =
      '<option value="">custom band…</option>' +
      presets.map((p, i) => `<option value="${i}">${esc(p.name)}</option>`).join('');
  } catch (e) { /* builder still works with manual band entry */ }
}

$('#p-preset').addEventListener('change', (e) => {
  const p = bandPresets[e.target.value];
  if (!p) return;
  $('#p-bpm-min').value = p.bpm_min;
  $('#p-bpm-max').value = p.bpm_max;
  $('#p-harmonic').checked = p.harmonic;
});

$('#p-build').addEventListener('click', async () => {
  const params = new URLSearchParams({
    bpm_min: $('#p-bpm-min').value,
    bpm_max: $('#p-bpm-max').value,
    target_minutes: $('#p-target').value,
    harmonic: $('#p-harmonic').checked,
  });
  try {
    const data = await api(`/api/playlist/preview?${params}`);
    lastBuild = data;
    $('#p-summary').textContent =
      `${data.count} tracks · ${data.total_minutes} min (target ${data.target_minutes})`;
    $('#p-table tbody').innerHTML = data.tracks.map((t) => `
      <tr><td>${esc(t.artist || '')}</td><td>${esc(t.title || '')}</td>
      <td class="num">${fmt1(t.bpm)}</td><td class="num">${fmtDur(t.duration_sec)}</td></tr>`).join('');
    $('#p-save').disabled = data.count === 0;
  } catch (e) { toast(`build: ${e.message}`, true); }
});

$('#p-save').addEventListener('click', async () => {
  if (!lastBuild || !lastBuild.tracks.length) return;
  const name = $('#p-name').value.trim();
  if (!name) { toast('name the playlist first', true); return; }
  try {
    await api('/api/playlists', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        name,
        bpm_min: lastBuild.band[0],
        bpm_max: lastBuild.band[1],
        target_min: lastBuild.target_minutes,
        youtube_ids: lastBuild.tracks.map((t) => t.youtube_id),
      }),
    });
    $('#p-name').value = '';
    toast(`saved "${name}"`);
    loadSaved();
  } catch (e) { toast(`save: ${e.message}`, true); }
});

async function loadSaved() {
  try {
    const data = await api('/api/playlists');
    $('#p-saved tbody').innerHTML = data.playlists.map((p) => `
      <tr>
        <td>${esc(p.name)}</td>
        <td>${fmt1(p.bpm_min)}–${fmt1(p.bpm_max)}</td>
        <td>${fmt1(p.target_min)} min</td>
        <td class="num">${p.count}</td>
        <td><button data-del="${p.id}" class="secondary">delete</button></td>
      </tr>`).join('');
    $$('#p-saved [data-del]').forEach((b) => b.addEventListener('click', async () => {
      try { await api(`/api/playlists/${b.dataset.del}`, { method: 'DELETE' }); loadSaved(); toast('deleted'); }
      catch (e) { toast(`delete: ${e.message}`, true); }
    }));
  } catch (e) { toast(`playlists: ${e.message}`, true); }
}

// --- settings: taste profile (R4a, read-only) --------------------------------

function renderWeights(weights, kind) {
  const items = Object.entries(weights || {}).sort((a, b) => b[1] - a[1]);
  if (!items.length) return '';
  const chips = items.map(([k, v]) =>
    `<span class="weight ${v >= 0 ? 'pos' : 'neg'}">${esc(k)} ${v >= 0 ? '+' : ''}${esc(v)}</span>`
  ).join('');
  return `<div class="weight-group"><span class="muted">${esc(kind)}</span> ${chips}</div>`;
}

async function loadTaste() {
  try {
    const d = await api('/api/settings/taste-profile');
    $('#taste-prose').textContent = d.profile_md || 'No profile yet.';
    $('#taste-weights').innerHTML =
      renderWeights(d.tag_weights, 'tags') + renderWeights(d.artist_weights, 'artists');
    const ev = d.eval || {};
    // Roadmap #1: the offline leave-one-out back-test. AUC needs both 👍 and 👎 present.
    const auc = ev.has_eval && ev.auc != null
      ? `back-test AUC ${Number(ev.auc).toFixed(2)} · n=${ev.n} (${ev.n_pos}+/${ev.n_neg}−)`
      : (ev.has_eval ? `back-test n=${ev.n} (need 👍 and 👎 for AUC)` : '');
    $('#taste-meta').textContent =
      (d.has_profile ? '' : '(not built yet) ') + `· ${d.ratings_since_profile} new rating(s) since last build`
      + (auc ? ` · ${auc}` : '');
  } catch (e) { toast(`taste: ${e.message}`, true); }
}
$('#taste-rebuild').addEventListener('click', async () => {
  $('#taste-status').textContent = 'rebuilding…';
  try {
    await api('/api/settings/taste-profile/rebuild', { method: 'POST' });
    $('#taste-status').textContent = 'rebuilt';
    toast('taste profile rebuilt');
    loadTaste();
  } catch (e) { $('#taste-status').textContent = ''; toast(`taste: ${e.message}`, true); }
});

// --- settings: discovery performance (Roadmap #2, read-only ledger metrics) --

function pct(rate) {
  return rate === null || rate === undefined ? '—' : `${Math.round(rate * 100)}%`;
}

// Below this many verdicts the numbers are anecdote, not signal — render a caveat.
const DISCO_SMALL_N = 12;

function renderMetrics(d) {
  if (!d.total) {
    const since = d.collecting_since ? ` since ${fmtWhen(d.collecting_since)}` : '';
    return `<p class="muted">No audition verdicts recorded yet — collecting${since || ' from your next 👍/👎/delete on an audition'}. ` +
      `Past verdicts couldn't be backfilled (promotions cleared their scores, deletions removed the rows), so this starts empty.</p>`;
  }
  const caveat = d.total < DISCO_SMALL_N
    ? `<p class="disco-caveat">⚠ only ${d.total} verdict(s) so far — treat these as directional, not statistical.</p>`
    : '';
  const w = d.window;
  const rows = d.by_source.map((s) => `
    <tr>
      <td class="mono">${esc(s.source)}</td>
      <td class="num">${pct(s.keep_rate)}</td>
      <td class="num muted">${s.kept}/${s.total}</td>
    </tr>`).join('') || '<tr><td colspan="3" class="muted">—</td></tr>';
  const sc = d.score;
  const scoreLine = (sc.kept.mean !== null || sc.rejected.mean !== null)
    ? `<p class="muted">Mean score — kept: ${sc.kept.mean ?? '—'} (n=${sc.kept.n}) · rejected: ${sc.rejected.mean ?? '—'} (n=${sc.rejected.n})</p>`
    : '';
  const terciles = (sc.terciles && sc.terciles.length)
    ? `<p class="muted">Keep-rate by score tercile — ` +
      sc.terciles.map((t) => `${esc(t.label)} ${pct(t.keep_rate)} (${t.kept}/${t.total})`).join(' · ') + '</p>'
    : '';
  return `
    ${caveat}
    <div class="disco-headline">
      <span class="disco-big">${pct(d.keep_rate)}</span>
      <span class="muted">keep-rate · <b>${d.kept}</b> kept / <b>${d.total}</b> verdicts
        (${d.rejected} rejected, ${d.deleted} deleted)</span>
    </div>
    <p class="muted">Trend — last ${w.days}d: ${pct(w.days_keep_rate)} (${w.days_kept}/${w.days_total})
      · last ${w.recent_n}: ${pct(w.recent_keep_rate)} (${w.recent_kept}/${w.recent_total})</p>
    <table class="disco-sources">
      <thead><tr><th>Source</th><th class="num">Keep</th><th class="num">n</th></tr></thead>
      <tbody>${rows}</tbody>
    </table>
    ${scoreLine}${terciles}
    <p class="muted disco-since">Collecting since ${fmtWhen(d.collecting_since)}.</p>`;
}

async function loadMetrics() {
  try {
    const d = await api('/api/discover/metrics');
    $('#disco-metrics').innerHTML = renderMetrics(d);
  } catch (e) {
    $('#disco-metrics').textContent = `metrics: ${e.message}`;
  }
}

// --- settings: monitored playlists (Phase 4 playlist monitoring) -------------

function fmtWhen(iso) {
  if (!iso) return 'never';
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? esc(iso) : d.toLocaleString();
}

async function loadMonitor() {
  try {
    const data = await api('/api/monitor/playlists');
    $('#mon-table tbody').innerHTML = data.playlists.map((p) => `
      <tr>
        <td>${esc(p.name || '—')}</td>
        <td class="mono">${esc(p.youtube_playlist_id)}</td>
        <td class="muted">${fmtWhen(p.last_checked_at)}</td>
        <td><label class="check"><input type="checkbox" data-mon-en="${p.id}"${p.enabled ? ' checked' : ''}> on</label></td>
        <td><button data-mon-del="${p.id}" class="secondary">delete</button></td>
      </tr>`).join('') ||
      '<tr><td colspan="5" class="muted">No monitored playlists yet.</td></tr>';
    $$('#mon-table [data-mon-en]').forEach((c) => c.addEventListener('change', async () => {
      try {
        await api(`/api/monitor/playlists/${c.dataset.monEn}`, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ enabled: c.checked }),
        });
        toast(c.checked ? 'monitoring enabled' : 'monitoring paused');
      } catch (e) { toast(`monitor: ${e.message}`, true); loadMonitor(); }
    }));
    $$('#mon-table [data-mon-del]').forEach((b) => b.addEventListener('click', async () => {
      if (!(await confirmDialog({ title: 'Stop monitoring?',
        message: 'Remove this playlist from monitoring? Tracks already downloaded stay in your library.',
        okLabel: 'Remove', danger: true }))) return;
      try { await api(`/api/monitor/playlists/${b.dataset.monDel}`, { method: 'DELETE' }); loadMonitor(); toast('removed'); }
      catch (e) { toast(`monitor: ${e.message}`, true); }
    }));
  } catch (e) { toast(`monitor: ${e.message}`, true); }
}

$('#mon-add').addEventListener('click', async () => {
  const url = $('#mon-url').value.trim();
  if (!url) { toast('paste a playlist URL or id first', true); return; }
  try {
    await api('/api/monitor/playlists', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url, name: $('#mon-name').value.trim() || null }),
    });
    $('#mon-url').value = ''; $('#mon-name').value = '';
    toast('playlist added');
    loadMonitor();
  } catch (e) { toast(`add: ${e.message}`, true); }
});

$('#mon-check').addEventListener('click', async () => {
  const btn = $('#mon-check');
  btn.disabled = true; btn.textContent = '↻ Checking…';
  try {
    const r = await api('/api/monitor/check', { method: 'POST' });
    toast(`checked ${r.checked} playlist(s): +${r.enqueued} new track(s)`);
    loadMonitor();
    loadQueue();
  } catch (e) { toast(`check: ${e.message}`, true); }
  finally { btn.disabled = false; btn.textContent = '↻ Check now'; }
});

// --- settings: librarian prompt ---------------------------------------------

async function loadPrompt() {
  try {
    const data = await api('/api/settings/librarian-prompt');
    $('#prompt-text').value = data.prompt;
    $('#prompt-default').textContent = data.is_default ? '(built-in default)' : '(customized)';
  } catch (e) { toast(`prompt: ${e.message}`, true); }
}
$('#prompt-save').addEventListener('click', async () => {
  try {
    await api('/api/settings/librarian-prompt', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ prompt: $('#prompt-text').value }),
    });
    $('#prompt-status').textContent = 'saved';
    $('#prompt-default').textContent = '(customized)';
    toast('prompt saved');
  } catch (e) { toast(`prompt: ${e.message}`, true); }
});

// --- sync now ----------------------------------------------------------------

$('#sync-now').addEventListener('click', async () => {
  try { await api('/api/sync-now', { method: 'POST' }); toast('device sync triggered'); }
  catch (e) { toast(`sync: ${e.message}`, true); }
});

// --- boot --------------------------------------------------------------------

loadLibrary();                  // Library is the landing tab now
loadQueue();
updateAuditionBadge();          // show the pending-audition nudge on the nav tab from the start
setInterval(loadQueue, 4000);
