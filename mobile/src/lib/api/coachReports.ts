/**
 * "Report this reply" for AI coach messages (backend/app/routers/coach_reports.py).
 * Throws `ApiError` on failure (see lib/apiError.ts); show `e.message`.
 */
import { getAuthHeaders } from '$lib/apiAuth';
import { ApiError, apiErrorFrom, OFFLINE } from '$lib/apiError';

const VITE_API_URL = import.meta.env.VITE_API_URL;
const API_URL = VITE_API_URL && VITE_API_URL !== 'undefined' ? VITE_API_URL : 'http://localhost:8000';

export type ReportReason = 'inaccurate' | 'unsafe' | 'offensive' | 'other';

export const REPORT_REASONS: { value: ReportReason; label: string; hint: string }[] = [
  { value: 'inaccurate', label: 'Inaccurate', hint: 'Wrong numbers, facts or advice' },
  { value: 'unsafe', label: 'Unsafe', hint: 'Could lead to injury or harm' },
  { value: 'offensive', label: 'Offensive', hint: 'Rude, hurtful or inappropriate' },
  { value: 'other', label: 'Something else', hint: 'Tell us in the note' }
];

/** Longest note the backend accepts. */
export const REPORT_NOTE_MAX = 500;

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** Only saved replies (server UUIDs) can be reported, not local placeholders or one still streaming. */
export function isReportableMessageId(id: string | null | undefined): boolean {
  return typeof id === 'string' && UUID_RE.test(id);
}

export async function reportCoachMessage(messageId: string, reason: ReportReason, note?: string): Promise<void> {
  if (!isReportableMessageId(messageId)) throw new ApiError("This reply can't be reported yet.", 0);
  // By code point, so an emoji at the limit isn't cut in half (a lone surrogate fails the insert).
  const trimmed = Array.from((note ?? '').trim()).slice(0, REPORT_NOTE_MAX).join('');
  const body: { reason: ReportReason; note?: string } = { reason };
  if (trimmed) body.note = trimmed;
  let res: Response;
  try {
    const headers = await getAuthHeaders({ 'Content-Type': 'application/json' });
    res = await fetch(`${API_URL}/v1/coach/messages/${encodeURIComponent(messageId)}/report`, {
      method: 'POST',
      headers,
      body: JSON.stringify(body)
    });
  } catch {
    throw new ApiError(OFFLINE, 0);
  }
  if (!res.ok) throw await apiErrorFrom(res, "Couldn't send your report. Try again.");
}
