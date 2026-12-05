// The logbook's marks: lantern, seals, the three-pin ledger strip, the time rule and the gate reason.
// Every state gets a shape AND a word, so the page still reads with all colour removed.
import { el, svg, ms, span, words, clock } from './dom.js';

// ------------------------------------------------------------------------------------------ shapes
// One 14x14 glyph per state word. Classes (.m-ink, .m-amber, .m-brick, .m-slate) only tint; the
// geometry alone tells the states apart.
const GLYPHS = {
  // permission: squares
  pending: () => [svg('rect', { x: 2, y: 2, width: 10, height: 10, class: 'hollow' })],
  authorized: () => [svg('rect', { x: 2, y: 2, width: 10, height: 10, class: 'solid' })],
  expired: () => [svg('rect', { x: 2, y: 2, width: 10, height: 10, class: 'hollow' }), svg('path', { d: 'M2 12 L12 2' })],
  revoked: () => [svg('rect', { x: 2, y: 2, width: 10, height: 10, class: 'hollow m-brick' }), svg('path', { d: 'M4 4 L10 10 M10 4 L4 10', class: 'm-brick' })],
  // dispatch: triangles filling up
  not_started: () => [svg('path', { d: 'M3 2 L12 7 L3 12 Z', class: 'hollow dotted' })],
  started: () => [svg('path', { d: 'M3 2 L12 7 L3 12 Z', class: 'hollow' }), svg('path', { d: 'M3 2 L7.5 4.5 L7.5 9.5 L3 12 Z', class: 'solid' })],
  completed: () => [svg('path', { d: 'M3 2 L12 7 L3 12 Z', class: 'solid' })],
  // outcome: seals. accepted is an open ring with a centre dot ("received, not confirmed"), never the
  // solid seal of succeeded. unknown is a smudged blank seal in slate.
  unobserved: () => [svg('circle', { cx: 7, cy: 7, r: 5, class: 'hollow dotted' })],
  accepted: () => [svg('circle', { cx: 7, cy: 7, r: 5, class: 'hollow' }), svg('circle', { cx: 7, cy: 7, r: 1.5, class: 'solid' })],
  succeeded: () => [svg('circle', { cx: 7, cy: 7, r: 5.5, class: 'solid' }), svg('path', { d: 'M4.5 7 L6.5 9 L9.5 5', class: 'on-solid' })],
  rejected: () => [svg('path', { d: 'M3 3 L11 11 M11 3 L3 11', class: 'm-brick thick' })],
  unknown: () => [svg('circle', { cx: 7, cy: 7, r: 5.5, class: 'smudge m-slate' })],
  // finding strength seals
  strong: () => [svg('circle', { cx: 7, cy: 7, r: 5, class: 'solid' })],
  moderate: () => [svg('circle', { cx: 7, cy: 7, r: 5, class: 'hollow' }), svg('path', { d: 'M7 2 A5 5 0 0 0 7 12 Z', class: 'solid' })],
  weak: () => [svg('circle', { cx: 7, cy: 7, r: 5, class: 'hollow' })],
  inconclusive: () => [svg('circle', { cx: 7, cy: 7, r: 5, class: 'hollow dashed' })],
  // branch ends and tool stops (the rounds line uses the same glyphs in its legend)
  timeout: () => [svg('path', { d: 'M1 7 H7 M7 7 L12 3 M7 7 L12 7 M7 7 L12 11' })],
  ok: () => [svg('path', { d: 'M1 7 H13' }), svg('circle', { cx: 7, cy: 7, r: 2.5, class: 'solid' })],
  refused: () => [svg('path', { d: 'M1 7 H13' }), svg('circle', { cx: 7, cy: 7, r: 2.5, class: 'hollow paper' })],
  cached: () => [svg('path', { d: 'M1 7 H13' }), svg('text', { x: 7, y: 6, class: 'glyph-text', text: 'c' })],
  error: () => [svg('path', { d: 'M1 7 H13' }), svg('path', { d: 'M5 5 L9 9 M9 5 L5 9', class: 'm-brick' })],
  soft: () => [svg('path', { d: 'M1 7 H5 C5 2, 10 2, 9 7 C8 11, 4 9, 7 7 H13' })],
  hard: () => [svg('path', { d: 'M1 7 H13' }), svg('path', { d: 'M7 2 V12', class: 'thick' })],
};

export function glyph(word, label) {
  const make = GLYPHS[word] || GLYPHS.unobserved;
  return svg('svg', { viewBox: '0 0 14 14', class: `glyph g-${word}`, role: 'img', 'aria-label': label || words(word) }, make());
}

