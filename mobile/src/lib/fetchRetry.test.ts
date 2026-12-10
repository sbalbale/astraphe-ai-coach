import { afterEach, describe, expect, it, vi } from 'vitest';
import { RETRY_DEFAULT_MS, RETRY_MAX_MS, fetchWithRetry, retryDelayMs } from './fetchRetry';

const resp = (status: number, retryAfter?: string) =>
  ({ status, ok: status < 400, headers: { get: (k: string) => (k === 'Retry-After' ? (retryAfter ?? null) : null) } }) as unknown as Response;

afterEach(() => vi.unstubAllGlobals());

describe('retryDelayMs', () => {
  it('reads seconds, caps long waits and defaults without a header', () => {
    expect(retryDelayMs('3')).toBe(3000);
    expect(retryDelayMs('60')).toBe(RETRY_MAX_MS);
    expect(retryDelayMs(null)).toBe(RETRY_DEFAULT_MS);
    expect(retryDelayMs('0')).toBe(500);
  });

  it('reads an HTTP date', () => {
    const now = Date.parse('2026-12-09T12:00:00Z');
    expect(retryDelayMs('Wed, 09 Dec 2026 12:00:04 GMT', now)).toBe(4000);
  });
});

describe('fetchWithRetry', () => {
  it('retries a rate-limited GET once after the wait', async () => {
    const f = vi.fn().mockResolvedValueOnce(resp(429, '1')).mockResolvedValueOnce(resp(200));
    vi.stubGlobal('fetch', f);
    const sleep = vi.fn(async () => {});
    const res = await fetchWithRetry('/x', { headers: {} }, sleep);
    expect(res.status).toBe(200);
    expect(f).toHaveBeenCalledTimes(2);
    expect(sleep).toHaveBeenCalledWith(1000);
  });

  it('gives a second 429 back instead of looping', async () => {
    const f = vi.fn().mockResolvedValue(resp(429));
    vi.stubGlobal('fetch', f);
    const res = await fetchWithRetry('/x', undefined, async () => {});
    expect(res.status).toBe(429);
    expect(f).toHaveBeenCalledTimes(2);
  });

  it('never retries a write', async () => {
    const f = vi.fn().mockResolvedValue(resp(429));
    vi.stubGlobal('fetch', f);
    const res = await fetchWithRetry('/x', { method: 'POST' }, async () => {});
    expect(res.status).toBe(429);
    expect(f).toHaveBeenCalledTimes(1);
  });
});
