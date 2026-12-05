// THE GATE: who is waiting to be investigated and why, the start budgets as plain sentences,
// intake statistics, and the silences / maintenance windows that keep alerts out.
import { get, post, del, serverNow } from './api.js';
import { el, ms, stamp, span, words, act, empty } from './dom.js';
import { timeRule, gateReason, SEVERITY_WEIGHT } from './marks.js';

export const title = 'The Gate';
export const interval = 10;

// The demo flood runs in its own org so it never eats the real org's budget; the gate can show either.
const ORGS = { default: 'the main watch', 'demo-flood': 'the demo flood' };
let org = 'default';
let pendingDelete = null;
let said = '';

export async function load(param) {
  org = param && ORGS[param] ? param : 'default';
  const q = org === 'default' ? '' : `?org=${encodeURIComponent(org)}`;
  const [queue, stats, rules] = await Promise.all([get(`/api/queue${q}`), get('/api/intake/stats'), get('/api/silences')]);
  return { queue, stats, rules };
}

function budgetSentences(b) {
  if (!b) return empty('The budget could not be read.');
  const mins = Math.round((b.window_seconds || 0) / 60);
  return el('ul.budget',
    el('li', `${b.window_used} of ${b.window_limit} starts used in this ${mins}-minute window.`),
    el('li', `${b.concurrent_used} of ${b.concurrent_limit} investigations running at once.`),
    el('li', `${b.hour_used} of ${b.hour_limit} starts used in the last hour.`));
}

function queueList(queued) {
  if (!queued.length) return empty('Nobody is waiting at the gate.');
  return el('ol.log.gate-list', queued.map((q) => el(`li.entry.sev-${q.severity || 'unknown'}`,
    el('div.margin', el('time.mono', { datetime: q.queued_at }, stamp(q.queued_at)), el('span.mono.id', `#${q.incident_id}`)),
    el('div.body', el('h3.entry-title', el('a', { href: `#/entry/${q.incident_id}` }, q.title || `Incident ${q.incident_id}`),
      el('span.status-word', q.severity || 'severity unknown')), gateReason(q)))));
}

function statsBlock(s) {
  const n = (v) => (v == null ? 'not recorded' : String(v));
  const reasons = Object.entries(s.suppressed_by_reason || {});
  return el('dl.stats',
    el('dt', 'Alerts received (24 h)'), el('dd.mono', n(s.ingested)),
    el('dt', 'New incidents'), el('dd.mono', n(s.new_incidents)),
    el('dt', 'Merged into an open incident'), el('dd.mono', n(s.merged)),
    el('dt', 'Kept out by a rule'), el('dd.mono', reasons.length ? reasons.map(([k, v]) => `${k}: ${v}`).join(', ') : '0'),
    el('dt', 'Duplicates'), el('dd.mono', n(s.full_duplicates)));
}

function standing(rule, now) {
  if (now < ms(rule.starts_at)) return 'not yet in force';
  return now < ms(rule.ends_at) ? `in force, ${span((ms(rule.ends_at) - now) / 1000)} left` : 'ended';
}

function rulesTable(rules, ctx) {
  if (!rules.length) return empty('No silences or maintenance windows are set.');
  const now = serverNow();
  const out = el('p.said', { 'aria-live': 'polite' }, said);
  const rows = rules.map((r) => {
    const key = `${r.kind}:${r.id}`;
    const confirming = pendingDelete === key;
    const btn = el('button', { type: 'button', 'data-key': `del-${key}` }, confirming ? `Confirm: delete ${words(r.kind)} #${r.id}` : 'Delete');
    btn.addEventListener('click', (e) => {
      if (!confirming) { pendingDelete = key; ctx.rerender(); return; }
      pendingDelete = null;
      const path = r.kind === 'maintenance' ? `/api/maintenance/${r.id}` : `/api/silences/${r.id}`;
      act(e.currentTarget, out, async () => { await del(path); ctx.reload(); return `Deleted ${words(r.kind)} #${r.id}.`; }, (s) => { said = s; });
    });
    return el('tr', el('td', `${words(r.kind)} #${r.id}`), el('td.mono', JSON.stringify(r.matcher)),
      el('td.mono', `${stamp(r.starts_at)} to ${stamp(r.ends_at)}`), el('td', standing(r, now)),
      el('td', r.reason || 'no reason given'), el('td', btn));
  });
  return [el('div.table-wrap', el('table',
    el('thead', el('tr', ['Rule', 'Matches', 'Window', 'Standing', 'Reason', ''].map((h) => el('th', { scope: 'col' }, h)))),
    el('tbody', rows))), out];
}

