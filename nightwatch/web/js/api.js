// The only module that talks to the server. Keeps the API key, the server clock and the
// "how old is this data" bookkeeping that drives the stale-data notice.

// API key handling: the key lives in this module's memory and in sessionStorage, which the
// browser clears when the tab closes. It is sent only as an X-API-Key header, never put in a
// URL, and never written to long-lived storage (no persistent web storage, no cookies).
const KEY_SLOT = 'nightwatch.session-key';
let apiKey = sessionStorage.getItem(KEY_SLOT) || '';

export function setKey(value) {
  apiKey = (value || '').trim();
  if (apiKey) sessionStorage.setItem(KEY_SLOT, apiKey);
  else sessionStorage.removeItem(KEY_SLOT);
}
export const hasKey = () => Boolean(apiKey);

export class ApiError extends Error {
  constructor(status, detail) {
    super(detail || `server answered ${status}`);
    this.status = status;
  }
}

// Listeners for "a read failed / succeeded", so main.js can show the stale notice and the key prompt.
const listeners = { fail: [], ok: [], auth: [] };
export const on = (kind, fn) => listeners[kind].push(fn);
const emit = (kind, arg) => listeners[kind].forEach((fn) => fn(arg));

let lastOkAt = 0;          // performance.now() of the last successful read
export const lastOkAge = () => (lastOkAt ? (performance.now() - lastOkAt) / 1000 : null);

export async function request(method, path, body) {
  const headers = { Accept: 'application/json' };
  if (apiKey) headers['X-API-Key'] = apiKey;
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  let response;
  try {
    response = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
  } catch (err) {
    if (method === 'GET') emit('fail', err);
    throw new ApiError(0, 'the server could not be reached');
  }
  if (response.status === 401) emit('auth');
  if (!response.ok) {
    let detail = '';
    try {
      const data = await response.json();
      detail = typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail);
    } catch { /* body was not JSON */ }
    const error = new ApiError(response.status, detail);
    if (method === 'GET') emit('fail', error);
    throw error;
  }
  const data = await response.json();
  if (method === 'GET') { lastOkAt = performance.now(); emit('ok'); }
  return data;
}

export const get = (path) => request('GET', path);
export const post = (path, body) => request('POST', path, body ?? {});
export const del = (path) => request('DELETE', path);

// ---------------------------------------------------------------------------------------- server clock
// Liveness (lantern age, retry countdowns) is computed against the SERVER's clock: we keep the last
// /api/server-time answer and advance it by the browser's monotonic clock since it arrived.
let server = null;
let serverAt = 0;

export async function syncServer() {
  server = await get('/api/server-time');
  serverAt = performance.now();
  return server;
}
export const serverInfo = () => server;
export function serverNow() {
  if (!server) return NaN;
  return Date.parse(server.now) + (performance.now() - serverAt);
}
