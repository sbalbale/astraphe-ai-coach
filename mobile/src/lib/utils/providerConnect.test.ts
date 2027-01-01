import { describe, expect, it, vi } from 'vitest';
import {
  completeProviderConnect,
  connectDeepLinkPath,
  connectErrorMessage,
  isConnectFailure,
  parseConnectDeepLink,
  parseConnectReturn,
  visibleConnectApps
} from './providerConnect';

const CODE = 'abcDEF123_-xyz0987654321';

describe('parseConnectDeepLink', () => {
  it('reads provider and result from the native deep link', () => {
    expect(parseConnectDeepLink(`astraphe://connected?provider=strava&result=${CODE}`)).toEqual({
      provider: 'strava',
      result: CODE
    });
    expect(parseConnectDeepLink(`astraphe://connected?provider=whoop&result=${CODE}`)?.provider).toBe('whoop');
    // Official Garmin (OAuth2 PKCE) returns the same way.
    expect(parseConnectDeepLink(`astraphe://connected?provider=garmin&result=${CODE}`)?.provider).toBe('garmin');
  });

  it('ignores other links, providers and malformed codes', () => {
    expect(parseConnectDeepLink(`astraphe://other?provider=strava&result=${CODE}`)).toBeNull();
    expect(parseConnectDeepLink(`astraphe://connected?provider=polar&result=${CODE}`)).toBeNull();
    expect(parseConnectDeepLink('astraphe://connected?provider=strava&status=success')).toBeNull();
    expect(parseConnectDeepLink('astraphe://connected?provider=strava&result=a<b>')).toBeNull();
    expect(parseConnectDeepLink('not a url')).toBeNull();
  });
});

describe('parseConnectReturn', () => {
  it('reads the web return query', () => {
    expect(parseConnectReturn(new URLSearchParams(`provider=whoop&result=${CODE}`))).toEqual({
      provider: 'whoop',
      result: CODE
    });
    expect(parseConnectReturn(new URLSearchParams('provider=whoop&status=success'))).toBeNull();
  });
});

describe('connect errors', () => {
  it('reads error codes for every provider', () => {
    expect(parseConnectReturn(new URLSearchParams('provider=garmin&error=cancelled'))).toEqual({ provider: 'garmin', error: 'cancelled' });
    expect(parseConnectReturn(new URLSearchParams('provider=whoop&error=expired'))).toEqual({ provider: 'whoop', error: 'expired' });
    expect(parseConnectReturn(new URLSearchParams('provider=strava&error=failed'))).toEqual({ provider: 'strava', error: 'failed' });
  });
  it('reads an unknown code as failed and an unknown provider as none', () => {
    expect(parseConnectReturn(new URLSearchParams('provider=garmin&error=access_denied'))).toEqual({ provider: 'garmin', error: 'failed' });
    expect(parseConnectReturn(new URLSearchParams('provider=polar&error=cancelled'))).toEqual({ provider: null, error: 'cancelled' });
    expect(parseConnectReturn(new URLSearchParams('error=expired'))).toEqual({ provider: null, error: 'expired' });
  });
  it('prefers a valid result over an error', () => {
    const ret = parseConnectReturn(new URLSearchParams(`provider=garmin&result=${CODE}&error=failed`));
    expect(ret).toEqual({ provider: 'garmin', result: CODE });
    expect(isConnectFailure(ret!)).toBe(false);
  });
  it('reads errors from the native deep link', () => {
    const ret = parseConnectDeepLink('astraphe://connected?provider=whoop&error=cancelled');
    expect(ret).toEqual({ provider: 'whoop', error: 'cancelled' });
    expect(isConnectFailure(ret!)).toBe(true);
  });
  it('has a friendly message for each code', () => {
    expect(connectErrorMessage({ provider: 'garmin', error: 'cancelled' })).toBe('You cancelled connecting Garmin. Nothing was linked.');
    expect(connectErrorMessage({ provider: 'whoop', error: 'expired' })).toBe('The link to connect WHOOP expired. Please try again.');
    expect(connectErrorMessage({ provider: 'garmin', error: 'failed' })).toBe("Couldn't connect Garmin. Please try again.");
    expect(connectErrorMessage({ provider: null, error: 'failed' })).toBe("Couldn't finish connecting. Please try again.");
    expect(connectErrorMessage({ provider: null, error: 'cancelled' })).toMatch(/cancelled/);
  });
});