// ------------------------------------------------------------------------------------------ lantern
// Lantern = run heartbeat. The state is read from stored facts (run status, heartbeat_at, journal
// events) against the SERVER clock; the browser never decides why a run stopped.
export function lanternState(run, events, info, now) {
  if (!run) return { state: 'unlit', word: 'not lit', note: 'no run has started' };
  const age = (now - ms(run.heartbeat_at || run.started_at)) / 1000;
  const kinds = new Set((events || []).filter((e) => e.run_id == null || e.run_id === run.id).map((e) => e.kind));
  const beat = Number.isFinite(age) ? `last beat ${span(age)} ago` : 'last beat unknown';
  if (run.status === 'failed' || kinds.has('liveness.gave_up')) {
    return { state: 'out', word: 'out', note: run.stop_reason ? `stopped: ${run.stop_reason}` : 'stopped beating', beat };
  }
  if (run.status === 'completed') return { state: 'rested', word: 'rested', note: 'the watch on this run is over', beat };
  const cancelling = kinds.has('liveness.stall_detected');
  if (info && age > info.sweep_dead_after_s) return { state: 'out', word: 'out', note: 'stopped beating', beat, cancelling };
  if (info && age > 2 * info.heartbeat_s) return { state: 'late', word: 'late', note: 'beat is late', beat, cancelling };
  return { state: 'burning', word: 'burning', note: 'heart beating', beat, cancelling };
}

export function lantern(ls, info, small = false) {
  const flame = 'M20 13 C26 21, 26 28, 20 32 C14 28, 14 21, 20 13 Z';
  const pic = svg('svg', { viewBox: '0 0 40 44', class: `lantern l-${ls.state}`, 'aria-hidden': 'true' },
    svg('path', { d: 'M14 6 H26 M20 2 V6', class: 'frame' }),
    svg('circle', { cx: 20, cy: 24, r: 16, class: ls.state === 'out' || ls.state === 'unlit' ? 'ring hollow-ring' : 'ring' }),
    ls.state === 'out' || ls.state === 'unlit' ? null : svg('path', { d: flame, class: 'flame' }));
  // The pulse period follows the server's heartbeat interval.
  if (info) pic.style.setProperty('--beat', `${info.heartbeat_s}s`);
  if (small) return el('span.lantern-small', { title: `${ls.word}: ${ls.note}` }, pic, el('span.sr', `lantern ${ls.word}`));
  return el('div.lantern-box', pic,
    el('div.lantern-words', el('strong', `Lantern ${ls.word}`), el('span', ls.note),
      ls.beat ? el('span.mono', ls.beat) : null,
      ls.cancelling ? el('span.caption', 'cancelling: the watchdog asked this run to stop') : null));
}

// ------------------------------------------------------------------------------------------ seal
export function seal(strength, status) {
  const word = strength || (status === 'succeeded' ? 'weak' : 'inconclusive');
  return el('span.seal', glyph(word, `${words(word)} finding`), el('span', words(word)));
}

// ------------------------------------------------------------------------------------------ ledger strip
export const UNKNOWN_SENTENCE = 'may or may not have landed; the system will look before it acts';

function pin(name, value) {
  return el(`span.pin.pin-${value || 'unknown'}`, el('span.pin-label', name), glyph(value || 'unknown'), el('span.pin-word', words(value)));
}

// Three pins (permission / dispatch / outcome) for one effect. `full` adds the delivery stamp,
// retry countdown, needs-human call to action and the stored error history.
export function strip(effect, { full = false, now = NaN } = {}) {
  const unknown = effect.outcome === 'unknown';
  const box = el(`div.strip${unknown ? '.is-unknown' : ''}${effect.needs_human ? '.needs-human' : ''}`,
    { role: 'group', 'aria-label': `${words(effect.kind)} effect: permission ${words(effect.permission)}, dispatch ${words(effect.dispatch)}, outcome ${words(effect.outcome)}` },
    el('span.strip-kind', words(effect.kind)),
    el('span.pins', pin('permission', effect.permission), pin('dispatch', effect.dispatch), pin('outcome', effect.outcome)));
  if (unknown) box.append(el('p.unknown-line', glyph('unknown'), `Unknown: ${UNKNOWN_SENTENCE}.`));
  if (!full) return box;
  box.append(deliveryStamp(effect.delivery_id));
  if (effect.outcome === 'rejected' && effect.due_at) {
    const left = (ms(effect.due_at) - now) / 1000;
    box.append(el('p.retry', left > 0 ? `Rejected; the next attempt is due in ${span(left)} (at ${clock(effect.due_at)}).`
      : `Rejected; the retry was due at ${clock(effect.due_at)} and has not been recorded yet.`));
  }
  if (effect.needs_human) {
    box.append(el('p.cta', 'A person must say whether this landed. ', el('a', { href: '#/ledger' }, 'Answer it in the Ledger')));
  }
  const history = (effect.errors || []).map((e) => `${e.where || 'step'}: ${e.message || e.class || 'error'}${e.class ? ` (${e.class})` : ''}`);
  if (effect.evidence?.reconciled) history.push(`lookup before acting: ${effect.evidence.reconciled}`);
  if (history.length) box.append(el('ul.history', history.map((h) => el('li.mono', h))));
  return box;
}

