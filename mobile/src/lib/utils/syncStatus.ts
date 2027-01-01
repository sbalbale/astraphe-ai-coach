/**
 * GET /v1/sync/status marks a link that no longer syncs with `needs_reconnect` (a Garmin
 * password-login link once that login is switched off) but still reports it `connected`:
 * the row exists. The app must not show such a link as connected, so the store keeps a copy
 * where `connected` is false for it; `needs_reconnect` stays so the connections page can
 * offer "Reconnect".
 */
export function withLiveConnections<T>(status: T): T {
  const s = status as { integrations?: Record<string, unknown> } | null | undefined;
  const integrations = s?.integrations;
  if (!integrations || typeof integrations !== 'object') return status;
  let changed = false;
  const next: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(integrations)) {
    const i = v as { connected?: boolean; needs_reconnect?: boolean } | null;
    if (i && typeof i === 'object' && i.needs_reconnect === true && i.connected) {
      next[k] = { ...i, connected: false };
      changed = true;
    } else {
      next[k] = v;
    }
  }
  return changed ? ({ ...(s as object), integrations: next } as T) : status;
}
