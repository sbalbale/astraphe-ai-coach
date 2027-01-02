import { describe, expect, it } from 'vitest';
import { withLiveConnections } from './syncStatus';

describe('withLiveConnections', () => {
  it("doesn't show a link that needs reconnecting as connected", () => {
    const status = {
      integrations: {
        garmin: { connected: true, needs_reconnect: true, auth_method: 'credential' },
        whoop: { connected: true }
      }
    };
    const out = withLiveConnections(status);
    expect(out.integrations.garmin).toEqual({ connected: false, needs_reconnect: true, auth_method: 'credential' });
    expect(out.integrations.whoop).toBe(status.integrations.whoop);
    // The response itself is left alone.
    expect(status.integrations.garmin.connected).toBe(true);
  });

  it('returns the same object when nothing changes', () => {
    const status = { integrations: { garmin: { connected: true, needs_reconnect: false } } };
    expect(withLiveConnections(status)).toBe(status);
    expect(withLiveConnections(null)).toBeNull();
    expect(withLiveConnections({})).toEqual({});
  });
});
