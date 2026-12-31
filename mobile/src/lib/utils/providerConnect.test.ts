import { describe, expect, it, vi } from 'vitest';
import { completeProviderConnect, parseConnectDeepLink, parseConnectReturn, visibleConnectApps } from './providerConnect';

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
