/**
 * Connected AI apps (MCP clients): which apps hold a grant to this account, what each may
 * read, and revoking them. Backs /profile/connected-apps and the consent screen.
 *
 * - Grants come from Supabase Auth's OAuth server (`auth.oauth.listGrants/revokeGrant`).
 * - Per-app sharing lives in `public.mcp_connection_settings` (RLS: owner, app session
 *   only). No row means WHOOP, Garmin and coach memory are off. Strava is never shared
 *   and coach chats never are: there's no setting for either. The MCP server and the
 *   database both enforce these (mcp-server/astraphe_mcp/sources.py and
 *   supabase/migrations/20261231223605_mcp_data_source_controls.sql).
 * - Garmin can only be turned on once `public.mcp_policy.garmin_mcp_approved` is true
 *   (set by the operator after Garmin approves MCP sharing).
 * - Verified apps come from the admin-curated `public.mcp_verified_clients` table plus the
 *   built-in/env list in oauthClientTrust.
 */
import {
  assessClientTrust,
  parseVerifiedClients,
  type VerifiedClientList,
} from '$lib/utils/oauthClientTrust';

export type ShareKey = 'share_whoop' | 'share_garmin' | 'share_memories';

export type ShareSettings = Record<ShareKey, boolean>;

export const DEFAULT_SHARE_SETTINGS: Readonly<ShareSettings> = Object.freeze({
  share_whoop: false,
  share_garmin: false,
  share_memories: false,
});

export type ConnectedApp = {
  clientId: string;
  name: string;
  website: string | null;
  grantedAt: string | null;
  verified: boolean;
  settings: ShareSettings;
};

export type ConnectedAppsState = {
  apps: ConnectedApp[];
  garminApproved: boolean;
  /** False when the sharing settings couldn't be read: the toggles mustn't be saved then. */
  settingsLoaded: boolean;
};

type QueryResult<T> = { data: T | null; error: unknown };

/** The slice of the supabase-js client this module uses (kept narrow so tests can fake it). */
export type ConnectedAppsClient = {
  auth: {
    oauth: {
      listGrants(): Promise<QueryResult<GrantLike[]>>;
      revokeGrant(options: { clientId: string }): Promise<QueryResult<unknown>>;
    };
  };
  // supabase-js's query builder is a thenable chain; typed loosely on purpose.
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  from(table: string): any;
};

type GrantLike = {
  client: { id: string; name?: string | null; uri?: string | null };
  granted_at?: string | null;
};

type SettingsRow = Partial<ShareSettings> & { client_id: string; redirect_uri?: string | null };
type VerifiedRow = { client_id?: string | null; redirect_uri?: string | null };

/** Merge admin-curated rows into the built-in/env verified list. */
export function mergeVerifiedClients(base: VerifiedClientList, rows: VerifiedRow[] | null | undefined): VerifiedClientList {
  const extra = (rows ?? []).flatMap((r) => [r.client_id ?? '', r.redirect_uri ?? '']).filter(Boolean);
  const fromDb = parseVerifiedClients(extra.join(' '), []);
  return {
    clientIds: new Set([...base.clientIds, ...fromDb.clientIds]),
    redirectUris: new Set([...base.redirectUris, ...fromDb.redirectUris]),
  };
}

/** Built-in/env verified list plus `public.mcp_verified_clients`; env-only if that read fails. */
export async function loadVerifiedClients(
  client: Pick<ConnectedAppsClient, 'from'>,
  envConfig: string | undefined
): Promise<VerifiedClientList> {
  const base = parseVerifiedClients(envConfig);
  try {
    const { data, error } = await client.from('mcp_verified_clients').select('client_id,redirect_uri');
    if (error) return base;
    return mergeVerifiedClients(base, data as VerifiedRow[]);
  } catch {
    return base;
  }
}

function toSettings(row: SettingsRow | undefined): ShareSettings {
  return {
    share_whoop: row?.share_whoop === true,
    share_garmin: row?.share_garmin === true,
    share_memories: row?.share_memories === true,
  };
}

