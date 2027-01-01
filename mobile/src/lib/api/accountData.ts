/**
 * Your data (Profile → Privacy): ask for a copy of everything, emailed as a link
 * (POST /v1/account/export, backend/app/routers/account_export.py), download it from that
 * link, and see or delete what the coach remembers
 * (/v1/coach/memories). None of these need Premium or the AI consent: a person can always
 * see, download and delete their own data.
 * Every helper throws `ApiError` on failure (see lib/apiError.ts); show `e.message`.
 */
import { Browser } from '@capacitor/browser';
import { getAuthHeaders } from '$lib/apiAuth';
import { ApiError, apiErrorFrom, OFFLINE } from '$lib/apiError';

const VITE_API_URL = import.meta.env.VITE_API_URL;
const API_URL = VITE_API_URL && VITE_API_URL !== 'undefined' ? VITE_API_URL : 'http://localhost:8000';

export type CoachMemory = {
  id: string;
  content: string;
  memory_type: string | null;
  entity_key?: string | null;
  event_date?: string | null;
  created_at: string;
  updated_at?: string | null;
};

async function send(method: string, path: string, fallback: string): Promise<Response> {
  let res: Response;
  try {
    const headers = await getAuthHeaders({});
    res = await fetch(`${API_URL}${path}`, { method, headers });
  } catch {
    throw new ApiError(OFFLINE, 0);
  }
  if (!res.ok) throw await apiErrorFrom(res, fallback);
  return res;
}

/**
 * Ask for "Download my data" (POST /v1/account/export). The backend builds the export and
 * emails a link back to this page (`?job=<id>`); nothing is downloaded here. 401 with
 * REAUTH_REQUIRED_DETAIL when the session signed in too long ago (see
 * routes/profile/delete-account/reauth.ts), 409 while one is already being prepared, 429
 * when one was asked for in the last 24 hours.
 */
export async function requestAccountExport(): Promise<{ status: 'queued'; jobId: string | null }> {
  const res = await send('POST', '/v1/account/export', "Couldn't start preparing your data. Try again later.");
  const body = (await res.json().catch(() => null)) as { job_id?: string } | null;
  return { status: 'queued', jobId: typeof body?.job_id === 'string' ? body.job_id : null };
}

export type ExportDownload = { url: string; filename: string; expiresIn: number; expiresAt: string | null };

/**
 * A short-lived (about 5 minutes) link to a finished export, for the signed-in owner.
 * Throws ApiError: 404 not found (or not this account's), 409 not ready yet, 410 expired
 * or failed.
 */
export async function getExportDownload(jobId: string): Promise<ExportDownload> {
  const res = await send(
    'GET',
    `/v1/account/export/${encodeURIComponent(jobId)}/download`,
    "Couldn't get your download. Try again in a minute."
  );
  const body = (await res.json().catch(() => null)) as
    | { url?: string; filename?: string; expires_in?: number; expires_at?: string | null }
    | null;
  if (!body?.url || !/^https?:\/\//.test(body.url)) throw new ApiError("Couldn't get your download. Try again in a minute.", 0);
  return {
    url: body.url,
    filename: body.filename ?? 'astraphe-data.zip',
    expiresIn: body.expires_in ?? 300,
    expiresAt: body.expires_at ?? null
  };
}

/**
 * Start the download. In the iPhone app the web view can't save files, so the link opens
 * in the system browser sheet (Safari handles the zip); on the web the browser downloads
 * it (the URL is served as an attachment, so the page stays put).
 */
export async function openExportDownload(url: string): Promise<void> {
  const native = typeof window !== 'undefined' && !!(window as { Capacitor?: { isNativePlatform?: () => boolean } }).Capacitor?.isNativePlatform?.();
  if (native) {
    await Browser.open({ url });
    return;
  }
  window.location.assign(url);
}

/** "s•••@example.com": enough to recognise the address without showing it whole. */
export function maskEmail(email: string | null | undefined): string {
  const at = (email ?? '').lastIndexOf('@');
  if (at < 1) return 'your email address';
  return `${email!.slice(0, 1)}•••${email!.slice(at)}`;
}

/** Memories per page (the backend's maximum). A full page means there may be more. */
export const MEMORY_PAGE = 200;

export async function listCoachMemories(offset = 0): Promise<CoachMemory[]> {
  const res = await send(
    'GET',
    `/v1/coach/memories?limit=${MEMORY_PAGE}&offset=${offset}`,
    "Couldn't load what the coach remembers. Try again."
  );
  const body = (await res.json().catch(() => null)) as { memories?: CoachMemory[] } | null;
  return Array.isArray(body?.memories) ? body.memories : [];
}

export async function deleteCoachMemory(id: string): Promise<void> {
  await send('DELETE', `/v1/coach/memories/${encodeURIComponent(id)}`, "Couldn't delete that. Try again.");
}

export type CoachChat = { id: string; title: string | null; created_at: string; updated_at: string | null };
export type CoachChatMessage = {
  id: string;
  role: string;
  content: string;
  image_urls?: string[] | null;
  attachments?: { name: string; kind: string }[];
  created_at: string;
};

/** One page of chats, newest first; `next` is the offset of the next page (null: last page). */
export async function listCoachChats(offset = 0): Promise<{ chats: CoachChat[]; next: number | null }> {
  const res = await send(
    'GET',
    `/v1/coach/conversations?limit=100&offset=${offset}`,
    "Couldn't load your coach chats. Try again."
  );
  const body = (await res.json().catch(() => null)) as { conversations?: CoachChat[]; next_offset?: number | null } | null;
  return {
    chats: Array.isArray(body?.conversations) ? body.conversations : [],
    next: typeof body?.next_offset === 'number' ? body.next_offset : null
  };
}

/** Messages the backend returns per chat; a longer chat is complete in the data download. */
export const CHAT_MESSAGE_LIMIT = 500;

export async function getCoachChatMessages(id: string): Promise<CoachChatMessage[]> {
  const res = await send(
    'GET',
    `/v1/coach/conversations/${encodeURIComponent(id)}/messages`,
    "Couldn't load that chat. Try again."
  );
  const body = (await res.json().catch(() => null)) as { messages?: CoachChatMessage[] } | null;
  return Array.isArray(body?.messages) ? body.messages : [];
}

/** Deletes the chat, its messages and the photos sent in it. */
export async function deleteCoachChat(id: string): Promise<void> {
  await send('DELETE', `/v1/coach/conversations/${encodeURIComponent(id)}`, "Couldn't delete that chat. Try again.");
}
