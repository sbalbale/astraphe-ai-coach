import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('$lib/apiAuth', () => ({ getAuthHeaders: vi.fn(async () => ({ Authorization: 'Bearer t' })) }));

import {
  deleteCoachChat,
  deleteCoachMemory,
  downloadAccountExport,
  exportFilename,
  listCoachChats,
  listCoachMemories,
  saveExport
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

describe('exportFilename', () => {
  it('uses the server filename when it is a plain .zip name', () => {
    expect(exportFilename('attachment; filename="astraphe-data-2026-12-31.zip"')).toBe('astraphe-data-2026-12-31.zip');
  });
  it('never returns a path or a non-zip name', () => {
    const today = new Date('2026-12-31T12:00:00Z');
    expect(exportFilename('attachment; filename="../../evil.sh"', today)).toBe('astraphe-data-2026-12-31.zip');
    expect(exportFilename('attachment; filename="a/b/c.zip"', today)).toBe('c.zip');
    expect(exportFilename(null, today)).toBe('astraphe-data-2026-12-31.zip');
  });
});

describe('downloadAccountExport', () => {
  it('returns the zip blob', async () => {
    fetchMock.mockResolvedValue(
      new Response('PK', {
        status: 200,
        headers: { 'content-type': 'application/zip', 'content-disposition': 'attachment; filename="astraphe-data-2026-12-31.zip"' }
      })
    );
    const { blob, filename } = await downloadAccountExport();
    expect(fetchMock.mock.calls[0][0]).toMatch(/\/v1\/account\/export$/);
    expect(fetchMock.mock.calls[0][1].method).toBe('GET');
    expect(blob.size).toBe(2);
    expect(filename).toBe('astraphe-data-2026-12-31.zip');
  });

  it('surfaces the re-auth refusal as an ApiError with status 401', async () => {
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ detail: "Confirm it's you again to continue." }), { status: 401 })
    );
    await expect(downloadAccountExport()).rejects.toMatchObject({ status: 401, message: "Confirm it's you again to continue." });
  });

  it('is offline when fetch throws', async () => {
    fetchMock.mockRejectedValue(new TypeError('network'));
    await expect(downloadAccountExport()).rejects.toBeInstanceOf(ApiError);
  });
});

describe('saveExport', () => {
  it('downloads through a link on the web', async () => {
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    URL.createObjectURL = vi.fn(() => 'blob:x');
    URL.revokeObjectURL = vi.fn();
    const how = await saveExport(new Blob(['PK']), 'd.zip', {} as Navigator);
    expect(how).toBe('downloaded');
    expect(click).toHaveBeenCalledOnce();
    click.mockRestore();
  });

  it('uses the share sheet in the native app', async () => {
    (window as { Capacitor?: unknown }).Capacitor = { isNativePlatform: () => true };
    const share = vi.fn(async () => {});
    const nav = { canShare: () => true, share } as unknown as Navigator;
    expect(await saveExport(new Blob(['PK']), 'd.zip', nav)).toBe('shared');
    expect(share).toHaveBeenCalledOnce();
  });

  it('asks for another tap when WebKit refuses a late share sheet', async () => {
    (window as { Capacitor?: unknown }).Capacitor = { isNativePlatform: () => true };
    const nav = {
      canShare: () => true,
      share: vi.fn(async () => {
        throw new DOMException('no gesture', 'NotAllowedError');
      })
    } as unknown as Navigator;
    expect(await saveExport(new Blob(['PK']), 'd.zip', nav)).toBe('cancelled');
  });

  it('never claims a download in the app when it cannot share files', async () => {
    (window as { Capacitor?: unknown }).Capacitor = { isNativePlatform: () => true };
    const nav = { canShare: () => false, share: vi.fn() } as unknown as Navigator;
    await expect(saveExport(new Blob(['PK']), 'd.zip', nav)).rejects.toThrow(/app.astrapheai.com/);
  });

  it('reports a closed share sheet as cancelled', async () => {
    (window as { Capacitor?: unknown }).Capacitor = { isNativePlatform: () => true };
    const nav = {
      canShare: () => true,
      share: vi.fn(async () => {
        throw new DOMException('closed', 'AbortError');
      })
    } as unknown as Navigator;
    expect(await saveExport(new Blob(['PK']), 'd.zip', nav)).toBe('cancelled');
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
