<script lang="ts">
  import { WEEK_STARTS_ON } from '$lib/utils/week';
  /**
   * Wide (tablet / desktop) Trends & zones (design: WTrends): stat tiles, training load,
   * weekly TSS and time in zones side by side. Selecting a week in either chart also
   * points the zones panel at that week.
   */
  import { onMount, untrack } from 'svelte';
  import { addDays, differenceInCalendarDays, format, startOfWeek } from 'date-fns';
  import { api } from '$lib/api';
  import { planStore } from '$lib/stores/planStore.svelte';
  import { isPremiumRequired } from '$lib/apiError';
  import type { Workout } from '$lib/types/training';
  import { athleteStore } from '$lib/stores/athleteStore.svelte';
  import { authStore } from '$lib/stores/authStore.svelte';
  import { formCssColor } from '$lib/scoreColors';
  import EmptyStateCard from '$lib/components/ui/EmptyStateCard.svelte';
  import AnalysisTip from '$lib/components/ui/AnalysisTip.svelte';
  import LoadChart from './LoadChart.svelte';
  import WeeklyTssChart from './WeeklyTssChart.svelte';
  import ZonesPanel from './ZonesPanel.svelte';
  import { clampWeeksBack, rampRatePerWeek, rangeStart, weeklyBuckets, type LoadRow, type ZonePeriod } from './trendsWide';

  /** Weeks shown (6, 12 or 26); the page's header tabs drive it. */
  let { range }: { range: number } = $props();

  const MAX_WEEKS = 26;
  const today = new Date();
  let rows = $state<LoadRow[]>([]);
  let loaded = $state(false);

  /** Plans are premium: free accounts don't fetch them, so no planned bars or legend. */
  const hasPlan = $derived(authStore.premium);
  onMount(async () => {
    athleteStore.fetchAll();
    const start = format(rangeStart(today, MAX_WEEKS), 'yyyy-MM-dd');
    const metrics = await api.get<{ trainingLoadData?: LoadRow[] }>(
      `/v1/athlete/metrics?start_date=${start}&end_date=${format(today, 'yyyy-MM-dd')}`
    );
    rows = metrics?.trainingLoadData ?? [];
    loaded = true;
  });
  let planFetched = false;
  /** The plan request failed: say so with Retry rather than drawing weeks with no plan. */
  let planFailed = $state(false);
  let planRetrying = $state(false);
  const planStart = format(rangeStart(today, MAX_WEEKS), 'yyyy-MM-dd');
  const planEnd = format(addDays(startOfWeek(today, { weekStartsOn: WEEK_STARTS_ON }), 6), 'yyyy-MM-dd');
  /** 26 weeks of plan from the shared cache (the phone Trends' 12 weeks then need no request). */
  const planned = $derived<Workout[]>(planStore.slice(planStart, planEnd));
  async function loadPlan() {
    try {
      await planStore.ensureRange(planStart, planEnd);
      planFailed = false;
    } catch (e) {
      planFailed = !isPremiumRequired(e);
    }
  }
  async function retryPlan() {
    planRetrying = true;
    try {
      await loadPlan();
    } finally {
      planRetrying = false;
    }
  }
  $effect(() => {
    if (!hasPlan || planFetched) return;
    planFetched = true;
    void loadPlan();
  });

  const weeks = $derived(weeklyBuckets(rows, hasPlan ? planned : [], range, today));
  /** Selected week as weeks before the current one (stable across range changes). */
  let selBack = $state(0);
  const sel = $derived(weeks.length - 1 - clampWeeksBack(selBack, weeks.length));

  let zonePeriod = $state<ZonePeriod>('week');
  let zoneOffset = $state(0);
  function selectWeek(i: number) {
    const w = weeks[i];
    if (!w) return;
    selBack = Math.round(differenceInCalendarDays(startOfWeek(today, { weekStartsOn: WEEK_STARTS_ON }), w.start) / 7);
    zonePeriod = 'week';
    zoneOffset = -selBack;
  }
  // The chart and the zones panel show the same week: paging the zones by week moves the
  // chart selection, and both stay inside the range (a shorter range pulls an older pick
  // in to its oldest week, in both places).
  $effect(() => {
    const n = range;
    if (zonePeriod === 'week') {
      const back = clampWeeksBack(-zoneOffset, n);
      if (zoneOffset !== -back) zoneOffset = -back;
      selBack = back;
    } else {
      selBack = clampWeeksBack(untrack(() => selBack), n);
    }
  });

  const latest = $derived(rows.length ? [...rows].sort((a, b) => a.date.localeCompare(b.date))[rows.length - 1] : null);
  const ramp = $derived(rampRatePerWeek(rows));
  const ftp = $derived(Number(athleteStore.profile?.ftp_watts) || 0);
  const lthr = $derived(Number((athleteStore.profile as any)?.lthr ?? (athleteStore.profile as any)?.threshold_hr) || 0);
  const hrZones = $derived(athleteStore.profile?.hr_zones?.zones ?? []);

  const fmt1 = (n: number | null | undefined) => (n == null || !Number.isFinite(Number(n)) ? '--' : Number(n).toFixed(1));
  const tsb = $derived(latest ? (latest.tsb ?? (Number(latest.ctl) || 0) - (Number(latest.atl) || 0)) : null);
  const tiles = $derived([
    { k: 'Fitness', sub: 'CTL', v: fmt1(latest?.ctl), color: '' },
    { k: 'Fatigue', sub: 'ATL', v: fmt1(latest?.atl), color: '' },
    { k: 'Form', sub: 'TSB', v: tsb == null ? '--' : `${tsb > 0 ? '+' : ''}${tsb.toFixed(1)}`, color: tsb == null ? '' : formCssColor(tsb) },
    { k: 'FTP', sub: lthr ? `LTHR ${lthr}` : '', v: ftp ? `${ftp} W` : '--', color: '' },
    { k: 'Ramp rate', sub: '4 wk', v: ramp == null ? '--' : `${ramp > 0 ? '+' : ''}${ramp.toFixed(1)}/wk`, color: '' }
  ]);
