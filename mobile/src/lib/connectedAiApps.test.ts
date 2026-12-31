import { describe, expect, it, vi } from 'vitest';
import {
  buildConnectedApps,
  loadConnectedApps,
  loadVerifiedClients,
  mergeVerifiedClients,
  recordApprovedConnection,
  revokeConnectedApp,
  saveShareSettings,
  type ConnectedAppsClient,
} from './connectedAiApps';
import { parseVerifiedClients } from './utils/oauthClientTrust';

type Tables = Record<string, { data: unknown; error: unknown }>;

/** Minimal thenable query builder: every chain method returns itself; awaiting gives the table result. */
function fakeClient(tables: Tables, grants: unknown[] = [], grantsError: unknown = null) {
  const calls: { table: string; method: string; args: unknown[] }[] = [];
  const from = vi.fn((table: string) => {
    const result = tables[table] ?? { data: null, error: { message: 'missing' } };
    const builder: Record<string, unknown> = {};
    for (const method of ['select', 'upsert', 'delete', 'eq', 'maybeSingle']) {
      builder[method] = (...args: unknown[]) => {
        calls.push({ table, method, args });
        return builder;
      };
    }
    builder.then = (resolve: (v: unknown) => unknown, reject: (e: unknown) => unknown) =>
      Promise.resolve(result).then(resolve, reject);
    return builder;
  });
  const revokeGrant = vi.fn(async (): Promise<{ data: unknown; error: unknown }> => ({ data: {}, error: null }));
  const client = {
    auth: { oauth: { listGrants: vi.fn(async () => ({ data: grants, error: grantsError })), revokeGrant } },
    from,
  } as unknown as ConnectedAppsClient;
  return { client, calls, revokeGrant };
}

const CLAUDE_REDIRECT = 'https://claude.ai/api/mcp/auth_callback';

describe('buildConnectedApps', () => {
  const verified = parseVerifiedClients('trusted-id');

  it('defaults every optional source to off without a settings row', () => {
    const [app] = buildConnectedApps([{ client: { id: 'c1', name: 'Some app' } }], [], verified);
    expect(app.settings).toEqual({ share_whoop: false, share_garmin: false, share_memories: false });
    expect(app.verified).toBe(false);
  });

  it('verifies by recorded redirect URI or by client_id', () => {
    const apps = buildConnectedApps(
      [
        { client: { id: 'dcr-1', name: 'Claude' }, granted_at: '2026-12-01T00:00:00Z' },
        { client: { id: 'trusted-id', name: 'Hand registered' }, granted_at: '2026-12-02T00:00:00Z' },
        { client: { id: 'evil', name: 'Claude' }, granted_at: '2026-12-03T00:00:00Z' },
      ],
      [
        { client_id: 'dcr-1', redirect_uri: CLAUDE_REDIRECT, share_whoop: true },
        { client_id: 'evil', redirect_uri: 'https://evil.example/cb' },
      ],
      verified
    );
    const byId = Object.fromEntries(apps.map((a) => [a.clientId, a]));
    expect(byId['dcr-1'].verified).toBe(true);
    expect(byId['dcr-1'].settings.share_whoop).toBe(true);
    expect(byId['trusted-id'].verified).toBe(true);
    expect(byId['evil'].verified).toBe(false);
    // Newest first.
    expect(apps.map((a) => a.clientId)).toEqual(['evil', 'trusted-id', 'dcr-1']);
  });

  it('only treats literal true as shared', () => {
    const [app] = buildConnectedApps(
      [{ client: { id: 'c1', name: 'x' } }],
      [{ client_id: 'c1', share_memories: 'true' as unknown as boolean }],
      verified
    );
    expect(app.settings.share_memories).toBe(false);
  });
});

describe('verified clients', () => {
  it('merges admin-curated rows, keeping only https redirect URIs', () => {
    const merged = mergeVerifiedClients(parseVerifiedClients(undefined), [
      { client_id: 'abc', redirect_uri: null },
      { client_id: null, redirect_uri: 'https://chat.example.com/cb' },
      { client_id: null, redirect_uri: 'http://insecure.example.com/cb' },
    ]);
    expect(merged.clientIds.has('abc')).toBe(true);
    expect(merged.redirectUris.has('https://chat.example.com/cb')).toBe(true);
    expect(merged.redirectUris.has('http://insecure.example.com/cb')).toBe(false);
    expect(merged.redirectUris.has(CLAUDE_REDIRECT)).toBe(true);
  });

  it('falls back to the built-in list when the table read fails', async () => {
    const { client } = fakeClient({ mcp_verified_clients: { data: null, error: { message: 'boom' } } });
    const list = await loadVerifiedClients(client, undefined);
    expect([...list.redirectUris]).toEqual([CLAUDE_REDIRECT]);
  });
});