// The create form is built once and reused, so typing survives the 10 s refresh.
let form = null;
function createForm(ctx) {
  if (form) return form;
  const out = el('p.said', { 'aria-live': 'polite' });
  const field = (label, input) => { input.dataset.key = `form-${input.name}`; return el('label', el('span', label), input); };
  const kind = el('select', { name: 'kind' }, el('option', { value: 'silence' }, 'silence'), el('option', { value: 'maintenance' }, 'maintenance window'));
  const service = el('input', { name: 'service', placeholder: 'checkout-api', autocomplete: 'off' });
  const pattern = el('input', { name: 'title', placeholder: 'optional title pattern', autocomplete: 'off' });
  const minutes = el('input', { name: 'minutes', type: 'number', min: 1, max: 10080, value: 60 });
  const reason = el('input', { name: 'reason', placeholder: 'why', autocomplete: 'off', required: true });
  const submit = el('button', { type: 'submit' }, 'Set it');
  form = el('form.rule-form', field('Kind', kind), field('Service', service), field('Title pattern', pattern),
    field('Minutes from now', minutes), field('Reason', reason), submit, out);
  form.addEventListener('submit', (e) => {
    e.preventDefault();
    const matcher = {};
    if (service.value.trim()) matcher.service = service.value.trim();
    if (pattern.value.trim()) matcher.title_regex = pattern.value.trim();
    if (!Object.keys(matcher).length) { out.textContent = 'Say what to match: a service, a title pattern, or both.'; return; }
    const start = Number.isFinite(serverNow()) ? serverNow() : Date.now();
    const body = { kind: kind.value, matcher, reason: reason.value.trim(), created_by: 'console',
      starts_at: new Date(start).toISOString(), ends_at: new Date(start + Number(minutes.value || 60) * 60e3).toISOString() };
    act(submit, out, async () => { const r = await post('/api/silences', body); ctx.reload(); return `Set ${words(r.kind)} #${r.id}.`; });
  });
  return form;
}

export function render(data, ctx) {
  const queued = data.queue.queued || [];
  const now = serverNow();
  const rule = timeRule(queued.map((q) => ({ t: ms(q.queued_at), weight: SEVERITY_WEIGHT[q.severity] || 1, label: q.title })), now, { label: 'the gate' });
  return [rule, el('section.screen', { 'aria-labelledby': 'h-gate' },
    el('h2', { id: 'h-gate' }, 'The Gate'),
    el('p.lede', 'Incidents wait here when starting another investigation would break a budget. Each one says why.'),
    el('p.filters', { role: 'group', 'aria-label': 'Which watch' }, 'Showing: ', Object.entries(ORGS).map(([k, label]) =>
      el('button.toggle.choice', { type: 'button', 'aria-pressed': String(org === k), onclick: () => { location.hash = k === 'default' ? '#/gate' : `#/gate/${k}`; } }, label))),
    el('h3', 'Budget'), budgetSentences(data.queue.budget),
    el('h3', `Waiting (${queued.length})`), queueList(queued),
    el('h3', 'Intake'), statsBlock(data.stats),
    el('h3', 'Silences and maintenance windows'), rulesTable(data.rules, ctx),
    el('h4', 'Set a new one'), createForm(ctx))];
}
