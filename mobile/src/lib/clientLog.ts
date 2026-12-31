/**
 * Error reporting from the app to the backend (POST /v1/client-log), where each entry is
 * written to the "client" logger and lands in Loki next to the server's own logs.
 *
 *   reportError(e, 'athleteStore.fetchAll')   // instead of console.error in catch blocks
 *   installGlobalHandlers()                    // once, from the root layout
 *
 * Reports carry the last X-Request-ID the app got from the API, so a client error can be
 * joined with the backend request that caused it. Errors are de-duplicated (repeats only
 * bump a count), capped per session, batched, and never throw: reporting must not be able
 * to break the app. Email-like strings are replaced with "[email]" before anything is
 * queued (the backend scrubs again, backend/app/routers/client_log.py).
 */
import { getAuthHeaders } from './apiAuth';

const VITE_API_URL = import.meta.env.VITE_API_URL;
const API_URL: string = VITE_API_URL && VITE_API_URL !== 'undefined' ? VITE_API_URL : 'http://localhost:8000';
const ENDPOINT = `${API_URL}/v1/client-log`;

/** Distinct errors reported per page load; past this, new errors are only console-logged. */
export const MAX_DISTINCT_PER_SESSION = 20;
/** Entries per request (the server rejects more). */
export const MAX_BATCH = 20;
const FLUSH_DELAY_MS = 3000;

export type ClientLogLevel = 'error' | 'warning' | 'info';

export interface ClientLogEntry {
  level: ClientLogLevel;
  message: string;
  stack?: string;
  source?: string;
  route?: string;
  request_id?: string;
  status?: number;
  count: number;
  ts: string;
}

interface State {
  queue: Map<string, ClientLogEntry>;
  seen: Set<string>;
  timer: ReturnType<typeof setTimeout> | null;
  lastRequestId: string | undefined;
  installed: boolean;
}

const state: State = { queue: new Map(), seen: new Set(), timer: null, lastRequestId: undefined, installed: false };

/** Test hook. */
export function _resetClientLog(): void {
  if (state.timer) clearTimeout(state.timer);
  state.queue.clear();
  state.seen.clear();
  state.timer = null;
  state.lastRequestId = undefined;
}

export function _pending(): ClientLogEntry[] {
  return [...state.queue.values()];
}

/** The X-Request-ID of the most recent API response (set by the fetch hook below). */
export function lastRequestId(): string | undefined {
  return state.lastRequestId;
}

export function noteRequestId(id: string | null | undefined): void {
  if (id) state.lastRequestId = id;
}

/** local@domain.tld, also URL-encoded (%40). Keep in sync with _EMAIL_RE in client_log.py.
 *  A stack frame ("fn@https://host/x.js:1:2") doesn't match. Bounded repeats keep it linear. */
const EMAIL_RE = /[A-Za-z0-9._%+-]{1,64}(?:@|%40)[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){0,8}\.[A-Za-z]{2,24}/g;

export function scrubEmails(s: string): string;
export function scrubEmails(s: string | undefined): string | undefined;
export function scrubEmails(s: string | undefined): string | undefined {
  if (!s || (!s.includes('@') && !s.includes('%40'))) return s;
  return s.replace(EMAIL_RE, '[email]');
}

function clip(s: string | undefined, n: number): string | undefined {
  if (s == null) return undefined;
  return s.length > n ? `${s.slice(0, n - 1)}…` : s;
}

function describe(err: unknown): { message: string; stack?: string; status?: number; requestId?: string } {
  if (err instanceof Error) {
    const e = err as Error & { status?: unknown; requestId?: unknown };
    return {
      message: `${e.name}: ${e.message}`,
      stack: e.stack,
      status: typeof e.status === 'number' ? e.status : undefined,
      requestId: typeof e.requestId === 'string' ? e.requestId : undefined,
    };
  }
  if (typeof err === 'string') return { message: err };
  try {
    return { message: JSON.stringify(err) ?? String(err) };
  } catch {
    return { message: String(err) };
  }
}

function currentRoute(): string | undefined {
  try {
    return typeof location !== 'undefined' ? location.pathname : undefined;
  } catch {
    return undefined;
  }
}

/**
 * Report an error. Also writes it to the console, so it can replace console.error.
 * `source` names where it came from (e.g. "athleteStore.fetchAll").
 */