/** Build the list shown on the screen from raw grants, settings rows and the verified list. */
export function buildConnectedApps(
  grants: GrantLike[],
  settingsRows: SettingsRow[],
  verified: VerifiedClientList
): ConnectedApp[] {
  const byClient = new Map(settingsRows.map((r) => [r.client_id, r]));
  return grants
    .filter((g) => g?.client?.id)
    .map((g) => {
      const row = byClient.get(g.client.id);
      const trust = assessClientTrust(
        { id: g.client.id, name: g.client.name },
        row?.redirect_uri ?? null,
        verified
      );
      // Without a recorded redirect URI only a client_id match can verify it.
      const verifiedApp = row?.redirect_uri ? trust.verified : verified.clientIds.has(g.client.id);
      return {
        clientId: g.client.id,
        name: g.client.name?.trim() || 'Unnamed app',
        website: g.client.uri || null,
        grantedAt: g.granted_at ?? null,
        verified: verifiedApp,
        settings: toSettings(row),
      };
    })
    .sort((a, b) => (b.grantedAt ?? '').localeCompare(a.grantedAt ?? ''));
}

export async function loadConnectedApps(
  client: ConnectedAppsClient,
  envVerifiedConfig: string | undefined
): Promise<ConnectedAppsState> {
  const { data: grants, error } = await client.auth.oauth.listGrants();
  if (error) throw error instanceof Error ? error : new Error('Could not load connected apps');

  const [settingsRes, verified, policyRes] = await Promise.all([
    Promise.resolve(
      client.from('mcp_connection_settings').select('client_id,share_whoop,share_garmin,share_memories,redirect_uri')
    ).catch(() => ({ data: [], error: true })),
    loadVerifiedClients(client, envVerifiedConfig),
    Promise.resolve(client.from('mcp_policy').select('garmin_mcp_approved').maybeSingle()).catch(() => ({
      data: null,
      error: true,
    })),
  ]);
  const settingsLoaded = !settingsRes?.error;
  const rows = settingsLoaded ? ((settingsRes?.data ?? []) as SettingsRow[]) : [];
  return {
    apps: buildConnectedApps(grants ?? [], rows, verified),
    garminApproved: !policyRes?.error && policyRes?.data?.garmin_mcp_approved === true,
    settingsLoaded,
  };
}

/** Save one connection's sharing settings (creates the row on first change). */
export async function saveShareSettings(
  client: Pick<ConnectedAppsClient, 'from'>,
  userId: string,
  clientId: string,
  settings: ShareSettings
): Promise<void> {
  const { error } = await client
    .from('mcp_connection_settings')
    .upsert({ user_id: userId, client_id: clientId, ...settings }, { onConflict: 'user_id,client_id' });
  if (error) throw new Error("Couldn't save that change");
}

/**
 * Record a just-approved connection with everything optional off (what the consent screen
 * promised, also when a leftover row from an earlier grant to the same client exists) and
 * the redirect URI the consent screen showed. Best effort, and gives up after `timeoutMs`
 * so a stalled request can't hold up the redirect back to the app.
 */
export async function recordApprovedConnection(
  client: Pick<ConnectedAppsClient, 'from'>,
  userId: string,
  clientId: string,
  redirectUri: string | null,
  timeoutMs = 3000
): Promise<void> {
  const write = (async () => {
    try {
      await client
        .from('mcp_connection_settings')
        .upsert(
          { user_id: userId, client_id: clientId, redirect_uri: redirectUri, ...DEFAULT_SHARE_SETTINGS },
          { onConflict: 'user_id,client_id' }
        );
    } catch {
      // If this fails, a leftover row could keep old choices; the list screen shows them.
    }
  })();
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<void>((resolve) => {
    timer = setTimeout(resolve, timeoutMs);
  });
  await Promise.race([write, timeout]);
  clearTimeout(timer);
}

/** Revoke the app's grant (ends its sessions and refresh tokens), then drop its settings. */
export async function revokeConnectedApp(
  client: ConnectedAppsClient,
  userId: string,
  clientId: string
): Promise<void> {
  const { error } = await client.auth.oauth.revokeGrant({ clientId });
  if (error) throw error instanceof Error ? error : new Error("Couldn't disconnect this app");
  try {
    await client.from('mcp_connection_settings').delete().eq('user_id', userId).eq('client_id', clientId);
  } catch {
    // The grant is gone; a leftover settings row only matters if the user reconnects.
  }
}
