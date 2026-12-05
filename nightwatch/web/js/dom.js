// DOM helpers, time formatting and the safe markdown renderer.
// Every string that reaches the page goes through textContent (via el/txt) or setAttribute.
// Nothing here parses HTML, so model-written text can never become markup.

const SVG_NS = 'http://www.w3.org/2000/svg';

// el('p.note', {title: 'x'}, 'text', childNode, [more]) -> element.
// Strings become text nodes; null/false children are skipped.
export function el(spec, attrs, ...kids) {
  const [tag, ...classes] = spec.split('.');
  const node = document.createElement(tag || 'div');
  if (classes.length) node.className = classes.join(' ');
  applyAttrs(node, attrs);
  append(node, kids);
  return node;
}

// Same as el() but in the SVG namespace (used by marks.js and rounds.js).
export function svg(tag, attrs, ...kids) {
  const node = document.createElementNS(SVG_NS, tag);
  applyAttrs(node, attrs);
  append(node, kids);
  return node;
}

function applyAttrs(node, attrs) {
  if (!attrs || attrs instanceof Node || typeof attrs !== 'object' || Array.isArray(attrs)) {
    if (attrs != null) append(node, [attrs]);
    return;
  }
  for (const [key, value] of Object.entries(attrs)) {
    if (value == null || value === false) continue;
    if (key.startsWith('on') && typeof value === 'function') node.addEventListener(key.slice(2), value);
    else if (key === 'text') node.textContent = String(value);
    else node.setAttribute(key, value === true ? '' : String(value));
  }
}

function append(node, kids) {
  for (const kid of kids.flat(Infinity)) {
    if (kid == null || kid === false) continue;
    node.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
}

// --------------------------------------------------------------------------------------------- time
// All times shown are server timestamps (ISO-8601 UTC) rendered in the reader's local clock.
export const ms = (iso) => (iso ? Date.parse(iso) : NaN);

export function clock(iso) {
  const t = ms(iso);
  if (Number.isNaN(t)) return '--:--:--';
  return new Date(t).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
}

export function stamp(iso) {
  const t = ms(iso);
  if (Number.isNaN(t)) return 'unknown time';
  const d = new Date(t);
  return `${d.toLocaleDateString([], { month: 'short', day: 'numeric' })} ${clock(iso)}`;
}

// "42 s", "7 min", "3 h" - for ages and countdowns.
export function span(seconds) {
  const s = Math.max(0, Math.round(seconds));
  if (s < 90) return `${s} s`;
  if (s < 5400) return `${Math.round(s / 60)} min`;
  return `${Math.round(s / 3600)} h`;
}

// Stored codes are shown as words: "not_started" -> "not started". Never reworded beyond that.
export const words = (code) => String(code ?? 'unknown').replace(/_/g, ' ');

// Logbook-voice placeholder for empty lists.
export const empty = (text) => el('p.empty', text);

// Run one operator action: disable the button, say what the server answered in `out` (an
// aria-live element), and hand the message to `keep` so it survives the next re-render.
export async function act(button, out, work, keep = () => {}) {
  button.disabled = true;
  out.textContent = 'Asking the server...';
  let said;
  try {
    said = (await work()) || 'Recorded.';
  } catch (err) {
    said = `The server refused: ${err.message}`;
  } finally {
    button.disabled = false;
  }
  out.textContent = said;
  keep(said);
  return said;
}

// --------------------------------------------------------------------------------------------- markdown
// A small renderer for the subset the report writer emits: #-headings, paragraphs, "-"/"1." lists,
// **bold** and `code`. HTML is never interpreted: every piece becomes a text node.
export function markdown(source) {
  const root = el('div.md');
  let list = null;
  let para = [];
  const flush = () => {
    if (para.length) root.append(el('p', inline(para.join(' '))));
    para = [];
  };
  for (const raw of String(source ?? '').split('\n')) {
    const line = raw.trimEnd();
    const heading = /^(#{1,4})\s+(.*)$/.exec(line);
    const bullet = /^\s*(?:[-*]|\d+\.)\s+(.*)$/.exec(line);
    if (!line.trim()) { flush(); list = null; continue; }
    if (heading) {
      flush(); list = null;
      // Report headings sit one level below the page's own h2 sections.
      root.append(el(`h${Math.min(6, heading[1].length + 2)}`, inline(heading[2])));
    } else if (bullet && !raw.startsWith('   ')) {
      flush();
      if (!list) { list = el(/^\s*\d/.test(line) ? 'ol' : 'ul'); root.append(list); }
      list.append(el('li', inline(bullet[1])));
    } else if (list && /^\s{2,}/.test(raw)) {
      // Indented continuation ("   - reasoning") belongs to the previous item.
      list.lastElementChild?.append(el('div.md-sub', inline(line.replace(/^\s*[-*]\s*/, ''))));
    } else {
      list = null;
      para.push(line.trim());
    }
  }
  flush();
  return root;
}

function inline(text) {
  // Split on **bold** and `code`; everything else stays plain text.
  return text.split(/(\*\*[^*]+\*\*|`[^`]+`)/).filter(Boolean).map((part) => {
    if (part.startsWith('**') && part.endsWith('**')) return el('strong', part.slice(2, -2));
    if (part.startsWith('`') && part.endsWith('`')) return el('code', part.slice(1, -1));
    return part;
  });
}
