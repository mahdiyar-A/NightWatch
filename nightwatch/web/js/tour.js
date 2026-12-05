// THE TOUR: the guided demo. Five numbered, ruled steps; each button calls a real demo endpoint
// and a step is ticked only when the server's own data confirms it happened.
import { get, post, serverInfo, serverNow } from './api.js';
import { el, words, act, empty } from './dom.js';
import { lantern, lanternState, strip, gateReason, timeRule } from './marks.js';
import { miniRounds } from './rounds.js';

export const title = 'The Tour';
export const interval = 3;

// Tour progress (ids the server returned, confirmations seen) lives in sessionStorage. No secrets.
const SLOT = 'nightwatch.tour';
const tour = JSON.parse(sessionStorage.getItem(SLOT) || '{}');
const save = () => sessionStorage.setItem(SLOT, JSON.stringify(tour));
const said = {};
let scenarios = null;
let proof = null;
let picked = null;
const CHECK = String.fromCharCode(0x2713);   // check mark for a ticked step (kept ASCII in source)

// Called by main.js when the reader opens an entry: step 2 ticks once they open the tour's incident.
export function markOpened(id) {
  if (tour.incidentId && String(tour.incidentId) === String(id) && !tour.opened) { tour.opened = true; save(); }
}

export async function load() {
  if (!scenarios) scenarios = await get('/api/scenarios');
  const [detail, slack, queue] = await Promise.all([
    tour.incidentId ? get(`/api/incidents/${tour.incidentId}`) : null,
    tour.effectId ? get('/api/fake-slack') : null,
    tour.flooded ? get('/api/queue?org=demo-flood') : null,
  ]);
  // Server-confirmed ticks, remembered once seen.
  const settled = ['investigated', 'unfinished', 'merged', 'abandoned'];
  if (detail && settled.includes(detail.incident.status)) tour.replayed = true;
  const effect = detail?.effects?.find((e) => e.delivery_id === tour.effectId);
  const copies = (slack || []).filter((m) => m.metadata?.event_payload?.delivery_id === tour.effectId).length;
  if (effect && effect.outcome === 'succeeded' && copies === 1) tour.effectSettled = true;
  if (queue && queue.queued.length) tour.floodQueued = true;
  save();
  return { detail, effect, copies, queue };
}

function step(n, done, heading, body) {
  return el(`li.step${done ? '.done' : ''}`,
    el('span.step-no', { 'aria-hidden': 'true' }, done ? CHECK : String(n)),
    el('div.step-body', el('h3', heading, el('span.sr', done ? ' (done)' : ' (not done yet)')), body));
}

function button(label, key, work, ctx) {
  const out = el('p.said', { 'aria-live': 'polite' }, said[key] || '');
  const btn = el('button', { type: 'button', 'data-key': `tour-${key}` }, label);
  btn.addEventListener('click', () => act(btn, out, async () => { const msg = await work(); ctx.reload(); return msg; }, (s) => { said[key] = s; }));
  return [btn, out];
}

function replayStep(data, ctx) {
  picked = picked || (scenarios.includes('bad_deploy') ? 'bad_deploy' : scenarios[0]);
  const select = el('select', { 'aria-label': 'Lab scenario', 'data-key': 'tour-scenario', onchange: (e) => { picked = e.target.value; } },
    scenarios.map((s) => el('option', { value: s, selected: s === picked }, words(s))));
  const inc = data.detail?.incident;
  const info = serverInfo();
  return [el('p', 'Replay a recorded lab incident. Investigators go out in parallel; watch their rounds and the lantern.'),
    el('div.inline', select, button('Replay it', 'replay', async () => {
      const r = await post(`/api/replay/${encodeURIComponent(picked)}`);
      Object.assign(tour, { incidentId: r.incident_id, replayed: false, opened: false, effectId: null, effectSettled: false });
      save();
      return `Incident #${r.incident_id} opened (${words(r.status)}).`;
    }, ctx)),
    inc ? el('div.live', lantern(lanternState(data.detail.run, data.detail.events, info, serverNow()), info, true),
      el('a', { href: `#/entry/${inc.id}` }, `#${inc.id} ${inc.title}`), el('span.status-word', words(inc.status)),
      miniRounds((data.detail.findings || []).map((f) => ({ role: f.role, status: f.status, strength: f.strength })))) : null];
}