export function reportError(err: unknown, source?: string, level: ClientLogLevel = 'error'): void {
  try {
    console.error(source ? `[${source}]` : '[error]', err);
    const d = describe(err);
    // An offline/aborted request isn't a bug and would flood the log.
    if (d.status === 0) return;
    // Scrub before clipping, so a cut can't leave half an address that no longer matches.
    const message = clip(scrubEmails(d.message), 1000) ?? 'unknown error';
    const stack = clip(scrubEmails(d.stack), 8000);
    const key = `${source ?? ''}|${message}|${(stack ?? '').slice(0, 300)}`;

    const queued = state.queue.get(key);
    if (queued) {
      queued.count += 1;
      return;
    }
    if (!state.seen.has(key)) {
      if (state.seen.size >= MAX_DISTINCT_PER_SESSION) return;
      state.seen.add(key);
    }
    state.queue.set(key, {
      level,
      message,
      stack,
      source: clip(scrubEmails(source), 200),
      route: clip(scrubEmails(currentRoute()), 200),
      request_id: d.requestId ?? state.lastRequestId,
      status: d.status,
      count: 1,
      ts: new Date().toISOString(),
    });
    scheduleFlush();
  } catch {
    /* reporting must never throw */
  }
}

function scheduleFlush(): void {
  if (state.timer) return;
  state.timer = setTimeout(() => {
    state.timer = null;
    void flush();
  }, FLUSH_DELAY_MS);
}

/** Send what's queued now. Resolves when sent (or given up); never rejects. */
export async function flush(opts: { keepalive?: boolean } = {}): Promise<void> {
  if (state.timer) {
    clearTimeout(state.timer);
    state.timer = null;
  }
  if (state.queue.size === 0) return;
  const entries = [...state.queue.values()].slice(0, MAX_BATCH);
  state.queue.clear();
  try {
    let headers: Record<string, string> = { 'Content-Type': 'application/json' };
    try {
      headers = await getAuthHeaders(headers);
    } catch {
      /* signed out or auth broken: report anonymously */
    }
    await originalFetch()(ENDPOINT, {
      method: 'POST',
      headers,
      keepalive: opts.keepalive ?? true,
      body: JSON.stringify({
        entries,
        app_version: import.meta.env.VITE_APP_VERSION || undefined,
        platform: platform(),
        user_agent: typeof navigator !== 'undefined' ? clip(navigator.userAgent, 1000) : undefined,
      }),
    });
  } catch {
    /* offline: drop it, the console still has it */
  }
}

function platform(): string {
  const cap = (globalThis as { Capacitor?: { getPlatform?: () => string } }).Capacitor;
  try {
    return cap?.getPlatform?.() ?? 'web';
  } catch {
    return 'web';
  }
}

let _originalFetch: typeof fetch | null = null;
function originalFetch(): typeof fetch {
  return _originalFetch ?? globalThis.fetch.bind(globalThis);
}

function isApiUrl(input: RequestInfo | URL): boolean {
  try {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
    return url.startsWith(API_URL);
  } catch {
    return false;
  }
}

/**
 * Hook window error / unhandledrejection, remember each API response's X-Request-ID, and
 * report API 5xx responses. Safe to call more than once.
 */
export function installGlobalHandlers(): void {
  if (state.installed || typeof window === 'undefined') return;
  state.installed = true;

  window.addEventListener('error', (ev: ErrorEvent) => {
    // Resource load errors (img/script 404s) have no `error` and no message worth sending.
    if (!ev.error && !ev.message) return;
    reportError(ev.error ?? ev.message, 'window.error');
  });
  window.addEventListener('unhandledrejection', (ev: PromiseRejectionEvent) => {
    reportError(ev.reason, 'unhandledrejection');
  });
  window.addEventListener('pagehide', () => void flush({ keepalive: true }));

  _originalFetch = globalThis.fetch.bind(globalThis);
  const base = _originalFetch;
  globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
    const res = await base(input, init);
    try {
      if (isApiUrl(input)) {
        noteRequestId(res.headers.get('x-request-id'));
        const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
        if (res.status >= 500 && !url.startsWith(ENDPOINT)) {
          const path = url.slice(API_URL.length).split('?')[0];
          reportError(
            Object.assign(new Error(`API ${res.status} ${init?.method ?? 'GET'} ${path}`), {
              status: res.status,
              requestId: res.headers.get('x-request-id') ?? undefined,
            }),
            'api',
          );
        }
      }
    } catch {
      /* never break a request over logging */
    }
    return res;
  };
}