</script>

{#if loaded && rows.length === 0}
  <EmptyStateCard icon="pulse" eyebrow="Nothing yet" title="No trends yet" message="Fitness and fatigue trends appear once a few weeks of workouts have synced or been logged." />
{:else}
  <div class="flex-1 min-[1100px]:min-h-0 flex flex-col gap-5">
    <!-- Five across from ~1100 px; three over two on narrower wide screens so values fit. -->
    <dl class="m-0 grid grid-cols-6 min-[1100px]:grid-cols-5 gap-2.5">
      {#each tiles as t, i (t.k)}
        <div class="bg-bg2 border border-border rounded-[18px] px-4 py-3.5 flex flex-col-reverse gap-1 min-w-0 {i < 3 ? 'col-span-2' : 'col-span-3'} min-[1100px]:col-span-1">
          <dt class="flex justify-between gap-2 text-[12px] text-text2"><span>{t.k}</span><span class="text-text3 truncate">{t.sub}</span></dt>
          <dd class="m-0 text-[26px] font-medium tracking-[-0.02em] truncate {t.color ? '' : 'text-text0'}" style={t.color ? `color: ${t.color}` : undefined}>{t.v}</dd>
        </div>
      {/each}
    </dl>

    <AnalysisTip kind="training-load" day={format(today, 'yyyy-MM-dd')} />

    <!-- Two columns from ~1100 px, filling the viewport. Stacked on narrower wide screens
         (iPad portrait), where each card keeps its natural height and the page scrolls. -->
    <div class="grid gap-4 grid-cols-1 min-[1100px]:flex-1 min-[1100px]:min-h-0 min-[1100px]:grid-cols-[minmax(0,1.55fr)_minmax(0,1fr)]">
      <div class="flex flex-col gap-4 min-[1100px]:min-h-0">
        {#if loaded}
          <LoadChart {weeks} selected={sel} onselect={selectWeek} />
          <WeeklyTssChart {weeks} selected={sel} onselect={selectWeek} />
          {#if hasPlan && planFailed}
            <p class="m-0 -mt-2 px-1 text-[12px] text-text2">
              Planned TSS couldn't load.
              <button type="button" class="p-0 border-0 bg-transparent text-[12px] text-blue cursor-pointer disabled:opacity-60" onclick={retryPlan} disabled={planRetrying}>{planRetrying ? 'Loading…' : 'Retry'}</button>
            </p>
          {/if}
        {:else}
          <div class="h-72 rounded-[24px] bg-bg2 animate-pulse"></div>
          <div class="h-[240px] rounded-[24px] bg-bg2 animate-pulse"></div>
        {/if}
      </div>
      <ZonesPanel workouts={athleteStore.workouts} {hrZones} {ftp} {lthr} {today} bind:period={zonePeriod} bind:offset={zoneOffset} minWeekOffset={-(range - 1)} />
    </div>
  </div>
{/if}
