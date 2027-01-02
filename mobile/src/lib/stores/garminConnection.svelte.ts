/**
 * GET /v1/sync/garmin/connection, shared: the connections page and every screen that
 * attributes Garmin data ("Garmin [device model]") read the same answer. Loaded on first use
 * and at most every few minutes after; the connections page refreshes it after a change.
 * Per signed-in user: clearUserScopedState() resets it.
 */
import { api } from '$lib/api';
import { normalizeDeviceName, type GarminConnectionInfo } from '$lib/utils/garminConnect';

const FRESH_MS = 5 * 60_000;

export class GarminConnectionState {
  /** Null until loaded. A failed load keeps the last answer. */
  info = $state.raw<GarminConnectionInfo | null>(null);
  /** The connection's device model ("unknown" reads as none). */
  deviceModel = $derived(normalizeDeviceName(this.info?.device_model));

  private _at = 0;
  private _inflight: Promise<GarminConnectionInfo | null> | null = null;
  private _gen = 0;

  /** Load unless a recent answer is cached (or `force`). Resolves to the current info. */
  load({ force = false }: { force?: boolean } = {}): Promise<GarminConnectionInfo | null> {
    if (!force && this.info && Date.now() - this._at < FRESH_MS) return Promise.resolve(this.info);
    if (this._inflight && !force) return this._inflight;
    const gen = this._gen;
    const p = api
      .get<GarminConnectionInfo>('/v1/sync/garmin/connection')
      .then((res) => {
        if (gen !== this._gen) return null; // signed out meanwhile: not this user's answer
        if (res) this.set(res);
        return res;
      })
      .finally(() => {
        if (this._inflight === p) this._inflight = null;
      });
    this._inflight = p;
    return p;
  }

  set(info: GarminConnectionInfo): void {
    this.info = info;
    this._at = Date.now();
  }

  reset(): void {
    this._gen++;
    this._inflight = null;
    this._at = 0;
    this.info = null;
  }
}

export const garminConnection = new GarminConnectionState();