function effectStep(data, ctx) {
  const run = button('Lose a Slack response', 'effect', async () => {
    const e = await post(`/api/incidents/${tour.incidentId}/demo-effect?fault=drop_response`);
    tour.effectId = e.delivery_id; tour.effectSettled = false; save();
    return `Posted with the response thrown away. Delivery ${e.delivery_id}.`;
  }, ctx);
  return [el('p', 'Post to Slack, then drop the reply on the floor, as a network cut would. The ledger cannot know whether the post landed, so it looks before it tries again.'),
    tour.incidentId ? run : el('p.empty', 'Replay an incident first (step 1).'),
    data.effect ? [strip(data.effect, { full: true, now: serverNow() }),
      el('p.mono', `Messages in the channel for this delivery: ${data.copies}`)] : null];
}

function floodStep(data, ctx) {
  const queued = data.queue?.queued || [];
  return [el('p', 'Send 40 alerts at once. Duplicates fold together, and the rest wait at the gate with a reason instead of all starting.'),
    button('Send a 40-alert flood', 'flood', async () => {
      const r = await post('/api/flood?n=40');
      tour.flooded = true; tour.floodQueued = false; save();
      return `Sent ${r.sent} alerts; ${r.duplicates} were duplicates.`;
    }, ctx),
    queued.length ? [el('ol.mini-gate', queued.slice(0, 3).map((q) => el('li', el('strong', q.title), gateReason(q)))),
      el('p', el('a', { href: '#/gate/demo-flood' }, `See all ${queued.length} at the Gate`))] : null];
}

function kv(obj) {
  const rows = Object.entries(obj || {}).filter(([, v]) => v === null || typeof v !== 'object');
  return el('dl.stats', rows.map(([k, v]) => [el('dt', words(k)), el('dd.mono', v == null ? 'not recorded' : String(v))]));
}

function grid(rows) {
  if (!rows?.length) return empty('Nothing recorded.');
  const cols = Object.keys(rows[0]);
  return el('div.table-wrap', el('table', el('thead', el('tr', cols.map((c) => el('th', { scope: 'col' }, words(c))))),
    el('tbody', rows.map((r) => el('tr', cols.map((c) => el('td.mono', String(r[c] ?? ''))))))));
}

function labRows(label, res) {
  if (!res) return null;
  const t = res.totals || {};
  return {
    run: label, model: res.meta?.model ?? 'unknown', passed: `${t.passed ?? '?'} of ${t.runs ?? '?'}`,
    pass_at_1: t.pass_at_1 ?? '', confidently_wrong: t.confidently_wrong ?? '', date: res.meta?.date_utc ?? '',
  };
}

function proofPanel() {
  if (!proof) return null;
  const s = proof.scripted || {};
  return el('div.proof',
    el('h4', 'Lab passes: scripted demo model'),
    el('p.label-scripted', 'Scripted demo model: these runs prove the plumbing (tools, ledger, recovery), not model quality.'),
    grid([labRows('direct', s.direct), labRows('wire', s.wire)].filter(Boolean)),
    el('h4', 'Lab passes: real model'),
    proof.real ? grid([labRows('real', proof.real)]) : empty('No real-model lab run is recorded in this build.'),
    el('h4', 'Chaos: worker killed mid-post'), grid(proof.chaos),
    el('h4', 'Soak'), proof.soak ? kv(proof.soak) : empty('No soak run is recorded.'));
}

export function render(data, ctx) {
  const proofBtn = button(proof ? 'Read it again' : 'Show the proof', 'proof', async () => {
    proof = await get('/api/lab/results');
    return 'Loaded from the result files in the repository.';
  }, ctx);
  return [timeRule([], serverNow(), { label: 'the tour' }), el('section.screen', { 'aria-labelledby': 'h-tour' },
    el('h2', { id: 'h-tour' }, 'The Tour'),
    el('p.lede', `Five steps with live data. Mode: ${serverInfo()?.mode_label || 'unknown'}.`),
    el('ol.steps',
      step(1, tour.replayed, 'Replay a lab incident', replayStep(data, ctx)),
      step(2, tour.opened, 'Open the entry and read the report',
        [el('p', 'Read the summary, then what was ruled out, struck through right beneath it.'),
          tour.incidentId ? el('a.button', { href: `#/entry/${tour.incidentId}` }, `Open entry #${tour.incidentId}`) : el('p.empty', 'Replay an incident first (step 1).')]),
      step(3, tour.effectSettled, 'Lose a Slack response', effectStep(data, ctx)),
      step(4, tour.floodQueued, 'Send a 40-alert flood', floodStep(data, ctx)),
      step(5, Boolean(proof), 'Proof', [el('p', 'Results recorded by the lab, the chaos kill test and the soak run.'), proofBtn, proofPanel()])))];
}
