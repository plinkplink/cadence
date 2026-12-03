// ==UserScript==
// @name         Cadence — ⬇ enqueue track
// @namespace    https://github.com/plinkplink/cadence
// @version      0.1.0
// @description  Inject a "⬇ Cadence" button into the YouTube / YouTube Music player bar that POSTs the current URL to the Cadence helper.
// @match        https://www.youtube.com/*
// @match        https://music.youtube.com/*
// @grant        GM_xmlhttpRequest
// @connect      *
// @run-at       document-idle
// ==/UserScript==

/*
 * Cross-box call: an HTTPS YouTube page POSTs to a plain-HTTP LAN host. This works ONLY
 * because GM_xmlhttpRequest is a privileged userscript API that bypasses both CORS and the
 * page's mixed-content policy — load-bearing, not cosmetic (see docs/Cadence.md §3). Do not
 * "modernise" this to fetch().
 *
 * Set HELPER to your Debian server's LAN address + port ([server] in config.toml).
 */
(function () {
  'use strict';

  const HELPER = 'http://<server-lan-ip>:8765/enqueue'; // the Cadence helper: [server].host/port in config.toml
  const BTN_ID = 'cadence-enqueue-btn';

  function flash(btn, text, color) {
    const original = btn.textContent;
    btn.textContent = text;
    btn.style.color = color;
    setTimeout(() => { btn.textContent = original; btn.style.color = ''; }, 2000);
  }

  function enqueue(btn) {
    const url = location.href;
    GM_xmlhttpRequest({
      method: 'POST',
      url: HELPER,
      headers: { 'Content-Type': 'application/json' },
      data: JSON.stringify({ url }),
      onload: (res) => {
        if (res.status >= 200 && res.status < 300) {
          let status = 'queued';
          try { status = JSON.parse(res.responseText).status; } catch (_) {}
          flash(btn, '✓ ' + status, '#3ea6ff');
        } else {
          flash(btn, '✗ ' + res.status, '#ff5252');
        }
      },
      onerror: () => flash(btn, '✗ no helper', '#ff5252'),
      ontimeout: () => flash(btn, '✗ timeout', '#ff5252'),
      timeout: 8000,
    });
  }

  function makeButton() {
    const btn = document.createElement('button');
    btn.id = BTN_ID;
    btn.textContent = '⬇ Cadence';
    btn.title = 'Enqueue this track in Cadence';
    btn.style.cssText =
      'background:transparent;border:0;color:inherit;cursor:pointer;' +
      'font:500 13px/1 Roboto,Arial,sans-serif;padding:0 12px;height:36px;';
    btn.addEventListener('click', (e) => { e.preventDefault(); enqueue(btn); });
    return btn;
  }

  function inject() {
    if (document.getElementById(BTN_ID)) return;
    // Desktop YouTube player controls bar; falls back to a fixed corner button elsewhere.
    const bar = document.querySelector('.ytp-right-controls');
    if (bar) {
      bar.insertBefore(makeButton(), bar.firstChild);
      return;
    }
    const btn = makeButton();
    btn.style.position = 'fixed';
    btn.style.top = '12px';
    btn.style.right = '12px';
    btn.style.zIndex = '9999';
    btn.style.background = 'rgba(0,0,0,0.7)';
    btn.style.borderRadius = '4px';
    document.body.appendChild(btn);
  }

  // YouTube is an SPA: re-inject on navigation and DOM churn.
  const observer = new MutationObserver(() => inject());
  observer.observe(document.documentElement, { childList: true, subtree: true });
  document.addEventListener('yt-navigate-finish', inject);
  inject();
})();
