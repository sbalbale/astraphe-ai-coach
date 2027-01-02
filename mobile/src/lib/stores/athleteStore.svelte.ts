import { api } from '../api';
import { ApiError } from '../apiError';
import { authStore } from './authStore.svelte';
import {
  calculateSleepScore,
  calculateRecoveryScore,
  currentRecoveryState,
  firstPositiveFiniteNumber,
  mergeBiometricsRefresh
} from '../utils/biometrics';
import { reportError } from '$lib/clientLog';
import { groupByLocalDay, indexByDate } from '../utils/localDay';
import { sameData } from '../utils/sameData';
import { withLiveConnections } from '../utils/syncStatus';
import { unlinkDeletedData } from '../utils/connectionAvailability';

const CACHE_KEY = 'astraphe:athlete-cache:v2';
const CACHE_TTL_MS = 24 * 60 * 60 * 1000;

type CachePayload = {
  athleteId: string;
  savedAt: number;
  ctl: number;
  atl: number;
  tsb: number;
  readiness: number;
  hrv: number;
  sleep: number;
  recent_tss: number;
  days_on_platform: number;
  profile: any;
  syncStatus: any;
  metrics: any;
  biometrics: any;
  plan: any;
  workouts: any[];
};

function loadCache(athleteId: string | null): CachePayload | null {
  if (typeof localStorage === 'undefined' || !athleteId) return null;
  try {
    const raw = localStorage.getItem(CACHE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as CachePayload;
    if (parsed.athleteId !== athleteId) return null;
    if (Date.now() - parsed.savedAt > CACHE_TTL_MS) return null;
    return parsed;
  } catch {
    return null;
  }
}

function saveCache(payload: CachePayload): void {
  if (typeof localStorage === 'undefined') return;
  try {
    localStorage.setItem(CACHE_KEY, JSON.stringify(payload));
  } catch {
    // QuotaExceededError or serialization failure — degrade silently.
  }
}

function clearCache(): void {
  if (typeof localStorage === 'undefined') return;
  try {
    localStorage.removeItem(CACHE_KEY);
  } catch {
    // ignore
  }
}

/** The endpoints a refresh reads, each with its own staleness window. */
export type Endpoint = 'state' | 'profile' | 'sync' | 'metrics' | 'biometrics' | 'plan' | 'workouts';
const ENDPOINTS: readonly Endpoint[] = ['state', 'profile', 'sync', 'metrics', 'biometrics', 'plan', 'workouts'];

/**
 * How long a background (SWR) refresh trusts each endpoint's last answer. Navigation calls
 * fetchAll() on almost every screen; with one 60 s window for everything, any navigation a
 * minute after the last one re-sent all seven requests (incl. 200 workouts and 60 days of
 * biometrics). New data arrives through forced refreshes (add/edit workout, sleep, "Check
 * again", pull-to-refresh), which always fetch everything.
 */
export const STALE_AFTER_MS: Readonly<Record<Endpoint, number>> = {
  state: 60_000,
  metrics: 2 * 60_000,
  biometrics: 2 * 60_000,
  profile: 5 * 60_000,
  sync: 5 * 60_000,
  plan: 5 * 60_000,
  workouts: 5 * 60_000
};

/** A failed endpoint is retried by the next navigation after this long (the old flat window). */
const RETRY_FAILED_AFTER_MS = 60_000;

/** Writing the cache stringifies the whole store; do it when the main thread is idle. */
const PERSIST_IDLE_TIMEOUT_MS = 2000;
const PERSIST_FALLBACK_DELAY_MS = 250;
/** An unchanged state is still rewritten after this long, so the cache's 24 h TTL keeps moving. */
const CACHE_REWRITE_AFTER_MS = 60 * 60_000;

type Settled<F extends (...a: any[]) => Promise<unknown>> = PromiseSettledResult<Awaited<ReturnType<F>>>;
/** Tier 2 requests in flight, and the profile-write count when they started. */
type Tier2Request = {
  profileWrites: number;
  /** The tier 2 endpoints actually requested (the rest resolve to null). */
  requested: ReadonlySet<Endpoint>;
  results: Promise<
    [
      Settled<typeof api.getAthleteMetrics>,
      Settled<typeof api.getBiometricsPage>,
      Settled<typeof api.getPlan>,
      Settled<typeof api.getCompletedWorkouts>
    ]
  >;
};

export class AthleteState {
  ctl = $state(0);
  atl = $state(0);
  tsb = $state(0);
  readiness = $state(0);
  hrv = $state(0);
  sleep = $state(0);
  recent_tss = $state(0);
  days_on_platform = $state(0);

  // Datasets. `$state.raw`: each is always replaced wholesale, never mutated in place, so
  // deep proxies only cost time (every read of a row went through a Proxy trap, including
  // the structural compare in assignIfChanged).
  metrics = $state.raw<any>(null);
  biometrics = $state.raw<any>(null);
  plan = $state.raw<any>(null);
  profile = $state.raw<any>(null);
  workouts = $state.raw<any[]>([]);
  /** Device UTC offset, re-read on every fetchAll() (i.e. navigation); keys the day buckets. */
  tzOffset = $state(typeof Date === 'function' ? new Date().getTimezoneOffset() : 0);
  /** Workouts grouped by device-local start day (newest first within a day, like `workouts`). */
  workoutsByLocalDay = $derived.by(() => {
    void this.tzOffset; // local days move when the device's time zone does
    return groupByLocalDay<any>(this.workouts);
  });
  /** Biometrics series rows by `date` (YYYY-MM-DD). */
  biometricsByDate = $derived(indexByDate<any>(this.biometrics?.series));
  syncStatus = $state.raw<any>(null);
  loading = $state(false);
  initialLoadDone = $state(false);
  biometricsLoadingMore = $state(false);
  /**
   * The biometrics request failed and there's no series to show (none loaded or cached).
   * Screens then say it didn't load, not "No data" / "hasn't synced yet" (AST-33).
   */
  biometricsLoadFailed = $state(false);
  /**
   * When the athlete's data last changed as far as the store knows: a full load finished
   * (app start, forced refresh after logging a workout/sleep, "Check again"), a background
   * refresh brought back different workouts/biometrics/metrics, or a write elsewhere
   * (delete, provider connect, coach tool) invalidated it. Lets screens with their own cached,
   * derived data (the dashboard AI summary) tell whether it predates new data. Not reactive.
   */
  dataChangedAt = 0;
  /** True once every older workout has been loaded (see ensureWorkoutsFrom). */
  workoutsComplete = $state(false);
  private _workoutsLoadingMore: Promise<void> | null = null;

  // Non-reactive dedup flag so two simultaneous fetchAll() calls don't trigger
  // duplicate background refreshes (layout effect + dashboard onMount fire in quick succession).
  private _refreshing = false;
  // When each endpoint was last requested (0 = never / after hydrating from cache).
  private _fetchedAt: Record<Endpoint, number> = emptyFetchedAt();
  // Pending idle-scheduled cache write (see schedulePersist).
  private _persistFor: string | null = null;
  private _persistHandle: { cancel: () => void } | null = null;
  private _flushListening = false;
  // Bumped by reset() (sign-out / user switch). Every async step captures it and drops
  // its result if it changed, so a slow response for the previous user can never land
  // in the store (or the cache) after someone else signs in on the same device.
  private _gen = 0;
  // A forced refresh requested while a load was running (e.g. after adding a workout).
  private _forceQueued = false;
  // Bumped by every profile save. A refresh that started before a save must not
  // overwrite what the save just stored (a just-saved weight appeared to revert).
  private _profileWrites = 0;

  /** Endpoints whose last answer is older than their staleness window. */
  dueEndpoints(now = Date.now()): Endpoint[] {
    return ENDPOINTS.filter((e) => this.fetchable(e) && now - this._fetchedAt[e] > STALE_AFTER_MS[e]);
  }

  /** Legacy /v1/plan is premium-only: free accounts never send it, so it's never "fetched". */
  private fetchable(e: Endpoint): boolean {
    return e !== 'plan' || authStore.premium;
  }

  private markFetched(endpoints: Iterable<Endpoint>, at = Date.now()): void {
    for (const e of endpoints) if (this.fetchable(e)) this._fetchedAt[e] = at;
  }

  /**
   * Data changed behind the store's back (a write it didn't make through fetchAll): mark
   * those endpoints stale, mark the data changed (dashboard summary refetches), and refresh
   * them now in the background.
   */
  invalidate(endpoints: Iterable<Endpoint>): void {
    for (const e of endpoints) this._fetchedAt[e] = 0;
    this.dataChangedAt = Date.now();
    if (this.loading) this._forceQueued = true;
    else if (this.initialLoadDone) void this.fetchAll();
  }

  /**
   * Apply a sync-status response read outside fetchAll (the Connections screen). With
   * `connected`, a provider was just linked and is backfilling: workouts, biometrics and
   * metrics are invalidated so they're refreshed now, not when their windows run out.
   */
  applySyncStatus(syncData: any, { connected = false }: { connected?: boolean } = {}): void {
    if (!syncData) return;
    this.markFetched(['sync']);
    this.assignIfChanged('syncStatus', withLiveConnections(syncData));
    const athleteId = authStore.user?.id ?? null;
    if (athleteId) this.persistCurrent(athleteId);
    if (connected) this.invalidate(['state', 'metrics', 'biometrics', 'workouts']);
  }

  /** A request failed: let the next navigation retry it after RETRY_FAILED_AFTER_MS, not its full window. */
  private markFailed(endpoint: Endpoint, now = Date.now()): void {
    this._fetchedAt[endpoint] = Math.min(this._fetchedAt[endpoint], now - STALE_AFTER_MS[endpoint] + RETRY_FAILED_AFTER_MS);
  }

  /**
   * Assign `next` to an object/array field only when it differs structurally, so an
   * unchanged refresh keeps the field's identity and dependent `$derived`s don't rerun.
   * Returns true when the field changed.
   */
  private assignIfChanged<K extends 'metrics' | 'biometrics' | 'plan' | 'profile' | 'syncStatus' | 'workouts'>(
    key: K,
    next: this[K]
  ): boolean {
    if (sameData(this[key], next)) return false;
    // New training data from a refresh (not the first fill): anything derived server-side
    // from it, like the dashboard summary, is out of date.
    if ((key === 'workouts' || key === 'biometrics' || key === 'metrics') && this.initialLoadDone && this[key] != null) {
      this.dataChangedAt = Date.now();
    }
    this[key] = next;
    return true;
  }

  /** True when the store still belongs to the run that captured `gen`. */
  private current(gen: number): boolean {
    return gen === this._gen;
  }

  update(data: Partial<AthleteState>) {
    if (data.ctl !== undefined) this.ctl = data.ctl;
    if (data.atl !== undefined) this.atl = data.atl;
    if (data.tsb !== undefined) this.tsb = data.tsb;
    if (data.readiness !== undefined) this.readiness = data.readiness;
    if (data.hrv !== undefined) this.hrv = data.hrv;
    if (data.sleep !== undefined) this.sleep = data.sleep;
    if (data.recent_tss !== undefined) this.recent_tss = data.recent_tss;
    if (data.days_on_platform !== undefined) this.days_on_platform = data.days_on_platform;
  }

  reset() {
    this._gen++;
    this.loading = false;
    this._refreshing = false;
    this._fetchedAt = emptyFetchedAt();
    this.dataChangedAt = 0;
    this.cancelPersist();
    this._lastWritten = null;
    this._forceQueued = false;
    this.biometricsLoadingMore = false;
    this.biometricsLoadFailed = false;
    this.ctl = 0;
    this.atl = 0;
    this.tsb = 0;
    this.readiness = 0;
    this.hrv = 0;
    this.sleep = 0;
    this.recent_tss = 0;
    this.days_on_platform = 0;
    this.metrics = null;
    this.biometrics = null;
    this.plan = null;
    this.profile = null;
    this.workouts = [];
    this.workoutsComplete = false;
    this.syncStatus = null;
    this.initialLoadDone = false;
    clearCache();
  }

  private hydrateFromCache(athleteId: string | null): boolean {
    if (this.initialLoadDone) return false;
    const cached = loadCache(athleteId);
    if (!cached) return false;

    this.update({
      ctl: cached.ctl ?? 0,
      atl: cached.atl ?? 0,
      tsb: cached.tsb ?? 0,
      readiness: cached.readiness ?? 0,
      hrv: cached.hrv ?? 0,
      sleep: cached.sleep ?? 0,
      recent_tss: cached.recent_tss ?? 0,
      days_on_platform: cached.days_on_platform ?? 0,
    });
    if (cached.profile) this.profile = cached.profile;
    if (cached.syncStatus) this.syncStatus = withLiveConnections(cached.syncStatus);
    if (cached.metrics) this.metrics = cached.metrics;
    if (cached.biometrics) this.biometrics = cached.biometrics;
    if (cached.plan) this.plan = cached.plan;
    if (Array.isArray(cached.workouts)) this.workouts = cached.workouts;

    this.initialLoadDone = true;
    console.log('[AthleteStore] Hydrated from cache (age=' + Math.round((Date.now() - cached.savedAt) / 1000) + 's)');
    return true;
  }

  /**
   * Write the cache soon, off the hot path: coalesces every write requested before the
   * browser is next idle into one `JSON.stringify` + `localStorage.setItem`. Flushed
   * immediately when the page is hidden or unloaded, so nothing is lost on app switch.
   */
  private persistCurrent(athleteId: string): void {
    if (!athleteId) return;
    this._persistFor = athleteId;
    this.listenForFlush();
    if (this._persistHandle) return;
    this._persistHandle = scheduleIdle(() => {
      this._persistHandle = null;
      this.flushPersist();
    });
  }

  /** Write a pending cache update now (no-op when nothing is pending). */
  flushPersist(): void {
    const athleteId = this._persistFor;
    this._persistFor = null;
    if (this._persistHandle) {
      this._persistHandle.cancel();
      this._persistHandle = null;
    }
    if (athleteId) this.writeCache(athleteId);
  }

  private cancelPersist(): void {
    this._persistFor = null;
    this._persistHandle?.cancel();
    this._persistHandle = null;
  }

  private listenForFlush(): void {
    if (this._flushListening || typeof window === 'undefined') return;
    this._flushListening = true;
    const flush = () => this.flushPersist();
    window.addEventListener('pagehide', flush);
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'hidden') flush();
        // Back from the background: the device may have changed time zone (travel, DST),
        // and screens like Strain never call fetchAll(), so re-key the day buckets here too.
        else this.syncTzOffset();
      });
    }
  }

  /** Re-read the device UTC offset; the day buckets rebuild when it changed. */
  syncTzOffset(): void {
    const offset = new Date().getTimezoneOffset();
    if (offset !== this.tzOffset) this.tzOffset = offset;
  }

  constructor() {
    this.listenForFlush();
  }

  /** What the last cache write contained, by identity (see writeCache). */
  private _lastWritten: { athleteId: string; at: number; parts: unknown[] } | null = null;

  private cacheParts(): unknown[] {
    return [
      this.ctl, this.atl, this.tsb, this.readiness, this.hrv, this.sleep, this.recent_tss, this.days_on_platform,
      this.profile, this.syncStatus, this.metrics, this.biometrics, this.plan, this.workouts
    ];
  }

  private writeCache(athleteId: string): void {
    // Never write a cache for anyone but the signed-in user.
    if (!athleteId || authStore.user?.id !== athleteId) return;
    // Every field is replaced (never mutated in place), and a refresh that brings back the
    // same data keeps each field's identity (assignIfChanged). So when every part is the
    // same reference/value as at the last write, the cache already holds this exact state:
    // skip the stringify, unless the entry is getting old (keep the 24 h TTL moving).
    const parts = this.cacheParts();
    const last = this._lastWritten;
    if (
      last &&
      last.athleteId === athleteId &&
      Date.now() - last.at < CACHE_REWRITE_AFTER_MS &&
      parts.every((p, i) => Object.is(p, last.parts[i]))
    ) {
      return;
    }
    this._lastWritten = { athleteId, at: Date.now(), parts };
    saveCache({
      athleteId,
      savedAt: Date.now(),
      ctl: this.ctl,
      atl: this.atl,
      tsb: this.tsb,
      readiness: this.readiness,
      hrv: this.hrv,
      sleep: this.sleep,
      recent_tss: this.recent_tss,
      days_on_platform: this.days_on_platform,
      profile: this.profile,
      syncStatus: this.syncStatus,
      metrics: this.metrics,
      biometrics: this.biometrics,
      plan: this.plan,
      workouts: this.workouts,
    });
  }

  /** The profile request failed: try again shortly (twice), so the app doesn't treat the
   * account as not set up because of one failed request. */
  private retryProfile(gen: number, attempt = 1): void {
    if (attempt > 2) return;
    setTimeout(async () => {
      if (!this.current(gen) || this.profile) return;
      const profileWritesAtStart = this._profileWrites;
      const p = await api.getAthleteProfile().catch(() => null);
      if (!this.current(gen)) return;
      if (p && profileWritesAtStart === this._profileWrites) this.profile = p;
      else if (!p) this.retryProfile(gen, attempt + 1);
    }, attempt === 1 ? 1500 : 5000);
  }

  async fetchAll(force = false) {
    if (this.loading) {
      // Don't drop a forced refresh (new workout/sleep) just because a load is running.
      if (force) this._forceQueued = true;
      return;
    }

    const athleteId = authStore.user?.id ?? null;
    const gen = this._gen;
    this.syncTzOffset();

    // 1. Hydrate synchronously from cache so the dashboard can render immediately.
    this.hydrateFromCache(athleteId);

    // 2. If we already have data (cache hit or previous fetch) and caller didn't force,
    //    refresh in background without blocking. This is the SWR path.
    if (this.initialLoadDone && !force) {
      if (this._refreshing) return;
      const due = this.dueEndpoints();
      if (due.length) void this.refreshInBackground(athleteId, new Set(due));
      return;
    }

    // 3. Full fetch path: we have no usable data, or caller forced a refresh.
    console.log('[AthleteStore] Starting fetchAll (network)');
    this.loading = true;

    try {
      // A full fetch reads every endpoint, fresh or not.
      this.markFetched(ENDPOINTS);
      const { state, profileData, tier2 } = await this.loadTier1(new Set(ENDPOINTS), gen);
      if (!this.current(gen)) return;
      if (!profileData) this.retryProfile(gen);

      this.initialLoadDone = true;
      this.loading = false;
      this.dataChangedAt = Date.now();

      console.log('[AthleteStore] Tier 1 complete — dashboard ready');

      const currentOffset = -new Date().getTimezoneOffset();
      if (this.profile && this.profile.timezone_offset_min !== currentOffset) {
        console.log(`[AthleteStore] Updating timezone offset: ${this.profile.timezone_offset_min} -> ${currentOffset}`);
        this.updateProfile({ timezone_offset_min: currentOffset }).catch(() => {
          // Background housekeeping: try again on the next load.
        });
      }

      // Tier 2 background enrichment + persist cache on completion.
      this.loadTier2(athleteId, state, gen, tier2);

      if (this._forceQueued) {
        this._forceQueued = false;
        void this.fetchAll(true);
      }
    } catch (e) {
      reportError(e, 'athleteStore.fetchAll');
      if (!this.current(gen)) return;
      this.loading = false;
      this.initialLoadDone = true;
    }
  }

  /**
   * Request the due tier 1 endpoints (and, alongside, the due tier 2 ones: tier 2 only uses
   * tier 1's state as a fallback, so it used to wait a full round trip for nothing) and apply
   * tier 1. Returns the in-flight tier 2 request for loadTier2.
   */
  private async loadTier1(due: ReadonlySet<Endpoint>, gen: number) {
    const profileWritesAtStart = this._profileWrites;
    const tier2 = this.requestTier2(due);
    const [stateResult, profileResult, syncResult] = await Promise.allSettled([
      due.has('state') ? api.getAthleteState() : Promise.resolve(null),
      due.has('profile') ? api.getAthleteProfile() : Promise.resolve(null),
      due.has('sync') ? api.getSyncStatus() : Promise.resolve(null)
    ]);
    if (!this.current(gen)) return { state: null, profileData: null, tier2 };
    const state = stateResult.status === 'fulfilled' ? stateResult.value : null;
    const profileData = profileResult.status === 'fulfilled' ? profileResult.value : null;
    const syncData = syncResult.status === 'fulfilled' ? syncResult.value : null;

    if (state) {
      this.update({
        ctl: state.ctl, atl: state.atl, tsb: state.tsb,
        readiness: state.readiness_score || state.readiness,
        hrv: state.hrv_rmssd || state.hrv,
        sleep: state.sleep_hours || state.sleep,
        recent_tss: state.recent_tss || 0,
        days_on_platform: state.days_on_platform || 0
      });
      // Keep the loaded biometrics row's readiness/HRV/sleep over state's (no-op without a
      // series). If biometrics is also being refreshed, tier 2 re-applies it from the new rows;
      // if that request fails, the shown values still don't flip to state's.
      this.applyRecoveryFromSeries(state);
    }
    if (due.has('state') && !state) this.markFailed('state');
    if (due.has('profile') && !profileData) this.markFailed('profile');
    if (due.has('sync') && !syncData) this.markFailed('sync');
    if (profileData && profileWritesAtStart === this._profileWrites) this.assignIfChanged('profile', profileData);
    if (syncData) this.assignIfChanged('syncStatus', withLiveConnections(syncData));
    return { state, profileData, tier2 };
  }

  private async refreshInBackground(athleteId: string | null, due: ReadonlySet<Endpoint> = new Set(ENDPOINTS)) {
    // Refresh the stale endpoints silently. Does NOT touch `loading` so the UI keeps showing cached data.
    if (this._refreshing) return;
    this._refreshing = true;
    const gen = this._gen;
    // Stamp at request time: a failing endpoint waits out its window like a good one,
    // instead of being re-sent on every navigation.
    this.markFetched(due);
    try {
      const { state, tier2 } = await this.loadTier1(due, gen);
      if (!this.current(gen)) return;
      // Tier 2 falls back to tier 1's readiness/HRV/sleep; when state wasn't due, use what's shown.
      const fallback = state ?? { readiness_score: this.readiness, hrv_rmssd: this.hrv, sleep_hours: this.sleep };
      this.loadTier2(athleteId, fallback, gen, tier2);
    } catch (e) {
      reportError(e, 'athleteStore.backgroundRefresh');
    } finally {
      if (this.current(gen)) this._refreshing = false;
    }
  }

  /**
   * Readiness / HRV / sleep from the current biometrics row (falling back to the state
   * response). Biometrics wins over state wherever it has a value, so a refresh of state
   * alone must re-apply it or the numbers flip until biometrics is next refreshed.
   */
  private applyRecoveryFromSeries(state: any): void {
    if (!(this.biometrics?.series?.length > 0)) return;
    const { row } = currentRecoveryState(this.biometrics.series, this.profile?.timezone_offset_min);
    this.readiness =
      firstPositiveFiniteNumber(row?.readiness_score, row?.recovery_score) ??
      state?.readiness_score ??
      0;
    this.hrv = Math.round(Number(row?.hrv_rmssd ?? state?.hrv_rmssd ?? 0));
    const sleepMin =
      Number(row?.sleep_duration_min) ||
      (state?.sleep_hours != null ? Number(state.sleep_hours) * 60 : 0);
    this.sleep = Number((sleepMin / 60).toFixed(1));
  }

  /** Start the tier 2 requests (and note the profile-write count they started at). */
  private requestTier2(due: ReadonlySet<Endpoint> = new Set(ENDPOINTS)): Tier2Request {
    const requested = new Set<Endpoint>(
      (['metrics', 'biometrics', 'plan', 'workouts'] as const).filter((e) => due.has(e))
    );
    return {
      profileWrites: this._profileWrites,
      requested,
      results: Promise.allSettled([
        requested.has('metrics') ? api.getAthleteMetrics() : Promise.resolve(null),
        requested.has('biometrics') ? api.getBiometricsPage({ limit: 60 }) : Promise.resolve(null),
        // Legacy /v1/plan is premium-only (403 for free); don't send it for free accounts.
        requested.has('plan') && authStore.premium ? api.getPlan() : Promise.resolve(null),
        requested.has('workouts') ? api.getCompletedWorkouts(200) : Promise.resolve(null)
      ])
    };
  }

  private loadTier2(
    athleteId: string | null,
    state: any,
    gen: number = this._gen,
    tier2: Tier2Request = this.requestTier2()
  ) {
    const profileWritesAtStart = tier2.profileWrites;
    tier2.results.then(([metricsResult, bioResult, planResult, workoutsResult]) => {
      if (!this.current(gen)) return;
      const metricsData = metricsResult.status === 'fulfilled' ? metricsResult.value : null;
      const biometricsData = bioResult.status === 'fulfilled' ? bioResult.value : null;
      const planData = planResult.status === 'fulfilled' ? planResult.value : null;
      const workoutsData = workoutsResult.status === 'fulfilled' ? workoutsResult.value : null;
      const asked = tier2.requested;
      if (asked.has('metrics') && !metricsData) this.markFailed('metrics');
      if (asked.has('biometrics') && !biometricsData) {
        this.markFailed('biometrics');
        if (this.biometrics == null) this.biometricsLoadFailed = true;
      }
      // Free accounts never send /v1/plan, so a null there is not a failure.
      if (asked.has('plan') && authStore.premium && !planData) this.markFailed('plan');
      if (asked.has('workouts') && !workoutsData) this.markFailed('workouts');

      if (metricsData) this.assignIfChanged('metrics', metricsData);
      // A weight save reloads biometrics itself; don't let this older response undo it.
      // With no series yet there's nothing to undo: keep it, or a profile write while this
      // was in flight (e.g. fetchAll's timezone sync) left Today on "Loading readiness".
      if (biometricsData && (profileWritesAtStart === this._profileWrites || this.biometrics == null)) {
        // Merge rather than replace: keep older pages already loaded by paging back.
        this.assignIfChanged('biometrics', mergeBiometricsRefresh(this.biometrics, biometricsData));
        this.biometricsLoadFailed = false;
        this.applyRecoveryFromSeries(state);
      }
      if (planData) this.assignIfChanged('plan', planData);
      if (workoutsData) {
        // A refresh brings back only the newest 200. Keep older pages that were already
        // loaded (ensureWorkoutsFrom), so deep-linked or older-week workouts don't vanish.
        const freshIds = new Set(workoutsData.map((w: any) => w?.id));
        const freshOldest = (workoutsData as any[]).reduce<string | null>(
          (m: string | null, w: any) => (w?.started_at && (!m || w.started_at < m) ? w.started_at : m),
          null
        );
        const older =
          workoutsData.length >= 200 && freshOldest
            ? this.workouts.filter((w) => w?.started_at && w.started_at < freshOldest && !freshIds.has(w?.id))
            : [];
        this.workoutsComplete = workoutsData.length < 200 || (older.length > 0 && this.workoutsComplete);
        this.assignIfChanged('workouts', [...workoutsData, ...older]);
      }

      console.log('[AthleteStore] Tier 2 complete — charts and history ready');

      // Persist to cache after both tiers are loaded so subsequent visits hydrate instantly
      // (idle-scheduled, coalesced with any other write requested before then).
      if (athleteId) this.persistCurrent(athleteId);
    });
  }

  async loadMoreBiometrics() {
    if (this.biometricsLoadingMore) return false;
    const page = this.biometrics?.page;
    const nextBefore = page?.next_before;
    const hasMore = !!page?.has_more;
    if (!hasMore || !nextBefore) return false;

    this.biometricsLoadingMore = true;
    const gen = this._gen;
    try {
      const more = await api.getBiometricsPage({ limit: 60, before: nextBefore });
      if (!this.current(gen) || !more?.series?.length) return false;

      const existing = Array.isArray(this.biometrics?.series) ? this.biometrics.series : [];
      const mergedSeries = [...more.series, ...existing];

      const merged = {
        ...this.biometrics,
        ...more,
        series: mergedSeries,
        hrvData: [...(more.hrvData || []), ...(this.biometrics?.hrvData || [])],
        sleepData: [...(more.sleepData || []), ...(this.biometrics?.sleepData || [])],
        sleepScores: [...(more.sleepScores || []), ...(this.biometrics?.sleepScores || [])],
        page: more.page,
      };

      this.biometrics = merged;
      return true;
    } catch (e) {
      reportError(e, 'athleteStore.loadMoreBiometrics');
      return false;
    } finally {
      if (this.current(gen)) this.biometricsLoadingMore = false;
    }
  }

  /**
   * Load older workouts until the store reaches back to `day` (YYYY-MM-DD) or there are no more.
   * The first load is the newest 200, so views showing an older week or month used to come up
   * empty (e.g. nothing before mid-June for an athlete with 684 workouts).
   */
  async ensureWorkoutsFrom(day: string): Promise<void> {
    if (this._workoutsLoadingMore) return this._workoutsLoadingMore;
    const gen = this._gen;
    const run = async () => {
      for (let i = 0; i < 20 && !this.workoutsComplete && this.current(gen); i++) {
        const oldest = this.workouts.reduce<string | null>(
          (m, w) => (w?.started_at && (!m || w.started_at < m) ? w.started_at : m),
          null
        );
        if (!oldest || oldest.slice(0, 10) < day) return;
        const more = await api.getCompletedWorkouts(200, oldest);
        if (!this.current(gen)) return;
        if (!Array.isArray(more)) return; // network error: try again next time
        const seen = new Set(this.workouts.map((w) => w?.id));
        this.workouts = [...this.workouts, ...more.filter((w: any) => !seen.has(w?.id))];
        if (more.length < 200) this.workoutsComplete = true;
      }
    };
    this._workoutsLoadingMore = run().finally(() => {
      this._workoutsLoadingMore = null;
    });
    return this._workoutsLoadingMore;
  }

  /** Load older biometrics pages until the series reaches back to `day` (YYYY-MM-DD). */
  async ensureBiometricsFrom(day: string): Promise<void> {
    for (let i = 0; i < 20; i++) {
      const series = this.biometrics?.series;
      const oldest = Array.isArray(series) && series.length ? String(series[0]?.date ?? '') : '';
      if (!oldest || oldest <= day || !this.biometrics?.page?.has_more) return;
      if (!(await this.loadMoreBiometrics())) return;
    }
  }

  /**
   * Re-reads the athlete profile from the API (bypassing the cached copy), so screens
   * that show or edit profile values always start from what's in the database.
   */
  async refreshProfile(): Promise<boolean> {
    const gen = this._gen;
    try {
      const fresh = await api.getAthleteProfile();
      if (!fresh || !this.current(gen)) return false;
      this.markFetched(['profile']);
      this.assignIfChanged('profile', fresh);
      const athleteId = authStore.user?.id ?? null;
      if (athleteId) this.persistCurrent(athleteId);
      return true;
    } catch {
      return false;
    }
  }

  /*
   * Write methods below follow one convention (see lib/apiError.ts): they resolve when the
   * write landed and throw an ApiError with a user-facing message when it didn't. They never
   * resolve to false, so a caller can't mistake a failed save for a saved one.
   */

  /** Save profile fields. Throws ApiError (server `detail` or a plain fallback) on failure. */
  async updateProfile(payload: any): Promise<void> {
    const gen = this._gen;
    this._profileWrites++;
    const res = await api.patchAthleteProfile(payload);
    if (!this.current(gen)) return;
    if (!res.ok) throw new ApiError(res.error, 0);
    const data = res.data as { status?: string };
    if (data?.status === 'success') {
      const fresh = await api.getAthleteProfile();
      if (!this.current(gen)) return;
      if (fresh) this.profile = fresh;
      if (payload && payload.weight_kg != null) {
        // The backend records a typed-in weight as today's reading; reload the series so
        // every screen that shows "latest weight" picks it up.
        try {
          const bio = await api.getBiometricsPage({ limit: 60 });
          if (bio && this.current(gen)) {
            this.biometrics = mergeBiometricsRefresh(this.biometrics, bio);
            this.biometricsLoadFailed = false;
          }
        } catch {
          // keep the old series; the profile copy is still current
        }
      }
      const athleteId = authStore.user?.id ?? null;
      if (athleteId) {
        this.persistCurrent(athleteId);
        this.flushPersist();
      }
      return;
    }
    throw new ApiError("Couldn't save your changes. Try again.", 0);
  }

  /** Throws ApiError on failure. */
  async deleteAccount(): Promise<void> {
    const res = await api.deleteAthleteAccount();
    if (res?.status !== 'success') throw new ApiError("Couldn't delete your account. Try again.", 0);
  }

  /** Deletes a recorded workout and drops it from the list. Throws ApiError on failure (the list is untouched). */
  async deleteWorkout(workoutId: string): Promise<void> {
    const res = await api.deleteWorkout(workoutId);
    if (res?.status !== 'success') throw new ApiError("Couldn't delete the workout. Try again.", 0);
    this.workouts = this.workouts.filter(w => w.id !== workoutId);
    const athleteId = authStore.user?.id ?? null;
    // A user's own edit: write now, so an app kill can't bring the workout back from cache.
    if (athleteId) {
      this.persistCurrent(athleteId);
      this.flushPersist();
    }
    // The server recomputes load (CTL/ATL/TSB) and day strain without it.
    this.invalidate(['state', 'metrics', 'biometrics']);
  }

  /** Logs a workout by hand, then refreshes. Throws ApiError on failure. */
  async addWorkout(payload: object): Promise<void> {
    await api.post('/v1/workouts', payload, "Couldn't log the activity. Try again.");
    await this.fetchAll(true);
  }

  /** Edits a recorded workout, then refreshes. The updated workout (or true); throws ApiError on failure. */
  async updateWorkout(workoutId: string, payload: object): Promise<any> {
    const result = await api.updateWorkout(workoutId, payload);
    if (result?.status !== 'success') throw new ApiError("Couldn't save your changes. Try again.", 0);
    await this.fetchAll(true);
    return result.workout ?? true;
  }

  /** Logs a night of sleep, then refreshes. Throws ApiError on failure. */
  async addSleep(payload: object): Promise<void> {
    await api.post('/v1/biometrics/daily', payload, "Couldn't save your sleep. Try again.");
    await this.fetchAll(true);
  }

  /** Disconnects an integration and reloads sync status. Throws ApiError on failure. */
  /**
   * Unlink a provider. Returns the server's answer (Garmin's carries `purged` and
   * `kept_history`). When the server deleted the provider's data, every cached copy of the
   * athlete's data is dropped and reloaded, so the deleted rows don't stay on screen.
   */
  async unlinkIntegration(provider: string): Promise<Record<string, any>> {
    const res = await api.unlinkIntegration(provider);
    if (res?.status !== 'success') throw new ApiError("Couldn't disconnect. Try again.", 0);
    const purged = unlinkDeletedData(provider, res);
    if (purged) this.dropCachedData();
    this.applySyncStatus(await api.getSyncStatus());
    if (purged) void this.fetchAll(true);
    return res;
  }

  /**
   * Forget the cached datasets (memory and localStorage) and the caches built from them,
   * after data was deleted server-side. A refresh merges into what's loaded (older pages are
   * kept), so without this the deleted rows would stay. The profile and sync status stay.
   * Callers reload with fetchAll(true). The other caches (workout detail, AI summary, plan
   * links, heart rate / weight) are cleared by clearProviderDataCaches in userSession.ts.
   */
  dropCachedData(): void {
    this._gen++; // drop responses still in flight: they may hold the deleted rows
    this.loading = false;
    this._refreshing = false;
    this._forceQueued = false;
    this.cancelPersist();
    this._lastWritten = null;
    this.biometricsLoadingMore = false;
    for (const e of ['state', 'metrics', 'biometrics', 'workouts'] as const) this._fetchedAt[e] = 0;
    this.ctl = 0;
    this.atl = 0;
    this.tsb = 0;
    this.readiness = 0;
    this.hrv = 0;
    this.sleep = 0;
    this.recent_tss = 0;
    this.metrics = null;
    this.biometrics = null;
    this.workouts = [];
    this.workoutsComplete = false;
    this.dataChangedAt = Date.now();
    clearCache();
  }
}

