// Router, polling and page chrome (stale-data notice, API key prompt, legend).
// Each screen module exports: title, interval (seconds), load(param) -> data, render(data, ctx) -> nodes.
import * as api from './api.js';
import { el } from './dom.js';
import { drawLegend } from './marks.js';
import * as watch from './watch.js';
import * as entry from './entry.js';
import * as gate from './gate.js';
import * as ledger from './ledger.js';
import * as tour from './tour.js';

const SCREENS = { watch, entry, gate, ledger, tour };
const main = document.getElementById('app');
const notice = document.getElementById('notice');
const modeTag = document.getElementById('mode');

let route = parse();
let data = null;          // last good data for the current screen (kept when a fetch fails)
let failures = 0;
let unreachable = false;  // last failure was "no answer" (network) or a 5xx
let timer = 0;
let generation = 0;       // bumps on navigation so a slow answer for the old screen is dropped

function parse() {
  const [name, param] = location.hash.replace(/^#\/?/, '').split('/');
  if (!SCREENS[name] || (name === 'entry' && !param)) return { name: 'watch' };
  return { name, param: param ? decodeURIComponent(param) : undefined };
}

let lastSig = '';
const ctx = {
  rerender: () => paint(),
  reload: () => refresh(true),
};

// Re-render from the last data, keeping keyboard focus on the same control (matched by data-key).
function paint() {
  if (!data) return;
  const key = document.activeElement?.dataset?.key;
  main.replaceChildren(...[SCREENS[route.name].render(data, ctx)].flat(Infinity).filter(Boolean));
  if (key) main.querySelector(`[data-key="${CSS.escape(key)}"]`)?.focus();
}

async function refresh(force = false) {
  clearTimeout(timer);
  const gen = generation;
  const screen = SCREENS[route.name];
  try {
    const info = await api.syncServer();
    modeTag.textContent = info.mode === 'scripted' ? 'Demo' : 'Live';
    const next = await screen.load(route.param);
    if (gen !== generation) return;
    const sig = JSON.stringify(next);
    const unchanged = force !== true && data !== null && sig === lastSig;
    lastSig = sig;
    data = next;
    failures = 0;
    unreachable = false;
    if (route.name === 'entry') tour.markOpened(route.param);
    const editing = main.contains(document.activeElement) && /^(SELECT|INPUT|TEXTAREA)$/.test(document.activeElement.tagName);
    if (!unchanged && !editing) paint();
  } catch (err) {
    if (gen !== generation) return;
    failures += 1;
    // Only "no answer" or a server error makes the data stale; a 404/401 is an answer.
    unreachable = err.status === 0 || err.status >= 500;
    if (!data) {
      const msg = err.status === 404 ? 'There is no such entry in the log.'
        : err.status === 401 ? 'The log is locked. Set the API key to read it.'
        : `The log could not be read: ${err.message}.`;
      main.replaceChildren(el('section.screen', el('h2', screen.title), el('p.empty', msg)));
    }
  }
  schedule();
}

// Poll: 3 s on the open entry, 10 s elsewhere; back off on failure; pause while the tab is hidden.
function schedule() {
  clearTimeout(timer);
  if (document.hidden) return;
  const base = SCREENS[route.name].interval * 1000;
  timer = setTimeout(refresh, failures ? Math.min(60000, base * 2 ** failures) : base);
}

function navigate() {
  route = parse();
  generation += 1;
  data = null;
  lastSig = '';
  failures = 0;
  document.title = `${SCREENS[route.name].title} - NightWatch`;
  for (const a of document.querySelectorAll('nav a')) {
    if (a.dataset.screen === route.name) a.setAttribute('aria-current', 'page');
    else a.removeAttribute('aria-current');
  }
  const navEntry = document.getElementById('nav-entry');
  navEntry.hidden = route.name !== 'entry';
  if (route.name === 'entry') navEntry.setAttribute('href', location.hash);
  main.replaceChildren(el('p.empty', 'Loading...'));
  main.focus({ preventScroll: true });
  refresh();
}

// Stale-data notice: never blank the screen; say how old the shown data is.
setInterval(() => {
  const age = api.lastOkAge();
  if (failures && unreachable && data && age != null) {
    notice.hidden = false;
    notice.textContent = `The server is not answering. What you see is ${Math.round(age)} s old; retrying.`;
  } else if (failures && unreachable && !data) {
    notice.hidden = false;
    notice.textContent = 'The server is not answering; retrying.';
  } else {
    notice.hidden = true;
  }
}, 1000);

// API key prompt. See api.js for where the key is kept (memory + sessionStorage only).
const dialog = document.getElementById('key-dialog');
const keyInput = document.getElementById('key-input');
let asked = false;   // prompt by itself once; afterwards the "API key" button reopens it
api.on('auth', () => { if (!dialog.open && !asked) { asked = true; dialog.showModal(); } });
document.getElementById('key-button').addEventListener('click', () => dialog.showModal());
document.getElementById('key-forget').addEventListener('click', () => { api.setKey(''); keyInput.value = ''; dialog.close(); refresh(true); });
dialog.addEventListener('close', () => {
  if (dialog.returnValue === 'save') { api.setKey(keyInput.value); keyInput.value = ''; refresh(true); }
});

document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); else clearTimeout(timer); });
window.addEventListener('hashchange', navigate);
// The rounds timeline turns vertical on narrow screens: redraw when crossing the breakpoint.
window.matchMedia('(max-width: 640px)').addEventListener('change', () => paint());
drawLegend(document.getElementById('legend'));
navigate();
