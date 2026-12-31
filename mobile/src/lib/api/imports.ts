/**
 * History import (backend/app/routers/imports.py): upload a Garmin Connect data export
 * (.zip) or a .fit / .gpx file, then follow the background job that imports it.
 * Every request helper throws `ApiError` on failure (see lib/apiError.ts); show `e.message`.
 */
import { getAuthHeaders } from '$lib/apiAuth';
import { ApiError, apiErrorFrom, OFFLINE } from '$lib/apiError';

const VITE_API_URL = import.meta.env.VITE_API_URL;
const API_URL = VITE_API_URL && VITE_API_URL !== 'undefined' ? VITE_API_URL : 'http://localhost:8000';

export type ImportStatus = 'queued' | 'processing' | 'completed' | 'failed';

export type ImportJob = {
  id: string;
  status: ImportStatus;
  file_name: string | null;
  file_kind: 'zip' | 'fit' | 'gpx';
  file_bytes?: number | null;
  files_found?: number;
  files_processed?: number;
  workouts_imported?: number;
  duplicates_skipped?: number;
  files_skipped?: number;
  files_failed?: number;
  error?: string | null;
  created_at?: string;
  started_at?: string | null;
  finished_at?: string | null;
};

/** The server's default cap (HISTORY_IMPORT_MAX_UPLOAD_BYTES); `listImports` returns the live one. */
export const DEFAULT_MAX_UPLOAD_BYTES = 95 * 1024 * 1024;
export const ACCEPTED_EXTENSIONS = ['.zip', '.fit', '.gpx'] as const;
export const ACCEPT_ATTR = ACCEPTED_EXTENSIONS.join(',');
/** How often the page re-reads a running job. */
export const POLL_MS = 2000;

/** Why this file can't be uploaded, or null when it can. */
export function validateImportFile(
  file: { name: string; size: number } | null | undefined,
  maxBytes: number = DEFAULT_MAX_UPLOAD_BYTES
): string | null {
  if (!file) return 'Choose a file first.';
  const name = file.name.toLowerCase();
  if (!ACCEPTED_EXTENSIONS.some((ext) => name.endsWith(ext))) {
    return 'Choose a Garmin export (.zip), or a .fit or .gpx activity file.';
  }
  if (file.size === 0) return 'That file is empty.';
  if (file.size > maxBytes) {
    const mb = Math.floor(maxBytes / (1024 * 1024));
    return `That file is over ${mb} MB. Upload the UploadedFiles_…zip parts from inside your export one at a time instead.`;
  }
  return null;
}

export function isActive(job: ImportJob | null | undefined): boolean {
  return !!job && (job.status === 'queued' || job.status === 'processing');
}

/** 0-100 while the file count is known, else null (show an indeterminate bar). */
export function progressPercent(job: ImportJob | null | undefined): number | null {
  if (!job) return null;
  if (job.status === 'completed') return 100;
  const found = job.files_found ?? 0;
  const done = job.files_processed ?? 0;
  if (job.status !== 'processing' || found <= 0) return null;
  return Math.max(0, Math.min(99, Math.round((done / found) * 100)));
}

function plural(n: number, one: string, many: string = `${one}s`): string {
  return `${n} ${n === 1 ? one : many}`;
}

/** One line describing where the job is. */
export function statusLine(job: ImportJob): string {
  const imported = job.workouts_imported ?? 0;
  const dupes = job.duplicates_skipped ?? 0;
  switch (job.status) {
    case 'queued':
      return 'Waiting to start…';
    case 'processing': {
      const found = job.files_found ?? 0;
      const done = job.files_processed ?? 0;
      const files = found > 0 ? `${done} of ${plural(found, 'file')}` : plural(done, 'file');
      return `Importing… ${files} read, ${plural(imported, 'workout')} added`;
    }
    case 'completed': {
      const parts = [`${plural(imported, 'workout')} added`];
      if (dupes) parts.push(`${plural(dupes, 'duplicate')} skipped`);
      const unread = (job.files_skipped ?? 0) + (job.files_failed ?? 0);
      if (unread) parts.push(`${plural(unread, 'file')} not imported`);
      return `Done: ${parts.join(', ')}.`;
    }
    case 'failed':
      return job.error || 'The import failed.';
  }
}

async function request<T>(
  method: 'GET' | 'POST',
  path: string,
  body: BodyInit | undefined,
  fallback: string,
  extraHeaders: Record<string, string> = {}
): Promise<T> {
  let res: Response;
  try {
    const headers = await getAuthHeaders(extraHeaders);
    res = await fetch(`${API_URL}${path}`, { method, headers, body });
  } catch {
    throw new ApiError(OFFLINE, 0);
  }
  if (!res.ok) throw await apiErrorFrom(res, fallback);
  return (await res.json().catch(() => null)) as T;
}

/**
 * Upload a file and start its import job. The body is the file itself (not multipart):
 * the server reads it only after checking the sign-in, so it never spools an anonymous upload.
 */
export async function startImport(file: File): Promise<ImportJob> {
  return request<ImportJob>(
    'POST',
    `/v1/imports?filename=${encodeURIComponent(file.name)}`,
    file,
    "Couldn't upload the file. Try again.",
    { 'Content-Type': 'application/octet-stream' }
  );
}

export async function getImport(id: string): Promise<ImportJob> {
  return request<ImportJob>('GET', `/v1/imports/${encodeURIComponent(id)}`, undefined, "Couldn't check the import.");
}

export async function listImports(): Promise<{ jobs: ImportJob[]; maxUploadBytes: number }> {
  const r = await request<{ jobs?: ImportJob[]; max_upload_bytes?: number } | null>(
    'GET',
    '/v1/imports',
    undefined,
    "Couldn't load your imports."
  );
  return {
    jobs: Array.isArray(r?.jobs) ? r.jobs : [],
    maxUploadBytes: typeof r?.max_upload_bytes === 'number' ? r.max_upload_bytes : DEFAULT_MAX_UPLOAD_BYTES
  };
}
