/**
 * Error convention for API writes (and the few reads that need to tell "failed" from "empty").
 *
 * Every write helper in `api.ts` and every write method on the stores either resolves with its
 * result or throws an `ApiError`. They never resolve to `null` / `false` on failure, so a caller
 * that forgets to check can't treat a failed save as a success. Catch it and show `e.message`:
 *
 *   try {
 *     await athleteStore.addSleep(payload);
 *     close();
 *   } catch (e) {
 *     error = errorMessage(e, "Couldn't save your sleep. Try again.");
 *   }
 */
export class ApiError extends Error {
  /** HTTP status, or 0 when the request never got a response (offline, CORS, timeout). */
  readonly status: number;
  /** The response's X-Request-ID, to find this request in the backend logs. */
  readonly requestId?: string;
  /** The server's machine-readable code, when `detail` was `{code, message}` (e.g. "consent_required"). */
  readonly code?: string;
  constructor(message: string, status: number, requestId?: string, code?: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.requestId = requestId;
    this.code = code;
  }
}

/** Generic fallback when neither the server nor the caller gave a better message. */
export const SAVE_FAILED = "Couldn't save. Try again.";
export const OFFLINE = "Couldn't reach the server. Check your connection and try again.";

/** Server `detail` strings that say nothing useful to a person. */
const UNHELPFUL = /^(internal( server)? error|bad gateway|service unavailable|gateway timeout|not found|http \d+)$/i;

/** The server's `detail` when it is a short readable sentence, else undefined. */
export function readableDetail(detail: unknown): string | undefined {
  if (typeof detail !== 'string') return undefined;
  const d = detail.trim();
  if (!d || d.length > 200 || UNHELPFUL.test(d)) return undefined;
  return d;
}

/** Build an ApiError from a failed response: the server's `detail` if readable, else `fallback`. */
export async function apiErrorFrom(res: Response, fallback: string = SAVE_FAILED): Promise<ApiError> {
  let detail: unknown;
  try {
    const text = await res.text();
    detail = text ? (JSON.parse(text) as { detail?: unknown })?.detail : undefined;
  } catch {
    /* not JSON: keep the fallback */
  }
  const status = res.status;
  const requestId = res.headers?.get?.('x-request-id') ?? undefined;
  // Structured detail: {code, message} (consent and age gate answers).
  if (detail && typeof detail === 'object' && typeof (detail as { code?: unknown }).code === 'string') {
    const d = detail as { code: string; message?: unknown };
    return new ApiError(readableDetail(d.message) ?? fallback, status, requestId, d.code);
  }
  if (status === 503 || status === 504) return new ApiError('The server is busy right now. Try again in a minute.', status, requestId);
  if (status === 429) return new ApiError(readableDetail(detail) ?? 'Too many requests. Wait a moment and try again.', status, requestId);
  return new ApiError(readableDetail(detail) ?? fallback, status, requestId);
}

/**
 * A user-facing message for anything caught around an API call: an ApiError's own message,
 * otherwise `fallback` (so a TypeError never reaches the screen).
 */
export function errorMessage(e: unknown, fallback: string = SAVE_FAILED): string {
  return e instanceof ApiError ? e.message : fallback;
}

/** The backend refused because the account has no premium access (403 "Premium membership required…"). */
export function isPremiumRequired(e: unknown): boolean {
  return e instanceof ApiError && e.status === 403 && /premium membership required/i.test(e.message);
}
