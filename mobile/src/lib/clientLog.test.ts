import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('./apiAuth', () => ({
  getAuthHeaders: vi.fn(async (h: Record<string, string>) => ({ ...h, Authorization: 'Bearer t' })),
}));

import {
  _pending,
  _resetClientLog,
  flush,
  MAX_DISTINCT_PER_SESSION,
  noteRequestId,
  reportError,
} from './clientLog';
import { ApiError } from './apiError';

describe('clientLog', () => {
  const fetchMock = vi.fn(async () => new Response(null, { status: 204 }));

  beforeEach(() => {
    _resetClientLog();
    vi.spyOn(console, 'error').mockImplementation(() => {});
    vi.stubGlobal('fetch', fetchMock);
    fetchMock.mockClear();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('de-duplicates repeats into a count', () => {
    const err = new Error('boom');
    reportError(err, 'store.load');
    reportError(err, 'store.load');
    reportError(err, 'store.load');
    const pending = _pending();
    expect(pending).toHaveLength(1);
    expect(pending[0]).toMatchObject({ message: 'Error: boom', source: 'store.load', count: 3, level: 'error' });
  });

  it('caps distinct errors per session', () => {
    for (let i = 0; i < MAX_DISTINCT_PER_SESSION + 5; i++) reportError(new Error(`e${i}`));
    expect(_pending()).toHaveLength(MAX_DISTINCT_PER_SESSION);
  });

  it('skips offline ApiErrors (status 0)', () => {
    reportError(new ApiError('offline', 0));
    expect(_pending()).toHaveLength(0);
  });

  it("uses the error's request id, else the last one seen", () => {
    noteRequestId('last-seen');
    reportError(new ApiError('nope', 500, 'from-error'), 'a');
    reportError(new Error('x'), 'b');
    const [a, b] = _pending();
    expect(a.request_id).toBe('from-error');
    expect(a.status).toBe(500);
    expect(b.request_id).toBe('last-seen');
  });

  it('flushes one authed batch and empties the queue', async () => {
    reportError('plain string');
    await flush();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toMatch(/\/v1\/client-log$/);
    expect((init.headers as Record<string, string>).Authorization).toBe('Bearer t');
    const body = JSON.parse(String(init.body));
    expect(body.entries[0].message).toBe('plain string');
    expect(_pending()).toHaveLength(0);
  });

  it('never throws when sending fails', async () => {
    fetchMock.mockRejectedValueOnce(new TypeError('offline'));
    reportError(new Error('x'));
    await expect(flush()).resolves.toBeUndefined();
  });
});
