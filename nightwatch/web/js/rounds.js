// ROUNDS: one line per parallel investigator. Tool calls are stops along the line, the branch
// ends in a seal (finished) or a frayed end (timed out / failed / cancelled). Hand-built SVG.
import { el, svg, words } from './dom.js';

const ENDED_WITHOUT_FINDING = new Set(['timeout', 'failed', 'cancelled']);

// Seal geometry at (x, y): strong solid, moderate half, weak outline, inconclusive dashed.
function sealAt(x, y, strength, r = 7) {
  const g = svg('g', { class: `seal-mark s-${strength || 'inconclusive'}` });
  if (strength === 'moderate') {
    g.append(svg('circle', { cx: x, cy: y, r, class: 'hollow' }),
      svg('path', { d: `M${x} ${y - r} A${r} ${r} 0 0 0 ${x} ${y + r} Z`, class: 'solid' }));
  } else {
    const cls = strength === 'strong' ? 'solid' : strength === 'weak' ? 'hollow' : 'hollow dashed';
    g.append(svg('circle', { cx: x, cy: y, r, class: cls }));
  }
  return g;
}

// Frayed end: three short strands opening away from the line.
function frayAt(x, y, dx, dy) {
  const [px, py] = [-dy, dx];   // perpendicular
  const d = [-1, 0, 1].map((k) => `M${x} ${y} L${x + dx * 12 + px * k * 6} ${y + dy * 12 + py * k * 6}`).join(' ');
  return svg('path', { d, class: 'fray' });
}

// A stop for one tool call: filled = ok, hollow = refused, "c" = cached, cross = error.
// Loop guard: soft = a small knot on the line, hard = a short bar across it.
function stopAt(x, y, call, dx, dy) {
  const g = svg('g', { class: 'stop' }, svg('title', { text: describeCall(call) }));
  if (call.loop_guard === 'hard') {
    g.append(svg('path', { d: `M${x - dy * 8} ${y - dx * 8} L${x + dy * 8} ${y + dx * 8}`, class: 'bar' }));
  } else if (call.loop_guard === 'soft') {
    g.append(svg('circle', { cx: x + dy * 5, cy: y - dx * 5, r: 4, class: 'knot' }));
  }
  if (call.is_error) g.append(svg('path', { d: `M${x - 3} ${y - 3} L${x + 3} ${y + 3} M${x + 3} ${y - 3} L${x - 3} ${y + 3}`, class: 'err' }));
  else if (call.cached) g.append(svg('circle', { cx: x, cy: y, r: 5, class: 'gap' }), svg('text', { x, y: y + 3.5, class: 'cached', text: 'c' }));
  else g.append(svg('circle', { cx: x, cy: y, r: 3.5, class: call.refused ? 'hollow paper' : 'solid' }));
  return g;
}

function describeCall(call) {
  const state = call.is_error ? 'error' : call.refused ? 'refused' : call.cached ? 'cached' : 'ok';
  return `${call.tool}: ${state}${call.loop_guard ? `, loop guard ${call.loop_guard}` : ''}`;
}

function endWords(f) {
  if (f.status === 'timeout') return ['timed out:', 'no finding, stub recorded'];
  if (ENDED_WITHOUT_FINDING.has(f.status)) return [`${words(f.status)}:`, 'no finding, stub recorded'];
  if (f.status === 'running') return ['still out', ''];
  const strength = f.strength || 'inconclusive';
  return [words(strength), f.status === 'succeeded' ? 'sealed' : f.status === strength ? '' : words(f.status)];
}

