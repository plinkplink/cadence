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
const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (c) => (
  { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

// --- tabs --------------------------------------------------------------------

$$('#tabs button').forEach((btn) => btn.addEventListener('click', () => {
  $$('#tabs button').forEach((b) => b.classList.toggle('active', b === btn));
  const tab = btn.dataset.tab;
  $$('.tab').forEach((s) => s.classList.toggle('active', s.id === `tab-${tab}`));
  if (tab === 'library') loadLibrary();
  if (tab === 'playlist') loadSaved();
  if (tab === 'settings') loadPrompt();
}));

// --- queue -------------------------------------------------------------------

async function loadQueue() {
  try {
    const data = await api('/api/stats/queue-summary');
    $('#queue-summary').innerHTML = Object.entries(data.counts)
      .map(([k, n]) => `<div class="card"><div class="n">${n}</div><div class="label">${k}</div></div>`)
      .join('') + `<div class="card"><div class="n">${data.total}</div><div class="label">total</div></div>`;
  } catch (e) { /* leave last good view */ }
}

// --- library -----------------------------------------------------------------

async function loadLibrary() {
  const params = new URLSearchParams();
  const q = $('#f-q').value.trim();
  const status = $('#f-status').value;
  const bmin = $('#f-bpm-min').value;
  const bmax = $('#f-bpm-max').value;
  if (q) params.set('q', q);
  if (status) params.set('status', status);
  if (bmin) params.set('bpm_min', bmin);
  if (bmax) params.set('bpm_max', bmax);
  params.set('order', $('#f-order').value);
  try {
    const data = await api(`/api/tracks?${params}`);
    $('#lib-count').textContent = `${data.tracks.length} of ${data.total}`;
    $('#lib-table tbody').innerHTML = data.tracks.map((t) => `
      <tr>
        <td>${esc(t.artist || t.channel || '')}</td>
        <td>${esc(t.title || t.raw_title || '')}</td>
        <td class="num">${fmt1(t.bpm)}</td>
        <td class="num">${fmt1(t.loudness_lufs)}</td>
        <td class="num">${fmtDur(t.duration_sec)}</td>
        <td>${esc(t.audio_format || '')}</td>
        <td><span class="status ${esc(t.status)}">${esc(t.status)}</span></td>
        <td><button data-trim="${t.id}" class="secondary">trim</button></td>
      </tr>`).join('');
    $$('#lib-table [data-trim]').forEach((b) =>
      b.addEventListener('click', () => openTrim(b.dataset.trim)));
  } catch (e) { toast(`library: ${e.message}`, true); }
}

$('#f-apply').addEventListener('click', loadLibrary);
$('#f-q').addEventListener('keydown', (e) => { if (e.key === 'Enter') loadLibrary(); });

// --- trim modal --------------------------------------------------------------

let trimId = null;
async function openTrim(id) {
  trimId = id;
  $('#trim-err').textContent = '';
  try {
    const t = await api(`/api/tracks/${id}`);
    $('#trim-track').textContent = `${t.artist || ''} — ${t.title || t.raw_title || ''}`;
    $('#trim-start').value = t.trim_start_sec ?? 0;
    $('#trim-end').value = t.trim_end_sec ?? (t.duration_sec ?? 0);
    $('#trim-dur').textContent = `duration: ${fmtDur(t.duration_sec)} (${fmt1(t.duration_sec)}s)`;
    $('#trim-modal').classList.remove('hidden');
  } catch (e) { toast(`trim: ${e.message}`, true); }
}
$('#trim-cancel').addEventListener('click', () => $('#trim-modal').classList.add('hidden'));
$('#trim-save').addEventListener('click', async () => {
  try {
    await api(`/tracks/${trimId}/trim`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        trim_start_sec: Number($('#trim-start').value),
        trim_end_sec: Number($('#trim-end').value),
      }),
    });
    $('#trim-modal').classList.add('hidden');
    toast('trim saved');
    loadLibrary();
  } catch (e) { $('#trim-err').textContent = e.message; }
});

// --- playlist builder --------------------------------------------------------

let lastBuild = null;
$('#p-build').addEventListener('click', async () => {
  const params = new URLSearchParams({
    bpm_min: $('#p-bpm-min').value,
    bpm_max: $('#p-bpm-max').value,
    target_minutes: $('#p-target').value,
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

loadQueue();
setInterval(loadQueue, 4000);
