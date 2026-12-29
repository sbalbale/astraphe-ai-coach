/**
 * Opt-in benchmark (perf pass #16): BENCH=1 pnpm vitest run src/lib/stores/athleteStore.bench.test.ts
 * Prints request counts / cache writes for a cold load + 5 navigations 90 s apart, and the
 * cost of strain-page day bucketing for 7 day steps (700 workouts, 60 biometrics rows).
 */
import { describe, expect, it, vi } from 'vitest';
import { format, addDays } from 'date-fns';

const authStoreMock = vi.hoisted(() => ({ user: { id: 'ath-1' } as { id: string } | null, premium: true }));
vi.mock('./authStore.svelte', () => ({ authStore: authStoreMock }));
const apiMock = vi.hoisted(() => ({
  getAthleteState: vi.fn(), getAthleteProfile: vi.fn(), getSyncStatus: vi.fn(), getAthleteMetrics: vi.fn(),
  getBiometricsPage: vi.fn(), getPlan: vi.fn(), getCompletedWorkouts: vi.fn(), patchAthleteProfile: vi.fn()
}));
vi.mock('../api', () => ({ api: apiMock }));
import { athleteStore } from './athleteStore.svelte';
import { localDay } from '../utils/localDay';

const N = 700;
const base = Date.UTC(2026, 11, 26, 12);
const workouts = Array.from({ length: N }, (_, i) => ({
  id: `w${i}`, sport: 'run', title: `Run ${i}`, started_at: new Date(base - i * 9.5 * 3600e3).toISOString(),
  duration_seconds: 3600, tss: 50 + (i % 30), avg_hr: 140, strain_score: 10, strain_load_cv: 3, strain_load_nm: 1,
  hr_zone_1_pct: 20, hr_zone_2_pct: 40, hr_zone_3_pct: 30, hr_zone_4_pct: 10, rpe: 5, source: 'strava'
}));
const series = Array.from({ length: 60 }, (_, i) => ({
  date: format(new Date(base - i * 864e5), 'yyyy-MM-dd'), recovery_score: 70, readiness_score: 70, hrv_rmssd: 50,
  sleep_duration_min: 420, strain_score: 9
})).reverse();
const tz = -new Date().getTimezoneOffset();

function mocks() {
  apiMock.getAthleteState.mockImplementation(async () => ({ ctl: 50, atl: 40, tsb: 10, readiness_score: 70 }));
  apiMock.getAthleteProfile.mockImplementation(async () => ({ id: 'ath-1', timezone_offset_min: tz }));
  apiMock.getSyncStatus.mockImplementation(async () => ({ integrations: {} }));
  apiMock.getAthleteMetrics.mockImplementation(async () => ({ trainingLoadData: series.map((r) => ({ date: r.date, ctl: 1 })) }));
  apiMock.getBiometricsPage.mockImplementation(async () => structuredClone({ series, page: {} }));
  apiMock.getPlan.mockImplementation(async () => ({ plan: [] }));
  apiMock.getCompletedWorkouts.mockImplementation(async () => structuredClone(workouts.slice(0, 200)));
  apiMock.patchAthleteProfile.mockResolvedValue({ ok: true, data: { status: 'success' } });
}
const total = () => Object.values(apiMock).reduce((a, f) => a + f.mock.calls.length, 0) - apiMock.patchAthleteProfile.mock.calls.length;
const settle = async () => { for (let i = 0; i < 10; i++) await vi.advanceTimersByTimeAsync(0); };

describe.skipIf(!process.env.BENCH)('bench', () => {
  it('requests + persist over a cold load and 5 navigations 90 s apart', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] });
    localStorage.clear();
    athleteStore.reset();
    mocks();
    const setItem = vi.spyOn(Storage.prototype, 'setItem');
    let syncPersistMs = 0;
    const orig = JSON.stringify;
    const stringifySpy = vi.spyOn(JSON, 'stringify').mockImplementation(function (this: unknown, ...a: any[]) {
      const t = performance.now(); const r = (orig as any).apply(JSON, a); syncPersistMs += performance.now() - t; return r;
    } as any);
    const cacheWrites = () => setItem.mock.calls.filter(([k]) => k === 'astraphe:athlete-cache:v2').length;
    let inline = 0;
    await athleteStore.fetchAll();
    await settle();
    inline += cacheWrites();
    const cold = total();
    const identities: boolean[] = [];
    for (let nav = 0; nav < 5; nav++) {
      await vi.advanceTimersByTimeAsync(90_000);
      const w = athleteStore.workouts;
      const w0 = cacheWrites();
      athleteStore.fetchAll(); athleteStore.fetchAll(); // root layout + page onMount
      await settle();
      inline += cacheWrites() - w0;
      identities.push(athleteStore.workouts === w);
    }
    await vi.advanceTimersByTimeAsync(5000);
    const writes = cacheWrites();
    stringifySpy.mockRestore();
    console.log(`BENCH requests cold=${cold} after5navs=${total() - cold} cacheWrites=${writes} writesInlineWithRefresh=${inline} stringifyMsTotal=${syncPersistMs.toFixed(2)} workoutsIdentityKept=${identities.join(',')}`);
    vi.useRealTimers();
  });

  it('strain day bucketing for 7 day steps', { timeout: 60_000 }, async () => {
    athleteStore.workouts = structuredClone(workouts);
    athleteStore.biometrics = { series };
    const end = new Date(base);
    const daysOld = (idx: number) => {
      const out = [];
      for (let i = 0; i < 7; i++) {
        const ds = format(addDays(end, i - 6 - idx), 'yyyy-MM-dd');
        const b = athleteStore.biometrics?.series?.find((s: any) => s.date === ds);
        const ws = athleteStore.workouts.filter((w: any) => localDay(w?.started_at) === ds);
        out.push([b, ws.length]);
      }
      // dateMarks in the header effect
      const marks = new Set(athleteStore.workouts.map((w: any) => localDay(w?.started_at)));
      return [out, marks.size];
    };
    const store: any = athleteStore;
    const daysNew = (idx: number) => {
      const out = [];
      for (let i = 0; i < 7; i++) {
        const ds = format(addDays(end, i - 6 - idx), 'yyyy-MM-dd');
        out.push([store.biometricsByDate.get(ds), (store.workoutsByLocalDay.get(ds) ?? []).length]);
      }
      return [out, store.workoutsByLocalDay.size];
    };
    const run = (fn: (i: number) => unknown) => { const t = performance.now(); for (let r = 0; r < 20; r++) for (let i = 0; i < 7; i++) fn(i); return (performance.now() - t) / 20; };
    run(daysOld);
    const before = run(daysOld);
    let after = NaN;
    if (store.workoutsByLocalDay) { run(daysNew); after = run(daysNew); }
    console.log(`BENCH bucketing7steps before=${before.toFixed(2)}ms after=${after.toFixed(2)}ms`);
    expect(before).toBeGreaterThan(0);
  });
});
