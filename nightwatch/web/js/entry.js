// THE ENTRY: one incident. Lantern and stored state, the rounds, the report with Ruled out,
// evidence that expands to the cited record, this incident's effects, and the run journal.
import { get, post, serverInfo, serverNow } from './api.js';
import { el, ms, stamp, clock, words, markdown, act, empty } from './dom.js';
import { lantern, lanternState, strip, timeRule, gateReason, seal } from './marks.js';
import { rounds } from './rounds.js';

export const title = 'Incident';
export const interval = 3;

// Per-incident cache: the journal is fetched incrementally (events_after) and kept here.
let cache = { id: null, events: [], lastId: 0, records: new Map(), open: new Set(), journalOpen: false, said: '' };

export async function load(id) {
  if (cache.id !== id) cache = { id, events: [], lastId: 0, records: new Map(), open: new Set(), journalOpen: false, said: '' };
  const data = await get(`/api/incidents/${encodeURIComponent(id)}?events_after=${cache.lastId}`);
  for (const ev of data.events || []) {
    if (ev.id > cache.lastId) { cache.events.push(ev); cache.lastId = ev.id; }
  }
  return data;
}

// "Nothing conclusively ruled out." is a sentence about the list, not an item that was ruled out,
// so it is shown plainly instead of struck through.
const isNothing = (text) => /^nothing\b.*ruled out/i.test(String(text).trim());

function stateBlock(inc, run, ctx) {
  const info = serverInfo();
  const out = el('p.said', { 'aria-live': 'polite' }, cache.said);
  const keep = (s) => { cache.said = s; };
  const send = (kind) => (e) => act(e.currentTarget, out, async () => {
    const note = document.getElementById('fb-note')?.value.trim();
    const r = await post(`/api/incidents/${inc.id}/feedback`, note ? { kind, note } : { kind });
    ctx.reload();
    return r.recorded ? `Recorded: ${words(kind)}.` : `Already recorded earlier: ${words(kind)} (one answer per person).`;
  }, keep);
  const cont = (e) => act(e.currentTarget, out, async () => {
    const r = await post(`/api/incidents/${inc.id}/continue`);
    ctx.reload();
    return `Continuation ${r.continuation_no} started.`;
  }, keep);
  return el('div.state-block',
    lantern(lanternState(run, cache.events, info, serverNow()), info),
    el('div.state-words',
      el('p.status-line', 'State: ', el('strong', words(inc.status)), run?.kind === 'continuation' ? ' (continuation run)' : ''),
      inc.status === 'unfinished'
        ? el('p.stopped', el('strong', `Stopped: ${inc.unfinished_reason ?? 'reason not stored'}`),
          ` / continued ${inc.continuation_count ?? 0} time${inc.continuation_count === 1 ? '' : 's'}`)
        : null,
      run?.stop_reason ? el('p.mono', `run stop reason: ${run.stop_reason}`) : null,
      inc.status === 'queued' ? gateReason(inc) : null,
      el('div.actions',
        el('button', { type: 'button', 'data-key': 'continue', onclick: cont }, 'Continue'),
        el('button', { type: 'button', 'data-key': 'wrong', onclick: send('wrong_root_cause') }, 'Wrong root cause'),
        el('button', { type: 'button', 'data-key': 'ack', onclick: send('acknowledge') }, 'Acknowledge'),
        // The note field is one persistent node, so typing survives the 3 s refresh.
        el('label.note', 'Note (optional) ', cache.note ||= el('input', { id: 'fb-note', 'data-key': 'fb-note', maxlength: 2000, autocomplete: 'off' }))),
      out));
}

function reportBlock(data) {
  const inc = data.incident;
  const rep = data.report;
  if (!rep) {
    const why = inc.status === 'unfinished' ? 'No report was written before the run stopped.'
      : ['queued', 'new', 'dispatched', 'running'].includes(inc.status) ? 'The investigation is in progress.'
      : 'No report is stored for this incident.';
    return el('section.report', el('h3', 'Report'), empty(why));
  }
  const untrusted = (rep.security_notes || []).length > 0;
  const ruled = rep.ruled_out || [];
  return el('section.report', { 'aria-labelledby': 'h-report' },
    el('h3', { id: 'h-report' }, 'Report', rep.partial ? el('span.tag', 'partial') : null),
    untrusted ? el('p.untrusted', 'Some tool output looked like instructions and was treated as untrusted: ',
      el('ul', rep.security_notes.map((n) => el('li', n)))) : null,
    el('p.summary', rep.summary || inc.summary || 'No summary was stored.'),
    el('p.confidence', 'Confidence: ', el('strong', data.confidence || rep.confidence || 'unknown'),
      (rep.confidence_reasons || []).length ? ` (${rep.confidence_reasons.join('; ')})` : ''),
    el('h4', 'Ruled out'),
    ruled.length ? el('ul.ruled-out', ruled.map((r) => (isNothing(r) ? el('li.plain', r) : el('li', el('s', r)))))
      : empty('Nothing was listed as ruled out.'),
    (rep.not_checked || []).length ? [el('h4', 'Not checked'),
      el('ul.not-checked', rep.not_checked.map((n) => el('li', el('span.mono', n.agent_id || words(n.role)), `: ${n.reason || words(n.status)}`)))] : null,
    data.report_markdown ? el('details.full-report', el('summary', 'The full written report'), markdown(data.report_markdown)) : null);
}

