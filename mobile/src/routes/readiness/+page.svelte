<script lang="ts">
  import GarminHeaderLabel from '$lib/components/GarminHeaderLabel.svelte';
  import { biometricFromGarmin, hasGarminLink } from '$lib/utils/garminConnect';
  import { localDay } from '$lib/utils/localDay';
  import { onMount } from 'svelte';
  import { format, subDays } from 'date-fns';
  import { today as currentDay } from '$lib/stores/today';
  import { planStore } from '$lib/stores/planStore.svelte';
  import { backTo, navTo } from '$lib/nav';
  import { daySessions } from '$lib/components/wide/today/todayWide';
  import { athleteStore } from '$lib/stores/athleteStore.svelte';
  import { authStore } from '$lib/stores/authStore.svelte';
  import { BarPicker } from '$lib/utils/barPick.svelte';
  import {
    currentRecoveryState,
    firstPositiveFiniteNumber,
    previousIsoDay,
    readinessScoreFromRow,
    recoveryDayLabel,
    waitingForSleep
  } from '$lib/utils/biometrics';
  import {
    FORM_WEIGHT,
    RECOVERY_WEIGHT,
    bandCopy,
    baseline,
    readinessBand,
    readinessBreakdown,
    sparkline,
    type ReadinessBand
  } from '$lib/readiness';
  import type { Workout } from '$lib/types/training';
  import HealthEstimateNote from '$lib/components/HealthEstimateNote.svelte';

  /** Plans are premium: free accounts never fetch or name a plan session. */
  const hasPlan = $derived(authStore.premium);
  const planDay = format(new Date(), 'yyyy-MM-dd');
  /** Today's sessions from the shared plan cache (usually already held from Today). */
  const todaySessions = $derived<Workout[]>(hasPlan ? planStore.slice(planDay, planDay) : []);
  onMount(() => {
    athleteStore.fetchAll();
  });
  let sessionsFetched = false;
  $effect(() => {
    if (!hasPlan || sessionsFetched) return;
    sessionsFetched = true;
    void planStore.ensureRange(planDay, planDay).catch(() => []);
  });

  // "‹ Today" steps back when the history entry before this one is a known in-app page (such as
  // Recovery's "How recovery feeds today's readiness"), otherwise goes to Today in place of this
  // entry. backTo() reads the entries the root layout records, so it never steps out of the app.
  function goBack() {
    backTo('/dashboard', { anyPrevious: true });
  }

  const now = $derived(currentDay.date);
  const todayIso = $derived(currentDay.str);

  type Row = Record<string, any> & { date?: string };
  const series = $derived<Row[]>(athleteStore.biometrics?.series ?? []);
  const byDate = $derived(new Map(series.filter((r) => r?.date).map((r) => [r.date as string, r])));
  const loadByDate = $derived(
    new Map(((athleteStore.metrics?.trainingLoadData ?? []) as Row[]).filter((r) => r?.date).map((r) => [String(r.date).slice(0, 10), r]))
  );

  const current = $derived(currentRecoveryState(series, athleteStore.profile?.timezone_offset_min));
  const row = $derived(current.row as Row | null);
  const score = $derived(readinessScoreFromRow(row));
  const recovery = $derived(firstPositiveFiniteNumber(row?.recovery_score));
  /** Form as every other page shows it: that day's fitness minus that day's fatigue. */
  function sameDayForm(dateIso: string): number | null {
    const r = loadByDate.get(dateIso);
    const ctl = Number(r?.ctl);
    const atl = Number(r?.atl);
    return Number.isFinite(ctl) && Number.isFinite(atl) ? ctl - atl : null;
  }
  /** The readiness formula's load term, as the backend computes it (processing.py): the day
   * before's fitness minus the day before's fatigue, the form you wake up with. Shown in the
   * breakdown as "Load balance", not as "Form". */
  function formFor(dateIso: string): number | null {
    return sameDayForm(previousIsoDay(dateIso));
  }
  const scoreDate = $derived(row?.date ?? todayIso);
  /** Today's row hasn't synced: today has no readiness yet, and the score shown below is an
   * earlier day's, named with its date (as Today names it). */
  const waiting = $derived(waitingForSleep(current));
  const scoreDayLabel = $derived(recoveryDayLabel(scoreDate, todayIso));
  const loadDayLabel = $derived(recoveryDayLabel(previousIsoDay(scoreDate), todayIso));
  let checking = $state(false);
  async function checkAgain() {
    checking = true;
    try {
      await athleteStore.fetchAll(true);
    } finally {
      checking = false;
    }
  }
  // The store's current form only stands in for *today's* score, never an older day's.
  // Before the store has loaded, its tsb is a placeholder 0, not a real form value.
  const tsb = $derived(
    formFor(scoreDate) ??
      (scoreDate === todayIso && athleteStore.initialLoadDone ? Number(athleteStore.tsb) : NaN)
  );
  const breakdown = $derived(readinessBreakdown(recovery, tsb));
  const band = $derived<ReadinessBand>(readinessBand(score ?? breakdown.total));

  // The day before the score's own day: when today's row hasn't synced and yesterday's
  // score is shown, comparing with "yesterday" compared the row with itself (±0).
  const yesterday = $derived(
    readinessScoreFromRow(byDate.get(format(subDays(new Date(scoreDate + 'T12:00:00'), 1), 'yyyy-MM-dd')))
  );
  const delta = $derived(score != null && yesterday != null ? score - yesterday : null);

  const SUMMARY: Record<ReadinessBand, string> = {
    high: "You're well recovered and carrying freshness. A good day for quality work if it's on the plan.",
    mid: "You're mostly recovered. Good enough for today's planned session — not a day to add extra.",
    low: 'Recovery is low today. Keep it easy or take the rest; pushing now costs more than it gains.'
  };
  const SUMMARY_NO_PLAN: Record<ReadinessBand, string> = {
    high: "You're well recovered and carrying freshness. A good day for quality work.",
    mid: "You're mostly recovered. Fine for a normal session — not a day to add extra.",
    low: SUMMARY.low
  };
  const copy = $derived(bandCopy(band, hasPlan));

  // --- drivers: last 14 days vs 30-day baseline ---
  const last14 = $derived(Array.from({ length: 14 }, (_, i) => format(subDays(now, 13 - i), 'yyyy-MM-dd')));
  const last30 = $derived(Array.from({ length: 30 }, (_, i) => format(subDays(now, 30 - i), 'yyyy-MM-dd')));
  const num = (v: unknown) => (typeof v === 'number' && Number.isFinite(v) && v > 0 ? v : null);
  const hm = (mins: number) => {
    const m = Math.max(0, Math.round(mins));
    return `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, '0')}m`;
  };

  type Driver = { name: string; value: string; delta: string; arrow: string; good: boolean | null; stroke: string; spark: ReturnType<typeof sparkline> };
  function driver(
    name: string,
    pick: (d: string) => number | null,
    opts: { fmt: (v: number) => string; pct?: boolean; higherIsBetter: boolean; accent?: boolean; currentValue?: number | null; valueLabel?: string }
  ): Driver | null {
    const values = last14.map(pick);
    const base = baseline(last30.map(pick));
    const cur = opts.currentValue ?? [...values].reverse().find((v) => v != null) ?? null;
    if (cur == null) return null;
    let deltaText = '';
    let good: boolean | null = null;
    let arrow = '';
    if (base && base.mean) {
      const raw = cur - base.mean;
      const shown = opts.pct ? (raw / base.mean) * 100 : raw;
      const r = Math.round(shown * 10) / 10;
      deltaText = `${r > 0 ? '+' : r < 0 ? '−' : ''}${opts.pct ? Math.round(Math.abs(r)) + '%' : Math.abs(r) % 1 ? Math.abs(r).toFixed(1) : String(Math.abs(r))}`;
      arrow = r > 0 ? '↑' : r < 0 ? '↓' : '';
      good = r === 0 ? null : (r > 0) === opts.higherIsBetter;
    }
    return {
      name,
      value: opts.valueLabel ?? opts.fmt(cur),
      delta: deltaText,
      arrow,
      good,
      stroke: opts.accent ? 'var(--blue)' : 'var(--text1)',
      spark: sparkline(values, base)
    };
  }

  const drivers = $derived(
    [
      driver('HRV', (d) => num(byDate.get(d)?.hrv_rmssd), { fmt: (v) => `${Math.round(v)} ms`, pct: true, higherIsBetter: true, accent: true, currentValue: num(row?.hrv_rmssd) }),
      driver('Resting HR', (d) => num(byDate.get(d)?.resting_hr), { fmt: (v) => `${Math.round(v)} bpm`, higherIsBetter: false, currentValue: num(row?.resting_hr) }),
      driver('Sleep', (d) => num(byDate.get(d)?.sleep_duration_min), {
        fmt: (v) => hm(v),
        pct: true,
        higherIsBetter: true,
        currentValue: num(row?.sleep_duration_min),
        valueLabel: num(row?.sleep_duration_min) ? `${hm(row!.sleep_duration_min)}${num(row?.sleep_score) ? ` · ${row!.sleep_score}` : ''}` : undefined
      }),
      driver('Fitness', (d) => num(loadByDate.get(d)?.ctl), { fmt: (v) => v.toFixed(1), higherIsBetter: true }),
      driver('Fatigue', (d) => num(loadByDate.get(d)?.atl), { fmt: (v) => v.toFixed(1), higherIsBetter: false })
    ].filter((d): d is Driver => d !== null)
  );

  // --- 14-day readiness bars ---
  const trend = $derived(
    last14.map((d) => {
      const r = byDate.get(d);
      return {
        date: d,
        score: readinessScoreFromRow(r),
        recovery: firstPositiveFiniteNumber(r?.recovery_score),
        form: sameDayForm(d),
        workouts: (athleteStore.workouts ?? [])
          .filter((w: any) => localDay(w?.started_at) === d)
          .map((w: any) => w?.title || w?.sport || 'Workout') as string[]
      };
    })
  );
  // Hover previews a bar, a click / tap pins it, clicking the pinned bar unpins it.
  const picker = new BarPicker();
  const shownIndex = $derived(Math.min(picker.active(trend.length - 1), trend.length - 1));
  const shownDay = $derived(trend[shownIndex]);
  const trendScores = $derived(trend.map((t) => t.score).filter((s): s is number => s != null));
  const trendAvg = $derived(trendScores.length ? Math.round(trendScores.reduce((a, b) => a + b, 0) / trendScores.length) : null);
  const bandColor = (s: number) => (s >= 67 ? 'var(--teal)' : s >= 34 ? 'var(--amber)' : 'var(--red)');

  const session = $derived(hasPlan ? (daySessions(todaySessions, todayIso)[0] ?? null) : null);

  // Garmin attribution beside the title (brand guidelines); this page draws its own header.
  const garminSource = $derived(biometricFromGarmin(row));
  const garminDerived = $derived(garminSource || hasGarminLink(athleteStore.syncStatus));