// Full timeline for the Entry screen. `vertical` swaps the axes for narrow screens: each
// investigator becomes a column read top to bottom.
export function rounds(findings, { vertical = false } = {}) {
  if (!findings.length) return el('p.empty', 'No investigator has gone out on this incident yet.');
  const LEN = vertical ? 300 : 420;
  const laneGap = vertical ? 118 : 44;
  const start = vertical ? 46 : 190;
  const width = vertical ? Math.max(findings.length * laneGap + 10, 330) : 860;
  const height = vertical ? start + LEN + 80 : findings.length * laneGap + 16;
  const at = (t, lane) => (vertical ? [lane * laneGap + laneGap / 2 + 5, start + t] : [start + t, lane * laneGap + 26]);
  const [dx, dy] = vertical ? [0, 1] : [1, 0];

  const pic = svg('svg', { viewBox: `0 0 ${width} ${height}`, class: `rounds${vertical ? ' vertical' : ''}`, role: 'img',
    'aria-label': `${findings.length} investigators` });
  findings.forEach((f, lane) => {
    const calls = f.tool_history || [];
    const running = f.status === 'running';
    const endT = running ? (LEN * (calls.length + 1)) / (calls.length + 2) : LEN;
    const [x0, y0] = at(0, lane);
    const [x1, y1] = at(endT, lane);
    const g = svg('g', { class: `lane st-${f.status}` });
    // Label: role (and wave when it is a follow-up wave).
    const label = `${words(f.role)}${f.wave ? ` (wave ${f.wave + 1})` : ''}`;
    g.append(vertical
      ? svg('text', { x: x0, y: 18, class: 'lane-label mid', text: label.length > 17 ? `${label.slice(0, 16)}.` : label })
      : svg('text', { x: start - 12, y: y0 + 4, class: 'lane-label end', text: label }));
    g.append(svg('path', { d: `M${x0} ${y0} L${x1} ${y1}`, class: running ? 'track running' : 'track' }));
    calls.forEach((call, i) => {
      const [x, y] = at((endT * (i + 1)) / (calls.length + (running ? 1 : 1.4)), lane);
      g.append(stopAt(x, y, call, dx, dy));
    });
    if (ENDED_WITHOUT_FINDING.has(f.status)) g.append(frayAt(x1, y1, dx, dy));
    else if (!running) g.append(sealAt(x1, y1, f.strength));
    else g.append(svg('circle', { cx: x1, cy: y1, r: 3, class: 'tip' }));
    const [w1, w2] = endWords(f);
    if (vertical) {
      // Narrow columns: one short line per phrase ("no finding," / "stub recorded").
      [w1, ...w2.split(/(?<=,) /)].forEach((line, i) => g.append(svg('text', { x: x1, y: y1 + 28 + i * 14, class: 'end-word mid', text: line })));
    } else {
      g.append(svg('text', { x: x1 + 18, y: y1 + 4, class: 'end-word', text: `${w1} ${w2}`.trim() }));
    }
    pic.append(g);
  });
  // A text twin of the picture for screen readers and for reading without colour.
  const twin = el('ul.sr', findings.map((f) => el('li',
    `${words(f.role)}: ${(f.tool_history || []).map(describeCall).join('; ') || 'no tool calls'}; ${endWords(f).join(' ')}`)));
  return el('div.rounds-wrap', pic, twin);
}

// Mini rounds for a Watch entry: one short line per investigator ending in its seal or fray.
export function miniRounds(compact) {
  if (!compact?.length) return null;
  const h = compact.length * 14 + 4;
  const pic = svg('svg', { viewBox: `0 0 120 ${h}`, class: 'rounds mini', role: 'img',
    'aria-label': compact.map((f) => `${words(f.role)} ${words(f.status)}${f.strength ? ` ${f.strength}` : ''}`).join(', ') });
  compact.forEach((f, i) => {
    const y = i * 14 + 9;
    const done = !ENDED_WITHOUT_FINDING.has(f.status) && f.status !== 'running';
    pic.append(svg('path', { d: `M2 ${y} L${f.status === 'running' ? 70 : 100} ${y}`, class: f.status === 'running' ? 'track running' : 'track' }));
    if (done) pic.append(sealAt(108, y, f.strength, 5));
    else if (f.status !== 'running') pic.append(frayAt(100, y, 1, 0));
  });
  return pic;
}
