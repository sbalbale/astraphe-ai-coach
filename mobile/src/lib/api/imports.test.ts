import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('$lib/apiAuth', () => ({
  getAuthHeaders: vi.fn(async (h: Record<string, string> = {}) => ({ ...h, Authorization: 'Bearer t' }))
}));

import { ApiError } from '$lib/apiError';
import {
  DEFAULT_MAX_UPLOAD_BYTES,
  getImport,
  isActive,
  listImports,
  progressPercent,
  startImport,
  statusLine,
  validateImportFile,
  type ImportJob
} from './imports';

const job = (over: Partial<ImportJob> = {}): ImportJob => ({
  id: 'j1',
  status: 'processing',
  file_name: 'export.zip',
  file_kind: 'zip',
  ...over
});

describe('validateImportFile', () => {
  it('accepts zip, fit and gpx', () => {
    for (const name of ['export.zip', 'RIDE.FIT', 'run.gpx']) {
      expect(validateImportFile({ name, size: 10 })).toBeNull();
    }
  });
  it('rejects other types, empty and oversized files', () => {
    expect(validateImportFile(null)).toMatch(/Choose a file/);
    expect(validateImportFile({ name: 'notes.txt', size: 10 })).toMatch(/\.zip/);
    expect(validateImportFile({ name: 'a.fit', size: 0 })).toMatch(/empty/);
    expect(validateImportFile({ name: 'big.zip', size: DEFAULT_MAX_UPLOAD_BYTES + 1 })).toMatch(/UploadedFiles/);
    expect(validateImportFile({ name: 'big.zip', size: 2048 }, 1024)).toMatch(/over 0 MB/);
  });
});

describe('progress', () => {
  it('knows active jobs', () => {
    expect(isActive(job({ status: 'queued' }))).toBe(true);
    expect(isActive(job())).toBe(true);
    expect(isActive(job({ status: 'completed' }))).toBe(false);
    expect(isActive(null)).toBe(false);
  });
  it('computes a percentage only when the file count is known', () => {
    expect(progressPercent(job({ files_found: 0 }))).toBeNull();
    expect(progressPercent(job({ files_found: 4, files_processed: 1 }))).toBe(25);
    expect(progressPercent(job({ files_found: 4, files_processed: 4 }))).toBe(99);
    expect(progressPercent(job({ status: 'completed' }))).toBe(100);
    expect(progressPercent(job({ status: 'queued', files_found: 4 }))).toBeNull();
  });
  it('describes each state', () => {
    expect(statusLine(job({ status: 'queued' }))).toMatch(/Waiting/);
    expect(statusLine(job({ files_found: 10, files_processed: 3, workouts_imported: 1 }))).toBe(
      'Importing… 3 of 10 files read, 1 workout added'
    );
    expect(
      statusLine(job({ status: 'completed', workouts_imported: 5, duplicates_skipped: 2, files_skipped: 1 }))
    ).toBe('Done: 5 workouts added, 2 duplicates skipped, 1 file not imported.');
    expect(statusLine(job({ status: 'failed', error: 'The ZIP file is damaged' }))).toBe('The ZIP file is damaged');
    expect(statusLine(job({ status: 'failed' }))).toBe('The import failed.');
  });
});

describe('requests', () => {
  const fetchMock = vi.fn();
  beforeEach(() => {
    fetchMock.mockReset();
    vi.stubGlobal('fetch', fetchMock);
  });
  afterEach(() => vi.unstubAllGlobals());

  it('uploads the raw file with its name and auth', async () => {
    fetchMock.mockResolvedValue(new Response(JSON.stringify(job({ status: 'queued' })), { status: 202 }));
    const file = new File(['x'], 'my run.gpx');
    const res = await startImport(file);
    expect(res.status).toBe('queued');
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toMatch(/\/v1\/imports\?filename=my%20run\.gpx$/);
    expect(init.method).toBe('POST');
    expect(init.headers.Authorization).toBe('Bearer t');
    expect(init.headers['Content-Type']).toBe('application/octet-stream');
    expect(init.body).toBe(file);
  });

  it("surfaces the server's message", async () => {
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ detail: 'An import is already running. Wait for it to finish.' }), { status: 409 })
    );
    await expect(startImport(new File(['x'], 'a.fit'))).rejects.toThrow(/already running/);
  });

  it('reports offline', async () => {
    fetchMock.mockRejectedValue(new TypeError('network'));
    await expect(getImport('j1')).rejects.toBeInstanceOf(ApiError);
  });

  it('lists jobs with the server cap', async () => {
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ jobs: [job()], max_upload_bytes: 1234 }), { status: 200 }));
    const r = await listImports();
    expect(r.jobs).toHaveLength(1);
    expect(r.maxUploadBytes).toBe(1234);
  });

  it('falls back on a malformed list', async () => {
    fetchMock.mockResolvedValue(new Response('null', { status: 200 }));
    expect(await listImports()).toEqual({ jobs: [], maxUploadBytes: DEFAULT_MAX_UPLOAD_BYTES });
  });
});