describe('loadConnectedApps', () => {
  it('combines grants, settings, verified list and the Garmin policy', async () => {
    const { client } = fakeClient(
      {
        mcp_connection_settings: { data: [{ client_id: 'c1', share_garmin: true }], error: null },
        mcp_verified_clients: { data: [{ client_id: 'c1' }], error: null },
        mcp_policy: { data: { garmin_mcp_approved: false }, error: null },
      },
      [{ client: { id: 'c1', name: 'Claude' }, granted_at: '2026-12-01T00:00:00Z' }]
    );
    const state = await loadConnectedApps(client, undefined);
    expect(state.garminApproved).toBe(false);
    expect(state.settingsLoaded).toBe(true);
    expect(state.apps).toHaveLength(1);
    expect(state.apps[0].verified).toBe(true);
    expect(state.apps[0].settings.share_garmin).toBe(true);
  });

  it('shows everything off when settings fail to load', async () => {
    const { client } = fakeClient(
      { mcp_connection_settings: { data: null, error: { message: 'x' } } },
      [{ client: { id: 'c1', name: 'App' } }]
    );
    const state = await loadConnectedApps(client, undefined);
    expect(state.apps[0].settings).toEqual({ share_whoop: false, share_garmin: false, share_memories: false });
    expect(state.garminApproved).toBe(false);
    expect(state.settingsLoaded).toBe(false);
  });

  it('throws when the grant list fails', async () => {
    const { client } = fakeClient({}, [], new Error('nope'));
    await expect(loadConnectedApps(client, undefined)).rejects.toThrow('nope');
  });
});

describe('writes', () => {
  it('upserts share settings for the user and client', async () => {
    const { client, calls } = fakeClient({ mcp_connection_settings: { data: null, error: null } });
    await saveShareSettings(client, 'u1', 'c1', { share_whoop: true, share_garmin: false, share_memories: false });
    const upsert = calls.find((c) => c.method === 'upsert');
    expect(upsert?.args[0]).toEqual({ user_id: 'u1', client_id: 'c1', share_whoop: true, share_garmin: false, share_memories: false });
    expect(upsert?.args[1]).toEqual({ onConflict: 'user_id,client_id' });
  });

  it('reports a failed save', async () => {
    const { client } = fakeClient({ mcp_connection_settings: { data: null, error: { message: 'rls' } } });
    await expect(
      saveShareSettings(client, 'u1', 'c1', { share_whoop: true, share_garmin: false, share_memories: false })
    ).rejects.toThrow();
  });

  it('records an approved connection with every optional source reset to off', async () => {
    const { client, calls } = fakeClient({ mcp_connection_settings: { data: null, error: null } });
    await recordApprovedConnection(client, 'u1', 'c1', CLAUDE_REDIRECT);
    const upsert = calls.find((c) => c.method === 'upsert');
    expect(upsert?.args[0]).toEqual({
      user_id: 'u1', client_id: 'c1', redirect_uri: CLAUDE_REDIRECT,
      share_whoop: false, share_garmin: false, share_memories: false,
    });
    expect(upsert?.args[1]).toEqual({ onConflict: 'user_id,client_id' });
  });

  it('does not wait on a stalled write past the timeout', async () => {
    const stalled = {
      from: () => ({ upsert: () => new Promise(() => {}) }),
    } as unknown as ConnectedAppsClient;
    const started = Date.now();
    await recordApprovedConnection(stalled, 'u1', 'c1', null, 20);
    expect(Date.now() - started).toBeLessThan(1000);
  });

  it('revokes the grant, then deletes the settings row', async () => {
    const { client, calls, revokeGrant } = fakeClient({ mcp_connection_settings: { data: null, error: null } });
    await revokeConnectedApp(client, 'u1', 'c1');
    expect(revokeGrant).toHaveBeenCalledWith({ clientId: 'c1' });
    expect(calls.filter((c) => c.method === 'eq').map((c) => c.args)).toEqual([
      ['user_id', 'u1'],
      ['client_id', 'c1'],
    ]);
  });

  it('keeps the settings row when the revoke fails', async () => {
    const { client, calls, revokeGrant } = fakeClient({});
    revokeGrant.mockResolvedValueOnce({ data: null, error: new Error('denied') });
    await expect(revokeConnectedApp(client, 'u1', 'c1')).rejects.toThrow('denied');
    expect(calls.some((c) => c.method === 'delete')).toBe(false);
  });
});