</script>

<div class="flex flex-col gap-4 pt-1 pb-6">
  <h1 class="sr-only">Readiness</h1>
  <button type="button" class="self-start h-11 flex items-center gap-1 border-0 bg-transparent p-0 text-sm text-text1 cursor-pointer" onclick={goBack}>
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="m15 6-6 6 6 6"></path></svg>Today
  </button>

  {#if score == null}
    <section class="bg-bg2 border border-dashed border-border rounded-[24px] p-6 text-center">
      <p class="m-0 text-[15px] font-medium mb-1">No readiness yet</p>
      <p class="m-0 text-[13px] text-text2">Readiness appears once your watch syncs a night of recovery data.</p>
    </section>
  {:else}
    {#if waiting}
      <!-- Today isn't scored until last night's sleep syncs (as Today shows it) -->
      <header class="flex flex-col gap-2.5">
        <span class="font-mono text-[11px] text-text2">{format(now, 'EEE d MMM')} · Readiness{#if garminDerived} · <GarminHeaderLabel source={garminSource} />{/if}</span>
        <span class="block w-8 h-1 rounded-full bg-text2/60 mt-4 mb-2" aria-label="No score yet"></span>
        <span class="text-[15px] text-amber">Waiting for sleep</span>
        <p class="m-0 text-[15px] leading-normal text-text1">
          Last night's sleep hasn't synced yet, so today has no readiness score.
          {scoreDayLabel}'s readiness was <span class="text-text0">{score}</span>.
        </p>
        <button type="button" class="self-start h-11 px-4 rounded-[12px] border border-border bg-bg2 text-sm text-text0 cursor-pointer disabled:opacity-60" onclick={checkAgain} disabled={checking}>
          {checking ? 'Checking…' : 'Check again'}
        </button>
      </header>
    {:else}
    <!-- Score + verdict -->
    <header class="flex flex-col gap-2.5">
      <span class="font-mono text-[11px] text-text2">{format(now, 'EEE d MMM')} · Readiness{#if garminDerived} · <GarminHeaderLabel source={garminSource} />{/if}</span>
      <div class="flex items-end gap-4">
        <span class="font-display text-[96px] leading-[0.85]">{score}</span>
        <span class="flex flex-col gap-1 pb-1.5">
          <span class="font-mono text-[11px]" style="color: {copy.color}">{copy.verdict}</span>
          {#if delta !== null}<span class="text-[13px] text-text2">{delta > 0 ? '+' : delta < 0 ? '−' : '±'}{Math.abs(delta)} {scoreDate === todayIso ? 'vs yesterday' : 'vs the day before'}</span>{/if}
        </span>
      </div>
      <p class="m-0 text-[15px] leading-normal text-text1">{(hasPlan ? SUMMARY : SUMMARY_NO_PLAN)[band]}</p>
    </header>
    {/if}

    <!-- How it's built -->
    <section aria-label="How it's built" class="bg-bg2 border border-border rounded-[24px] p-5 flex flex-col gap-3.5">
      <div class="flex justify-between items-baseline">
        <h2 class="m-0 font-display font-normal text-2xl">{waiting ? `How ${scoreDayLabel}'s was built` : "How it's built"}</h2>
        <span class="font-mono text-[11px] text-text2">{breakdown.recovery != null ? `${RECOVERY_WEIGHT * 100} / ${FORM_WEIGHT * 100}` : 'Form only'}</span>
      </div>
      <div role="img" aria-label="Readiness made of recovery {breakdown.recoveryPart?.toFixed(1) ?? 0} and form {breakdown.formPart.toFixed(1)} points" class="flex h-3 rounded-md overflow-hidden bg-bg3">
        {#if breakdown.recoveryPart != null}<span class="bg-blue" style="width: {breakdown.recoveryPart}%"></span>{/if}
        <span class="bg-text2 border-l-2 border-bg2" style="width: {breakdown.formPart}%"></span>
      </div>
      <div class="flex flex-col">
        {#if breakdown.recovery != null}
          <div class="grid grid-cols-[10px_1fr_auto] gap-2.5 items-center py-2.5 border-t border-border">
            <span aria-hidden="true" class="w-2.5 h-2.5 rounded-[3px] bg-blue"></span>
            <span class="flex flex-col gap-0.5"><span class="text-sm font-medium">Recovery · {Math.round(breakdown.recovery)}%</span><span class="text-xs text-text2">How your body bounced back overnight · weighted {RECOVERY_WEIGHT * 100}%</span></span>
            <span class="font-mono text-sm">{breakdown.recoveryPart?.toFixed(1)}</span>
          </div>
        {/if}
        <div class="grid grid-cols-[10px_1fr_auto] gap-2.5 items-center py-2.5 border-t border-border">
          <span aria-hidden="true" class="w-2.5 h-2.5 rounded-[3px] bg-text2"></span>
          <span class="flex flex-col gap-0.5"><span class="text-sm font-medium">Load balance · {Number.isFinite(tsb) ? `${tsb > 0 ? '+' : ''}${tsb.toFixed(1)}` : '--'} → {Number.isFinite(tsb) ? Math.round(breakdown.formScore) : '--'}</span><span class="text-xs text-text2">{loadDayLabel}'s fitness minus fatigue, scaled 0–100{breakdown.recovery != null ? ` · weighted ${FORM_WEIGHT * 100}%` : ''}</span></span>
          <span class="font-mono text-sm">{breakdown.formPart.toFixed(1)}</span>
        </div>
        <div class="flex justify-between pt-2.5 border-t border-border text-[13px]">
          <span class="text-text2">{waiting ? `${scoreDayLabel}'s readiness (rounded)` : 'Readiness (rounded)'}</span>
          <span class="font-mono font-medium">{score}</span>
        </div>
      </div>
    </section>

    <!-- What's driving it -->
    {#if drivers.length}
      <section aria-label="What's driving it" class="bg-bg2 border border-border rounded-[24px] p-5 flex flex-col">
        <div class="flex justify-between items-baseline pb-2">
          <h2 class="m-0 font-display font-normal text-2xl">What's driving it</h2>
          <span class="font-mono text-[11px] text-text2">{waiting ? `${scoreDayLabel} vs 30-day` : 'vs 30-day baseline'}</span>
        </div>
        {#each drivers as d (d.name)}
          <div class="grid grid-cols-[1fr_96px_64px] gap-2.5 items-center py-2.5 border-t border-border">
            <span class="flex flex-col gap-0.5 min-w-0">
              <span class="text-xs text-text2">{d.name}</span>
              <span class="text-base font-medium truncate">{d.value}</span>
            </span>
            <svg width="96" height="32" viewBox="0 0 96 32" aria-hidden="true" class="block">
              {#if d.spark}
                {#if d.spark.bandH}<rect x="0" y={d.spark.bandY} width="96" height={d.spark.bandH} rx="3" fill="var(--text0)" fill-opacity="0.04"></rect>{/if}
                <polyline fill="none" stroke={d.stroke} stroke-width="1.6" stroke-linejoin="round" stroke-linecap="round" points={d.spark.points}></polyline>
              {/if}
            </svg>
            <span class="flex items-center justify-end gap-1 text-xs" style="color: {d.good === null ? 'var(--text2)' : d.good ? 'var(--green)' : 'var(--amber)'}">
              {#if d.arrow}<span aria-hidden="true">{d.arrow}</span>{/if}{d.delta}
            </span>
          </div>
        {/each}
      </section>
    {/if}

    <!-- Last 14 days -->
    <section aria-label="Last 14 days of readiness" class="bg-bg2 border border-border rounded-[24px] p-5 flex flex-col gap-3">
      <div class="flex justify-between items-baseline">
        <h2 class="m-0 font-display font-normal text-2xl">Last 14 days</h2>
        {#if trendAvg != null}<span class="font-mono text-[11px] text-text2">Avg {trendAvg}</span>{/if}
      </div>
      {#if shownDay}
        <div class="flex items-baseline justify-between gap-3" aria-live="polite">
          <span class="font-mono text-[11px] text-text2">{shownDay.date === todayIso ? 'Today' : format(new Date(shownDay.date + 'T12:00:00'), 'EEE d MMM')}</span>
          <span class="flex gap-3 font-mono text-xs tabular-nums">
            <span><span class="text-text2">Ready</span> <span style="color: {shownDay.score != null ? bandColor(shownDay.score) : 'var(--text2)'}">{shownDay.score ?? '--'}</span></span>
            <span><span class="text-text2">Rec</span> {shownDay.recovery != null ? `${Math.round(shownDay.recovery)}%` : '--'}</span>
            <span><span class="text-text2">Form</span> {shownDay.form != null ? `${shownDay.form > 0 ? '+' : ''}${shownDay.form.toFixed(1)}` : '--'}</span>
          </span>
        </div>
      {/if}
      <!-- Each button fills its whole column (the gap between bars is padding, so there are no
           dead strips), and a sideways drag across the row scrubs, so thin bars are easy to pick. -->
      <div
        role="group"
        aria-label="Readiness over the last 14 days. Tap a day for details."
        class="flex items-end h-[84px] -mx-0.5 touch-pan-y select-none"
        onpointerdown={picker.down}
        onpointermove={(e) => picker.move(e, trend.length)}
        onpointerup={picker.end}
        onpointercancel={picker.end}
      >
        {#each trend as t, i (t.date)}
          <button
            type="button"
            aria-label="{format(new Date(t.date + 'T12:00:00'), 'EEEE d MMMM')}: readiness {t.score ?? 'no data'}"
            aria-pressed={i === shownIndex}
            class="flex-1 h-full px-0.5 py-0 border-0 bg-transparent flex items-end cursor-pointer"
            style="-webkit-tap-highlight-color: transparent"
            onclick={() => picker.click(i)}
            onpointerenter={(e) => picker.enter(e, i)}
            onpointerleave={(e) => picker.leave(e)}
          >
            <span
              class="block w-full rounded-[5px]"
              style="height: {t.score != null ? Math.max(4, Math.round((t.score / 100) * 84)) : 4}px; background: {t.score != null ? bandColor(t.score) : 'var(--bg3)'}; opacity: {i === shownIndex ? 1 : 0.4}"
            ></span>
          </button>
        {/each}
      </div>
      <div class="flex justify-between font-mono text-[11px] text-text2">
        <span>{format(new Date(last14[0] + 'T12:00:00'), 'd MMM')}</span>
        <span>{format(new Date(last14[7] + 'T12:00:00'), 'd MMM')}</span>
        <span class="text-text0">Today</span>
      </div>
      {#if shownDay?.workouts.length}
        <p class="m-0 text-xs text-text2 truncate">{shownDay.workouts.join(' · ')}</p>
      {/if}
    </section>

    <!-- What it means today -->
    <section aria-label="What it means today" class="flex flex-col gap-3 p-5 rounded-[24px] bg-blue-dim border border-blue/25">
      <span class="font-mono text-[11px] text-blue">What it means today</span>
      <p class="m-0 text-[15px] leading-normal text-text0">
        {#if waiting}
          {#if session}Today's session is <strong class="font-medium">{session.title}</strong>.{' '}{/if}Today isn't scored until your sleep syncs, so go by feel for now.
        {:else if session}
          {#if band === 'low'}
            Swap <strong class="font-medium">{session.title}</strong> for an easy session or rest.
          {:else if band === 'high'}
            You're ready for <strong class="font-medium">{session.title}</strong> — push it if it feels good.
          {:else}
            Do <strong class="font-medium">{session.title}</strong> as written. If the first hard block feels above 7/10, cut it short.
          {/if}
        {:else}
          {hasPlan ? 'Nothing planned today. ' : ''}{band === 'low' ? 'Rest or keep any movement very easy.' : band === 'high' ? 'A good day to add quality work if you want it.' : 'An easy aerobic session or a rest day both fit.'}
        {/if}
      </p>
      <div class="grid grid-cols-3 gap-1.5 text-[11px] text-center">
        {#each (['low', 'mid', 'high'] as const) as b (b)}
          <span class="py-2 px-1 rounded-[10px] {band === b && !waiting ?'bg-bg0 border border-blue text-text0' : 'bg-bg3 text-text2'}">{bandCopy(b, hasPlan).range}<br />{bandCopy(b, hasPlan).action}</span>
        {/each}
      </div>
      {#if session}
        <button type="button" class="h-12 rounded-[14px] border-0 bg-blue text-[#0B1420] text-sm font-medium cursor-pointer" onclick={() => navTo('/plan')}>Open today's session</button>
      {/if}
    </section>

    <!-- Data note + explainer -->
    <div class="flex gap-3 items-start px-4 py-3.5 rounded-[18px] bg-bg1 border border-dashed border-border">
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true" class="shrink-0 mt-px text-text2"><circle cx="12" cy="12" r="9"></circle><path d="M12 11v5M12 8h.01"></path></svg>
      <span class="flex flex-col gap-1.5 text-[13px] leading-[1.45] text-text1">
        {#if breakdown.recovery == null}
          <span><span class="text-text0 font-medium">Based on form only.</span> Last night's recovery hasn't synced yet, so this will move once your watch logs sleep.</span>
        {:else}
          <span><span class="text-text0 font-medium">Based on recovery + form.</span> When last night's recovery hasn't synced yet, readiness uses form only and this card says so.</span>
        {/if}
        {#if current.isStale || (current.row && !current.hasTodayRow)}
          <span>Using data from {current.date ? format(new Date(current.date + 'T12:00:00'), 'EEE d MMM') : 'an earlier day'} — sync your device for today's numbers.</span>
        {/if}
        <span><span class="text-text0 font-medium">Readiness vs recovery:</span> recovery is how your body bounced back overnight; readiness is whether today is a day to train hard.</span>
      </span>
    </div>
  {/if}
  <HealthEstimateNote />
</div>
