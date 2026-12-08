/**
 * Chat image URLs come back from the API as plain strings, so only ones that point at the
 * app's own Supabase storage are rendered into `src`/`href`. Anything else (another host,
 * `javascript:`, `data:`, protocol-relative) is dropped. https only, except a local
 * Supabase on localhost / 127.0.0.1 during development.
 */
export function isAppStorageUrl(raw: unknown, supabaseUrl: string = import.meta.env.VITE_SUPABASE_URL ?? ''): boolean {
  if (typeof raw !== 'string' || !raw || !supabaseUrl) return false;
  let u: URL;
  let base: URL;
  try {
    u = new URL(raw);
    base = new URL(supabaseUrl);
  } catch {
    return false;
  }
  const local = base.hostname === 'localhost' || base.hostname === '127.0.0.1';
  if (u.protocol !== 'https:' && !(local && u.protocol === 'http:')) return false;
  if (u.origin !== base.origin) return false;
  return u.pathname.startsWith('/storage/v1/object/');
}

export function appStorageImageUrls(urls: unknown, supabaseUrl?: string): string[] {
  if (!Array.isArray(urls)) return [];
  return urls.filter((u): u is string => isAppStorageUrl(u, supabaseUrl));
}

/** The backend refuses a message with more photos than this (422). */
export const MAX_CHAT_IMAGES = 6;
export const TOO_MANY_IMAGES = `You can send up to ${MAX_CHAT_IMAGES} photos in one message.`;
