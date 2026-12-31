/**
 * Strava / WHOOP / Garmin connect return.
 *
 * The backend's OAuth callback doesn't link the provider account itself: it sends the
 * browser back here with `?provider=<p>&result=<one-time code>` (web: the connections
 * page; native: `astraphe://connected?...`). The app, signed in, then calls
 * `POST /v1/sync/oauth/<p>/complete`, which links only if this account started the
 * connect. That stops a consent link started by someone else from attaching a
 * provider account to their athlete.
 */

export type OAuthProvider = 'strava' | 'whoop' | 'garmin';

export interface OAuthReturn {
  provider: OAuthProvider;
  result: string;
}

const RESULT_RE = /^[A-Za-z0-9_-]{8,128}$/;

function fromParams(params: URLSearchParams): OAuthReturn | null {
  const provider = params.get('provider');
  const result = params.get('result');
  if (provider !== 'strava' && provider !== 'whoop' && provider !== 'garmin') return null;
  if (!result || !RESULT_RE.test(result)) return null;
  return { provider, result };
}

/** The connect result from the native deep link (`astraphe://connected?provider=..&result=..`). */
export function parseConnectDeepLink(url: string): OAuthReturn | null {
  try {
    const u = new URL(url);
    if (u.host !== 'connected') return null;
    return fromParams(u.searchParams);
  } catch {
    return null;
  }
}

/** The connect result from the web return (`/profile/connections?provider=..&result=..`). */
export function parseConnectReturn(params: URLSearchParams): OAuthReturn | null {
  return fromParams(params);
}

const PROVIDER_NAMES: Record<OAuthProvider, string> = { strava: 'Strava', whoop: 'WHOOP', garmin: 'Garmin' };

export type CompleteOutcome = { ok: true } | { ok: false; message: string };

/** Finish linking: the backend checks that this account started the connect. */
export async function completeProviderConnect(
  apiUrl: string,
  ret: OAuthReturn,
  headers: Record<string, string>,
  fetchFn: typeof fetch = fetch
): Promise<CompleteOutcome> {
  const name = PROVIDER_NAMES[ret.provider];
  try {
    const res = await fetchFn(`${apiUrl}/v1/sync/oauth/${ret.provider}/complete`, {
      method: 'POST',
      headers: { ...headers, 'Content-Type': 'application/json' },
      body: JSON.stringify({ result: ret.result })
    });
    if (res.ok) return { ok: true };
    const body = (await res.json().catch(() => ({}))) as { detail?: unknown };
    const detail = typeof body.detail === 'string' ? body.detail : '';
    return { ok: false, message: detail || `Couldn't finish connecting ${name}. Please try again.` };
  } catch {
    return { ok: false, message: `Couldn't finish connecting ${name}. Check your connection and try again.` };
  }
}

/**
 * Apps to list on Connected apps. A "Soon" placeholder row is a coming-soon feature, which App
 * Store review rejects (guideline 2.1, "app completeness"; 2.3.1, "hidden or undocumented
 * features"), so the native build drops coming-soon apps the user hasn't linked. The web keeps
 * them. A linked coming-soon app always stays so the user can still unlink it.
 */
export function visibleConnectApps<T extends { id: string }>(
  apps: readonly T[],
  comingSoon: ReadonlySet<string>,
  isConnected: (id: T['id']) => boolean,
  isNative: boolean
): T[] {
  if (!isNative) return [...apps];
  return apps.filter((a) => !comingSoon.has(a.id) || isConnected(a.id));
}
