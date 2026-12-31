/**
 * fetch that retries a GET once after a 429 (rate limited). The backend limits each IP to a
 * number of requests a minute, and a few quick reloads can cross it; one retry after a short
 * wait recovers most of those loads instead of the page quietly showing nothing. Writes are
 * never retried (they may have side effects), and a second 429 is returned to the caller.
 */
import { checkResponseForConsentSignal } from './consent';

/** Longest wait before the retry: a page shouldn't hang on a load for a minute. */
export const RETRY_MAX_MS = 8000;
/** Wait when the response gives no readable Retry-After (CORS can hide the header). */
export const RETRY_DEFAULT_MS = 2000;

/** The wait before retrying, from a Retry-After header (seconds or an HTTP date). */
export function retryDelayMs(retryAfter: string | null | undefined, now: number = Date.now()): number {
  const v = (retryAfter ?? '').trim();
  let ms = RETRY_DEFAULT_MS;
  if (v) {
    const secs = Number(v);
    if (Number.isFinite(secs)) ms = secs * 1000;
    else {
      const at = Date.parse(v);
      if (Number.isFinite(at)) ms = at - now;
    }
  }
  return Math.min(RETRY_MAX_MS, Math.max(500, ms));
}

const defaultSleep = (ms: number) => new Promise<void>((r) => setTimeout(r, ms));

export async function fetchWithRetry(
  input: RequestInfo | URL,
  init?: RequestInit,
  sleep: (ms: number) => Promise<void> = defaultSleep
): Promise<Response> {
  const res = await globalThis.fetch(input, init);
  // A 403 with code consent_required / not_eligible: tell the layout (routes to /consent).
  if (res?.status === 403) void checkResponseForConsentSignal(res);
  const method = (init?.method ?? 'GET').toUpperCase();
  if (res?.status !== 429 || method !== 'GET') return res;
  await sleep(retryDelayMs(res.headers?.get?.('Retry-After')));
  return await globalThis.fetch(input, init);
}
