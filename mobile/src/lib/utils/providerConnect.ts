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

/**
 * The connect didn't finish: the callback sends `?provider=<p>&error=<code>` instead of
 * `result`. Known codes are `cancelled`, `expired` and `failed`; anything else reads as
 * `failed`. `provider` is null when the callback couldn't tell (or named an unknown one).
 */
export type ConnectErrorCode = 'cancelled' | 'expired' | 'failed';

export interface OAuthFailure {
  provider: OAuthProvider | null;
  error: ConnectErrorCode;
}

export type ConnectReturn = OAuthReturn | OAuthFailure;

const RESULT_RE = /^[A-Za-z0-9_-]{8,128}$/;

function asProvider(value: string | null): OAuthProvider | null {
  return value === 'strava' || value === 'whoop' || value === 'garmin' ? value : null;
}

function asErrorCode(value: string): ConnectErrorCode {
  return value === 'cancelled' || value === 'expired' ? value : 'failed';
}

function fromParams(params: URLSearchParams): ConnectReturn | null {
  const provider = asProvider(params.get('provider'));
  const result = params.get('result');
  if (provider && result && RESULT_RE.test(result)) return { provider, result };
  const error = params.get('error');
  if (error != null) return { provider, error: asErrorCode(error) };
  return null;
}

export function isConnectFailure(ret: ConnectReturn): ret is OAuthFailure {
  return 'error' in ret;
}

/** The connect result from the native deep link (`astraphe://connected?provider=..&result=..` or `&error=..`). */
export function parseConnectDeepLink(url: string): ConnectReturn | null {
  try {
    const u = new URL(url);
    if (u.protocol !== 'astraphe:' || u.host !== 'connected') return null;
    return fromParams(u.searchParams);
  } catch {
    return null;
  }
}

/** The connect result from the web return (`/profile/connections?provider=..&result=..` or `&error=..`). */
export function parseConnectReturn(params: URLSearchParams): ConnectReturn | null {
  return fromParams(params);
}

/**
 * Where a `astraphe://connected?...` deep link should open the app. The connections page
 * finishes the link, but it only listens while it is open: on a cold start (the app was
 * closed while the user was on the provider's page) the root layout routes the link here.
 * Only validated values are passed on. Null for any other link.
 */
export function connectDeepLinkPath(url: string): string | null {
  const ret = parseConnectDeepLink(url);
  if (!ret) return null;
  const qs = new URLSearchParams();
  if (ret.provider) qs.set('provider', ret.provider);
  if (isConnectFailure(ret)) qs.set('error', ret.error);
  else qs.set('result', ret.result);
  return `/profile/connections?${qs}`;
}

const PROVIDER_NAMES: Record<OAuthProvider, string> = { strava: 'Strava', whoop: 'WHOOP', garmin: 'Garmin' };

/** What to tell the user when the provider's consent page didn't link the account. */
export function connectErrorMessage(ret: OAuthFailure): string {
  const name = ret.provider ? PROVIDER_NAMES[ret.provider] : null;
  switch (ret.error) {
    case 'cancelled':
      return name ? `You cancelled connecting ${name}. Nothing was linked.` : 'You cancelled the connection. Nothing was linked.';
    case 'expired':
      return name ? `The link to connect ${name} expired. Please try again.` : 'The connection link expired. Please try again.';
    default:
      return name ? `Couldn't connect ${name}. Please try again.` : "Couldn't finish connecting. Please try again.";
  }
}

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