describe('connectDeepLinkPath (cold start routing)', () => {
  it('routes a connect result to the connections page', () => {
    expect(connectDeepLinkPath(`astraphe://connected?provider=garmin&result=${CODE}`)).toBe(
      `/profile/connections?provider=garmin&result=${CODE}`
    );
  });
  it('routes a connect error to the connections page', () => {
    expect(connectDeepLinkPath('astraphe://connected?provider=whoop&error=expired')).toBe(
      '/profile/connections?provider=whoop&error=expired'
    );
    expect(connectDeepLinkPath('astraphe://connected?error=weird')).toBe('/profile/connections?error=failed');
  });
  it('passes on only validated values', () => {
    const path = connectDeepLinkPath('astraphe://connected?provider=garmin&error=cancelled&next=https://evil.example');
    expect(path).toBe('/profile/connections?provider=garmin&error=cancelled');
  });
  it('ignores other links', () => {
    expect(connectDeepLinkPath('astraphe://auth/callback?code=abc')).toBeNull();
    expect(connectDeepLinkPath('https://connected/?provider=garmin&error=failed')).toBeNull();
    expect(connectDeepLinkPath('astraphe://connected?provider=garmin&status=success')).toBeNull();
    expect(connectDeepLinkPath('not a url')).toBeNull();
  });
});

describe('completeProviderConnect', () => {
  it('posts the result code with the auth headers', async () => {
    const fetchFn = vi.fn(async () => new Response(JSON.stringify({ status: 'success' }), { status: 200 }));
    const out = await completeProviderConnect(
      'https://api.example',
      { provider: 'strava', result: CODE },
      { Authorization: 'Bearer t' },
      fetchFn as unknown as typeof fetch
    );
    expect(out).toEqual({ ok: true });
    const [url, init] = fetchFn.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('https://api.example/v1/sync/oauth/strava/complete');
    expect(init.method).toBe('POST');
    expect((init.headers as Record<string, string>).Authorization).toBe('Bearer t');
    expect(JSON.parse(String(init.body))).toEqual({ result: CODE });
  });

  it('shows the server message when another account started the connect', async () => {
    const fetchFn = vi.fn(
      async () =>
        new Response(JSON.stringify({ detail: 'This connection was started from a different account.' }), {
          status: 403
        })
    );
    const out = await completeProviderConnect('https://api.example', { provider: 'whoop', result: CODE }, {}, fetchFn as unknown as typeof fetch);
    expect(out).toEqual({ ok: false, message: 'This connection was started from a different account.' });
  });

  it('falls back to a generic message on network errors', async () => {
    const fetchFn = vi.fn(async () => {
      throw new TypeError('offline');
    });
    const out = await completeProviderConnect('https://api.example', { provider: 'whoop', result: CODE }, {}, fetchFn as unknown as typeof fetch);
    expect(out.ok).toBe(false);
  });
});

describe('visibleConnectApps', () => {
  const APPS = [{ id: 'whoop' }, { id: 'strava' }, { id: 'apple' }] as const;
  const SOON: ReadonlySet<string> = new Set(['strava', 'apple']);

  it('keeps every app on the web, Soon rows included', () => {
    expect(visibleConnectApps(APPS, SOON, () => false, false).map((a) => a.id)).toEqual(['whoop', 'strava', 'apple']);
  });

  it('drops unlinked coming-soon apps in the native build', () => {
    expect(visibleConnectApps(APPS, SOON, () => false, true).map((a) => a.id)).toEqual(['whoop']);
  });

  it('keeps a linked coming-soon app in the native build so it can be unlinked', () => {
    expect(visibleConnectApps(APPS, SOON, (id) => id === 'strava', true).map((a) => a.id)).toEqual(['whoop', 'strava']);
  });
});