// Delivery id as a mono stamp. `short` shows the head of the id (full id in the tooltip and the copy).
export function deliveryStamp(id, short = false) {
  const copy = el('button.link', { type: 'button', 'aria-label': `copy delivery id ${id}` }, 'copy');
  copy.addEventListener('click', async () => {
    try { await navigator.clipboard.writeText(id); copy.textContent = 'copied'; } catch { copy.textContent = 'select and copy'; }
  });
  const shown = short && id && id.length > 14 ? `${id.slice(0, 13)}...` : id;
  return el('span.stamp', el('code', { title: id }, shown || 'no delivery id'), id ? copy : null);
}

// ------------------------------------------------------------------------------------------ time rule
// The slim rule at the top of every screen: hour ticks plus one mark per entry at its real (server)
// timestamp. Mark height follows weight (severity), never colour.
const STEPS = [60, 300, 900, 1800, 3600, 10800, 21600, 43200, 86400].map((s) => s * 1000);

export function timeRule(items, now, { label = 'tonight', minSpan = 3600e3 } = {}) {
  const times = items.map((i) => i.t).filter(Number.isFinite);
  const end = Number.isFinite(now) ? now : Math.max(Date.now(), ...times);
  const start = Math.min(end - minSpan, ...times);
  const total = Math.max(1, end - start);
  const step = STEPS.find((s) => total / s <= 6) || STEPS[STEPS.length - 1];
  const rule = el('div.rule', { 'aria-hidden': 'true' });
  for (let t = Math.ceil(start / step) * step; t <= end; t += step) {
    rule.append(el('span.tick', { style: `left:${((t - start) / total) * 100}%` }, el('span.tick-label', clock(new Date(t).toISOString()).slice(0, 5))));
  }
  for (const item of items) {
    if (!Number.isFinite(item.t)) continue;
    rule.append(el(`span.mark.w${item.weight || 1}${item.kind ? `.k-${item.kind}` : ''}`, { style: `left:${((item.t - start) / total) * 100}%`, title: item.label || '' }));
  }
  rule.append(el('span.now', { style: 'left:100%' }));
  return el('div.rule-wrap', el('span.rule-caption', label), rule,
    el('p.sr', `Time rule for ${label}: ${times.length} entries.`));
}

export const SEVERITY_WEIGHT = { critical: 4, high: 3, medium: 2, low: 1, info: 1 };

// ------------------------------------------------------------------------------------------ gate reason
// Plain words for queue_reason. The server's reason_text is preferred when present.
const WAITS_FOR = {
  window_budget: 'a free start in the current rate window',
  at_capacity: 'a running investigation to finish',
  hour_budget: 'the hourly budget to reset',
  queue_ahead: 'the incidents ahead of it to start',
  start_failed: 'the next attempt after a failed start',
};

export function gateReason(item) {
  const code = item.queue_reason;
  const text = item.reason_text || (code ? `Waiting: ${words(code)}` : 'Waiting at the gate; the stored reason is missing');
  const pos = item.position ?? item.queue_position;
  return el('p.gate-reason', el('span.gate-word', 'At the gate'),
    pos ? el('span.mono', ` #${pos} in line. `) : ' ',
    text, WAITS_FOR[code] ? `. It waits for ${WAITS_FOR[code]}.` : '.');
}

// Fill the static legend in index.html: each <dt data-word> gets its glyph, each <dt data-lantern>
// a small lantern in that state.
export function drawLegend(root) {
  for (const dt of root.querySelectorAll('[data-word]')) dt.prepend(glyph(dt.dataset.word));
  for (const dt of root.querySelectorAll('[data-lantern]')) {
    dt.prepend(lantern({ state: dt.dataset.lantern, word: dt.dataset.lantern, note: '' }, null, true));
  }
}
