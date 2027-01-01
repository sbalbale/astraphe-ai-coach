import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('$lib/apiAuth', () => ({ getAuthHeaders: vi.fn(async () => ({ Authorization: 'Bearer t' })) }));
const browserOpen = vi.hoisted(() => vi.fn(async () => {}));
vi.mock('@capacitor/browser', () => ({ Browser: { open: browserOpen } }));

import {
  deleteCoachChat,
  deleteCoachMemory,
  getExportDownload,
  listCoachChats,
  listCoachMemories,
  maskEmail,
  openExportDownload,
  requestAccountExport
} from './accountData';
import { ApiError } from '$lib/apiError';

const fetchMock = vi.fn();

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
  delete (window as { Capacitor?: unknown }).Capacitor;
});

describe('requestAccountExport', () => {
  it('POSTs and returns the queued job', async () => {
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ status: 'queued', job_id: 'j1' }), { status: 202 }));
    expect(await requestAccountExport()).toEqual({ status: 'queued', jobId: 'j1' });
    expect(fetchMock.mock.calls[0][0]).toMatch(/\/v1\/account\/export$/);
    expect(fetchMock.mock.calls[0][1].method).toBe('POST');
  });

  it('surfaces the re-auth refusal as an ApiError with status 401', async () => {
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ detail: "Confirm it's you again to continue." }), { status: 401 })
    );
    await expect(requestAccountExport()).rejects.toMatchObject({ status: 401, message: "Confirm it's you again to continue." });
  });

  it('surfaces the daily limit as 429', async () => {
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ detail: 'last 24 hours' }), { status: 429 }));
    await expect(requestAccountExport()).rejects.toMatchObject({ status: 429 });
  });

  it('is offline when fetch throws', async () => {
    fetchMock.mockRejectedValue(new TypeError('network'));
    await expect(requestAccountExport()).rejects.toBeInstanceOf(ApiError);
  });
});

describe('getExportDownload', () => {
  it('returns the signed link', async () => {
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ url: 'https://db.example/x?token=t', filename: 'astraphe-data-2027-01-01.zip', expires_in: 300, expires_at: '2027-01-08T00:00:00Z' }))
    );
    expect(await getExportDownload('j 1')).toEqual({
      url: 'https://db.example/x?token=t',
      filename: 'astraphe-data-2027-01-01.zip',
      expiresIn: 300,
      expiresAt: '2027-01-08T00:00:00Z'
    });
    expect(fetchMock.mock.calls[0][0]).toMatch(/\/v1\/account\/export\/j%201\/download$/);
    expect(fetchMock.mock.calls[0][1].method).toBe('GET');
  });

  it('passes 410 (expired) through', async () => {
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ detail: 'This download has expired.' }), { status: 410 }));
    await expect(getExportDownload('j1')).rejects.toMatchObject({ status: 410, message: 'This download has expired.' });
  });

  it('refuses a response without an http(s) link', async () => {
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ url: 'javascript:alert(1)' })));
    await expect(getExportDownload('j1')).rejects.toBeInstanceOf(ApiError);
  });
});

describe('openExportDownload', () => {
  it('opens the system browser in the native app', async () => {
    (window as { Capacitor?: unknown }).Capacitor = { isNativePlatform: () => true };
    await openExportDownload('https://db.example/x');
    expect(browserOpen).toHaveBeenCalledWith({ url: 'https://db.example/x' });
  });

  it('navigates to the link on the web', async () => {
    browserOpen.mockClear();
    const assign = vi.fn();
    const real = window.location;
    Object.defineProperty(window, 'location', { configurable: true, value: { assign } });
    try {
      await openExportDownload('https://db.example/x');
    } finally {
      Object.defineProperty(window, 'location', { configurable: true, value: real });
    }
    expect(assign).toHaveBeenCalledWith('https://db.example/x');
    expect(browserOpen).not.toHaveBeenCalled();
  });
});

describe('maskEmail', () => {
  it('keeps the first letter and the domain', () => {
    expect(maskEmail('runner@example.com')).toBe('r•••@example.com');
  });
  it('falls back when there is no address', () => {
    expect(maskEmail('')).toBe('your email address');
    expect(maskEmail(null)).toBe('your email address');
    expect(maskEmail('@x.com')).toBe('your email address');
  });
});

describe('memories and chats', () => {
  it('lists and deletes memories', async () => {
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ memories: [{ id: 'm1', content: 'knee' }] })));
    expect(await listCoachMemories()).toEqual([{ id: 'm1', content: 'knee' }]);
    expect(fetchMock.mock.calls[0][0]).toMatch(/memories\?limit=200&offset=0$/);
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ deleted: 1 })));
    await deleteCoachMemory('m1');
    expect(fetchMock.mock.calls[1][0]).toMatch(/\/v1\/coach\/memories\/m1$/);
    expect(fetchMock.mock.calls[1][1].method).toBe('DELETE');
  });

  it('lists and deletes chats', async () => {
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ conversations: [{ id: 'c1' }], next_offset: 81 })));
    expect(await listCoachChats()).toEqual({ chats: [{ id: 'c1' }], next: 81 });
    expect(fetchMock.mock.calls[0][0]).toMatch(/conversations\?limit=100&offset=0$/);
    fetchMock.mockResolvedValueOnce(new Response(JSON.stringify({ status: 'success' })));
    await deleteCoachChat('c1');
    expect(fetchMock.mock.calls[1][0]).toMatch(/\/v1\/coach\/conversations\/c1$/);
  });
});