function evidenceBlock(data) {
  const ev = data.report?.evidence || [];
  // Record ids the output rail flagged (tool.injection_suspected journal events).
  const flagged = new Set(cache.events.filter((e) => e.kind === 'tool.injection_suspected').map((e) => e.payload?.record_id).filter(Boolean));
  if (!ev.length) return el('section.evidence', el('h3', 'Evidence'), empty('No evidence has been cited yet.'));
  return el('section.evidence', el('h3', 'Evidence'),
    el('ul.evidence-list', ev.map((item) => el('li',
      el('p', el('span.mono', item.agent_id || words(item.role)), ' ', seal(item.strength), ' ', item.summary || ''),
      el('p.citations', (item.citations || []).map((cid) => citation(data.incident.id, cid, flagged.has(cid))))))));
}

function citation(incidentId, cid, flagged) {
  const key = String(cid);
  const box = el('span.citation');
  const body = el('div.record');
  const btn = el('button.cite', { type: 'button', 'aria-expanded': String(cache.open.has(key)), 'data-key': `cite-${key}` }, key);
  const fill = () => {
    const rec = cache.records.get(key);
    body.replaceChildren();
    if (!cache.open.has(key)) return;
    if (!rec) body.append(el('p.empty', 'Fetching the record...'));
    else if (rec.missing) body.append(el('p.empty', 'No stored tool output carries this record.'));
    else body.append(el('p.mono', rec.source || 'source unknown', flagged ? el('span.tag', 'treated as untrusted') : null), el('pre', rec.excerpt));
  };
  btn.addEventListener('click', async () => {
    cache.open.has(key) ? cache.open.delete(key) : cache.open.add(key);
    btn.setAttribute('aria-expanded', String(cache.open.has(key)));
    fill();
    if (cache.open.has(key) && !cache.records.has(key)) {
      try { cache.records.set(key, await get(`/api/incidents/${incidentId}/records/${encodeURIComponent(key)}`)); }
      catch (err) { if (err.status === 404) cache.records.set(key, { missing: true }); }
      fill();
    }
  });
  fill();
  box.append(btn);
  if (flagged) box.append(el('span.tag', 'treated as untrusted'));
  box.append(body);
  return box;
}

function journal() {
  const box = el('details.journal', cache.journalOpen ? { open: true } : null,
    el('summary', `Journal (${cache.events.length} events)`),
    cache.events.length ? el('ol.events', cache.events.slice(-300).reverse().map((e) => el('li',
      el('time.mono', clock(e.ts)), ' ', el('strong.mono', e.kind), ' ',
      el('span.payload', JSON.stringify(e.payload ?? {}).slice(0, 240))))) : empty('Nothing written in the journal yet.'));
  box.addEventListener('toggle', () => { cache.journalOpen = box.open; });
  return box;
}

export function render(data, ctx) {
  const inc = data.incident;
  const now = serverNow();
  const narrow = window.matchMedia('(max-width: 640px)').matches;
  const effects = [...(data.effects || [])].sort((a, b) => Number(b.outcome === 'unknown' || b.needs_human) - Number(a.outcome === 'unknown' || a.needs_human));
  const alarming = effects.filter((e) => e.outcome === 'unknown' || e.needs_human);
  const rule = timeRule(cache.events.map((e) => ({ t: ms(e.ts), weight: e.kind.startsWith('effect') ? 3 : 1, label: e.kind })), now,
    { label: 'this incident', minSpan: 300e3 });
  return [rule, el('section.screen.entry-screen', { 'aria-labelledby': 'h-entry' },
    el('p.back', el('a', { href: '#/watch' }, 'Back to Incidents')),
    el('h2', { id: 'h-entry' }, 'Incident'),
    el('p.lede', 'Details for this incident.'),
    el('h3', inc.title || `Incident ${inc.id}`),
    el('p.meta.mono', `#${inc.id} / ${inc.service || 'service unknown'} / ${inc.severity || 'severity unknown'} / opened ${stamp(inc.opened_at)} / ${inc.alert_count} alert(s)`),
    alarming.length ? el('div.alarm', el('h3', 'Needs attention first'), alarming.map((e) => strip(e, { full: true, now }))) : null,
    stateBlock(inc, data.run, ctx),
    el('section.rounds-section', el('h3', 'Rounds'), rounds(data.findings || [], { vertical: narrow })),
    reportBlock(data),
    evidenceBlock(data),
    el('section.effects', el('h3', 'Effects'),
      effects.length ? effects.filter((e) => !alarming.includes(e)).map((e) => strip(e, { full: true, now }))
        : empty('No actions for this incident.')),
    journal())];
}
