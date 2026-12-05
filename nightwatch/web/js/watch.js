// THE WATCH: the chronological log, newest first. One ruled entry per incident (and per suppressed
// alert, greyed, with the rule that caught it).
import { get, serverInfo, serverNow } from './api.js';
import { el, ms, clock, words, empty } from './dom.js';
import { lantern, lanternState, strip, timeRule, gateReason, SEVERITY_WEIGHT } from './marks.js';
import { miniRounds } from './rounds.js';

// Filter groups -> stored incident statuses. The entry itself always shows the stored status word.
const GROUPS = {
  investigating: ['new', 'dispatched', 'running'],
  queued: ['queued'],
  done: ['investigated', 'merged', 'abandoned'],
  unfinished: ['unfinished'],
  suppressed: [],
};
const shown = new Set(Object.keys(GROUPS));

export const title = 'The Watch';
export const interval = 10;

export async function load() {
  const [incidents, suppressed] = await Promise.all([get('/api/incidents?limit=150'), get('/api/suppressed?limit=100')]);
  return { incidents, suppressed };
}

function groupOf(status) {
  return Object.keys(GROUPS).find((g) => GROUPS[g].includes(status)) || 'investigating';
}

// The one line under the title: root cause when there is one, otherwise the current state.
function stateLine(inc) {
  switch (inc.status) {
    case 'investigated':
      return el('p.line', inc.summary ? el('span.cause', inc.summary) : 'Investigated; no summary was stored.',
        inc.confidence ? el('span.conf', ` (confidence: ${inc.confidence})`) : null);
    case 'queued':
      return gateReason(inc);
    case 'unfinished':
      return el('p.line.stopped', el('strong', `Stopped: ${inc.unfinished_reason ?? 'reason not stored'}`),
        ` Continued ${inc.continuation_count ?? 0} time${inc.continuation_count === 1 ? '' : 's'}.`);
    case 'merged':
      return el('p.line', 'Merged into another incident.');
    case 'abandoned':
      return el('p.line', 'Abandoned.');
    default: {
      const out = (inc.rounds || []).filter((r) => r.status === 'running').length;
      return el('p.line', `Investigating${inc.rounds?.length ? `: ${out} of ${inc.rounds.length} investigators still out` : ''}.`);
    }
  }
}

function incidentEntry(inc) {
  const info = serverInfo();
  const running = inc.run?.status === 'running';
  return el(`li.entry.sev-${inc.severity || 'unknown'}.g-${groupOf(inc.status)}`,
    el('div.margin', el('time.mono', { datetime: inc.opened_at }, clock(inc.opened_at)),
      el('span.mono.id', `#${inc.id}`)),
    el('div.body',
      el('h3.entry-title', running ? lantern(lanternState(inc.run, [], info, serverNow()), info, true) : null,
        el('a', { href: `#/entry/${inc.id}` }, inc.title || `Incident ${inc.id}`),
        el('span.status-word', words(inc.status))),
      el('p.meta.mono', [inc.service, inc.severity, `${inc.alert_count ?? 1} alert${inc.alert_count === 1 ? '' : 's'}`].filter(Boolean).join(' / ')),
      stateLine(inc),
      el('div.entry-marks', miniRounds(inc.rounds),
        (inc.effects || []).map((e) => strip(e)))));
}

function suppressedEntry(s) {
  return el('li.entry.suppressed.g-suppressed',
    el('div.margin', el('time.mono', { datetime: s.received_at }, clock(s.received_at)), el('span.mono.id', `alert ${s.alert_id}`)),
    el('div.body',
      el('h3.entry-title', el('span', s.title || 'untitled alert'), el('span.status-word', 'suppressed')),
      el('p.line', `Caught by ${s.rule || 'a rule'}${s.id != null ? ` #${s.id}` : ''}`, s.reason ? `: ${s.reason}` : ' (no reason recorded)',
        '. No investigation was started.')));
}

function filters(rerender) {
  return el('p.filters', { role: 'group', 'aria-label': 'Show entries' }, 'Show: ',
    Object.keys(GROUPS).map((g) => el('button.toggle', {
      type: 'button', 'aria-pressed': String(shown.has(g)),
      onclick: () => { shown.has(g) ? shown.delete(g) : shown.add(g); rerender(); },
    }, g)));
}

export function render(data, { rerender }) {
  const now = serverNow();
  const items = [
    ...data.incidents.map((i) => ({ t: ms(i.opened_at), group: groupOf(i.status), node: () => incidentEntry(i), inc: i })),
    ...data.suppressed.map((s) => ({ t: ms(s.received_at), group: 'suppressed', node: () => suppressedEntry(s) })),
  ].sort((a, b) => b.t - a.t);
  const visible = items.filter((i) => shown.has(i.group));
  const rule = timeRule(items.map((i) => ({ t: i.t, weight: SEVERITY_WEIGHT[i.inc?.severity] || 1, kind: i.group === 'suppressed' ? 'muted' : null, label: i.inc?.title })), now, { label: 'tonight' });
  let list;
  if (!items.length) list = empty('No entries yet tonight. The watch is quiet.');
  else if (!visible.length) list = empty('Nothing matches the chosen filters.');
  else list = el('ol.log', visible.map((i) => i.node()));
  return [rule, el('section.screen', { 'aria-labelledby': 'h-watch' },
    el('h2', { id: 'h-watch' }, 'The Watch'),
    el('p.lede', 'Every alert that reached the watch tonight, newest first.'),
    filters(rerender), list)];
}
