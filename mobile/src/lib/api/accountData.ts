/**
 * Your data (Profile → Privacy): download a copy of everything (GET /v1/account/export,
 * backend/app/routers/account_export.py) and see or delete what the coach remembers
 * (/v1/coach/memories). None of these need Premium or the AI consent: a person can always
 * see, download and delete their own data.
 * Every helper throws `ApiError` on failure (see lib/apiError.ts); show `e.message`.
 */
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

/** The export zip. 401 with REAUTH_REQUIRED_DETAIL when the session signed in too long ago
 * (see routes/profile/delete-account/reauth.ts); 429 after two downloads in a day. */
export async function downloadAccountExport(): Promise<{ blob: Blob; filename: string }> {
  const res = await send('GET', '/v1/account/export', "Couldn't prepare your data. Try again later.");
  const blob = await res.blob();
  return { blob, filename: exportFilename(res.headers.get('content-disposition')) };
}

/** Filename from Content-Disposition, else astraphe-data-<today>.zip. Never a path. */
export function exportFilename(disposition: string | null, today: Date = new Date()): string {
  const m = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(disposition ?? '');
  const name = m ? decodeURIComponent(m[1]).split(/[\\/]/).pop() ?? '' : '';
  return /^[\w.-]+\.zip$/.test(name) ? name : `astraphe-data-${today.toISOString().slice(0, 10)}.zip`;
}

type ShareNavigator = Navigator & {
  canShare?: (data: { files?: File[] }) => boolean;
  share?: (data: { files?: File[]; title?: string }) => Promise<void>;
};

/**
 * Hand the zip to the person: the share sheet where it takes files (iPhone app: save to
 * Files, AirDrop, mail), otherwise a normal browser download. Returns how it was saved.
 * 'cancelled' also covers a share sheet WebKit refused to open because the tap that
 * started the (slow) download is too long ago: the page asks for one more tap, which
 * reuses the zip it already has.
 */
export async function saveExport(blob: Blob, filename: string, nav: ShareNavigator = navigator): Promise<'shared' | 'downloaded' | 'cancelled'> {
  const file = typeof File !== 'undefined' ? new File([blob], filename, { type: 'application/zip' }) : null;
  const native = typeof window !== 'undefined' && !!(window as { Capacitor?: { isNativePlatform?: () => boolean } }).Capacitor?.isNativePlatform?.();
  if (native) {
    // The app's web view ignores <a download>: only the share sheet can save a file.
    if (!file || !nav.share || !nav.canShare?.({ files: [file] })) {
      throw new ApiError("This device can't save the file from the app. Download it at app.astrapheai.com instead.", 0);
    }
    try {
      await nav.share({ files: [file], title: 'Your ASTRAPHE data' });
      return 'shared';
    } catch (e) {
      const name = (e as { name?: string } | null)?.name;
      if (name === 'AbortError' || name === 'NotAllowedError') return 'cancelled';
      throw new ApiError("Couldn't save the file. Try again.", 0);
    }
  }
  const url = URL.createObjectURL(blob);
  try {
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    a.rel = 'noopener';
    document.body.appendChild(a);
    a.click();
    a.remove();
  } finally {
    // Give the browser a moment to start the download before the URL goes away.
    setTimeout(() => URL.revokeObjectURL(url), 60_000);
  }
  return 'downloaded';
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