function emptyFetchedAt(): Record<Endpoint, number> {
  return { state: 0, profile: 0, sync: 0, metrics: 0, biometrics: 0, plan: 0, workouts: 0 };
}

/** Run `fn` when the main thread is idle (requestIdleCallback), else after a short timeout. */
function scheduleIdle(fn: () => void): { cancel: () => void } {
  const g = globalThis as typeof globalThis & {
    requestIdleCallback?: (cb: () => void, opts?: { timeout: number }) => number;
    cancelIdleCallback?: (id: number) => void;
  };
  if (typeof g.requestIdleCallback === 'function' && typeof g.cancelIdleCallback === 'function') {
    const id = g.requestIdleCallback(fn, { timeout: PERSIST_IDLE_TIMEOUT_MS });
    return { cancel: () => g.cancelIdleCallback!(id) };
  }
  const id = setTimeout(fn, PERSIST_FALLBACK_DELAY_MS);
  return { cancel: () => clearTimeout(id) };
}

export const athleteStore = new AthleteState();

// Initialization moved to root layout to handle auth state correctly

// A 404/401 for the signed-in user's own profile can mean the account was deleted on
// another device: authStore checks with Supabase Auth and signs out if it's gone.
api.setProfileMissingHandler?.((status) => void authStore.handleMissingAccount?.(status));
