// THE LEDGER: every outward effect (Slack post, ticket comment), grouped by what it needs.
// Transitions are the server's EffectExecutor's to make; this page only asks and shows the answer.
import { get, post, serverNow } from './api.js';
import { el, ms, stamp, words, act, empty } from './dom.js';
import { strip, deliveryStamp, timeRule } from './marks.js';

export const title = 'The Ledger';
export const interval = 10;

const GROUPS = [
  ['needs_human', 'Needs a human', 'Nobody can tell from the systems whether these landed. A person must look and say so.'],
  ['pending_approval', 'Waiting for approval', 'Nothing is sent until someone authorizes it.'],
  ['in_flight', 'In flight', 'Sent or being sent; the outcome is not settled yet.'],
  ['done', 'Done', 'Settled: delivered, or finally rejected with no retry left.'],
];

// Operator drafts survive the refresh: which form is open, and the typed notes per delivery id.
let open = null;            // { id, action: 'landed' | 'not_landed' | 'authorize' | 'revoke' }
const notes = new Map();
const said = new Map();
let lastSaid = '';          // the last answer, shown at the top because its row may move to another group

// Effects in none of the four server groups (waiting to retry, revoked, authorized but not sent yet)
// are listed under "Everything else" so the ledger never hides a row.
const OTHER = ['other', 'Everything else', 'Waiting to retry, revoked, or authorized and not sent yet.'];

export async function load() {
  const lists = await Promise.all([...GROUPS.map(([state]) => state), 'all'].map((s) => get(`/api/effects?state=${s}&limit=200`)));
  const out = Object.fromEntries(GROUPS.map(([state], i) => [state, lists[i].effects || []]));
  const seen = new Set(Object.values(out).flat().map((e) => e.delivery_id));
  out.other = (lists[GROUPS.length].effects || []).filter((e) => !seen.has(e.delivery_id));
  return out;
}

const ACTIONS = {
  landed: { label: 'It landed', confirm: 'Confirm: it landed', needs: 'note',
    run: (id, text) => post(`/api/effects/${encodeURIComponent(id)}/resolve`, { landed: true, note: text }) },
  not_landed: { label: 'It did not land', confirm: 'Confirm: it did not land', needs: 'note',
    run: (id, text) => post(`/api/effects/${encodeURIComponent(id)}/resolve`, { landed: false, note: text }) },
  authorize: { label: 'Authorize', confirm: 'Confirm: send it', needs: null,
    run: (id) => post(`/api/effects/${encodeURIComponent(id)}/authorize`, { by: 'console' }) },
  revoke: { label: 'Revoke', confirm: 'Confirm: revoke', needs: 'reason',
    run: (id, text) => post(`/api/effects/${encodeURIComponent(id)}/revoke`, { reason: text }) },
};

// The action cell: buttons first; choosing one opens a small form that needs the typed note
// (or reason) and a second, explicit confirm click.
function actionCell(effect, names, ctx) {
  const id = effect.delivery_id;
  const out = el('p.said', { 'aria-live': 'polite' }, said.get(id) || '');
  if (!open || open.id !== id) {
    return el('td.act', names.map((name) => el('button', { type: 'button', 'data-key': `${name}-${id}`,
      onclick: () => { open = { id, action: name }; ctx.rerender(); } }, ACTIONS[name].label)), out);
  }
  const a = ACTIONS[open.action];
  const box = el('textarea', { rows: 2, 'data-key': `note-${id}`, 'aria-label': a.needs === 'reason' ? 'Reason' : 'What you checked' });
  box.value = notes.get(id) || '';
  box.addEventListener('input', () => notes.set(id, box.value));
  const confirm = el('button.confirm', { type: 'button', 'data-key': `confirm-${id}` }, a.confirm);
  confirm.addEventListener('click', () => {
    const text = box.value.trim();
    if (a.needs === 'note' && text.length < 5) { out.textContent = 'Write at least a few words on what you checked (5 characters or more).'; return; }
    if (a.needs === 'reason' && !text) { out.textContent = 'A reason is required to revoke.'; return; }
    act(confirm, out, async () => {
      const row = await a.run(id, text);
      open = null; notes.delete(id); ctx.reload();
      return `Recorded. Now: permission ${words(row.permission)}, outcome ${words(row.outcome)}.`;
    }, (s) => { said.set(id, s); lastSaid = `${id}: ${s}`; });
  });
  const cancel = el('button.link', { type: 'button', onclick: () => { open = null; ctx.rerender(); } }, 'Cancel');
  return el('td.act', a.needs ? el('label.stack', a.needs === 'reason' ? 'Reason (required)' : 'What you checked (required)', box) : null,
    confirm, cancel, out);
}

function table(state, effects, ctx) {
  const names = state === 'needs_human' ? ['landed', 'not_landed'] : state === 'pending_approval' ? ['authorize', 'revoke'] : [];
  const now = serverNow();
  return el('div.table-wrap', el('table.ledger',
    el('thead', el('tr', ['Incident', 'Effect', 'Delivery id', 'Tries', 'Last change', names.length ? 'Answer' : null]
      .filter((h) => h !== null).map((h) => el('th', { scope: 'col' }, h)))),
    el('tbody', effects.map((e) => el(`tr${e.outcome === 'unknown' ? '.row-unknown' : ''}`,
      el('td', el('a', { href: `#/entry/${e.incident_id}` }, `#${e.incident_id}`), ' ', e.incident_title || ''),
      el('td', strip(e, { now })),
      el('td.nowrap', deliveryStamp(e.delivery_id, true)),
      el('td.mono', `${e.attempts} sent / ${e.lookups} looked`),
      el('td.mono', stamp(e.updated_at)),
      names.length ? actionCell(e, names, ctx) : null)))));
}

export function render(data, ctx) {
  const all = Object.values(data).flat();
  const rule = timeRule(all.map((e) => ({ t: ms(e.updated_at), weight: e.outcome === 'unknown' ? 4 : 2, kind: e.outcome === 'unknown' ? 'unknown' : null, label: `${e.kind} ${e.outcome}` })),
    serverNow(), { label: 'the ledger' });
  return [rule, el('section.screen', { 'aria-labelledby': 'h-ledger' },
    el('h2', { id: 'h-ledger' }, 'The Ledger'),
    el('p.lede', 'Every message the watch owes the outside world. Each is sent at most once in effect, even across crashes.'),
    el('p.said', { 'aria-live': 'polite' }, lastSaid),
    [...GROUPS.slice(0, 3), OTHER, GROUPS[3]].map(([state, heading, lede]) => el(`section.group.grp-${state}`, { 'aria-labelledby': `h-${state}` },
      el('h3', { id: `h-${state}` }, `${heading} (${data[state].length})`), el('p.lede', lede),
      data[state].length ? table(state, data[state], ctx) : empty(state === 'needs_human'
        ? 'Nothing needs a human. Every effect is accounted for.' : 'None tonight.'))))];
}
