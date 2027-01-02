<script lang="ts">
  import AnalysisTip from '$lib/components/ui/AnalysisTip.svelte';
  /**
   * Wide Body view, Strain (design: WBody): what built the day's strain (workouts, then
   * wearable all-day activity), load balance for the day, and strain over the last 7 days.
   */
  import { format, parseISO } from 'date-fns';
  import { today as currentDay } from '$lib/stores/today';
  import { formCssColor } from '$lib/scoreColors';
  import { ownStrainNote, workoutMeta, type DayStrain } from '$lib/utils/bodyWide';

  /** `hasData`: the day has a synced row or a workout, so a 0 is a real 0 (else "--"). */
  type Day = { date: string; score: number; hasData?: boolean };
  /** The bar label and the header read the same: 0 for a synced day with no strain, "--" with no data. */
  const shown = (d: Day | undefined, score: number) => (score > 0 || d?.hasData !== false ? String(score) : '--');
  let {
    day,
    strain,
    ctl,
    atl,
    tsb,
    days,
    selected,
    onSelect
  }: {
    day: string;
    strain: DayStrain;
    ctl: number | null;
    atl: number | null;
    tsb: number | null;
    days: Day[];
    selected: number;
    onSelect: (i: number) => void;
  } = $props();

  const isToday = $derived(day === currentDay.str);
  const heading = $derived(isToday ? "What built today's strain" : `What built ${format(parseISO(day), 'EEEE')}'s strain`);
  /**
   * Bar segments on the 0–100 scale: heart rate (workout zones and all-day activity, blue),
   * then muscular load (session effort, blue-grey), then the unused rest of the scale.
   * Styled like the Heart-rate zones bar (separate rounded pills, 4 px gaps).
   */
  const barSegments = $derived.by(() => {
    const segs = [
      { color: 'var(--blue)', pct: strain.cardio },
      { color: 'var(--steel)', pct: strain.muscular }
    ].filter((s) => s.pct > 0);
    const rest = 100 - segs.reduce((a, s) => a + s.pct, 0);
    return rest > 0 ? [...segs, { color: 'var(--border)', pct: rest }] : segs;
  });
  const maxDay = $derived(Math.max(100, ...days.map((d) => d.score)));

  function fmt1(v: number | null): string {
    return v === null ? '--' : v.toFixed(1);
  }
</script>

<div class="flex-1 min-h-0 portrait:flex-none grid grid-cols-[minmax(0,1.15fr)_minmax(0,1fr)] gap-4">
  <section aria-label="Contributing" class="bg-bg2 border border-border rounded-[24px] px-6 py-5 flex flex-col gap-3.5">
    <div class="flex justify-between items-baseline">
      <h2 class="m-0 font-display font-normal text-[26px]">{heading}</h2>
      <span class="font-mono text-[11px] text-text2">{shown(days[selected], strain.score)} / 100</span>
    </div>
    <!-- Heart rate, then muscular, then the unused scale. -->
    <div class="flex flex-col gap-2">
      <div class="flex gap-1 h-2.5" aria-hidden="true">
        {#each barSegments as seg, i (i)}
          <span class="rounded-[3px]" style="flex: {seg.pct} 1 0; min-width: 4px; background: {seg.color}"></span>
        {/each}
      </div>
      {#if strain.score > 0 && strain.hasLoads}
        <span class="flex items-center gap-4 text-[12px] text-text1 tabular-nums">
          <span class="inline-flex items-center gap-2"><span aria-hidden="true" class="w-2 h-2 rounded-sm bg-blue"></span>Heart rate {strain.cardio}</span>
          <span class="inline-flex items-center gap-2"><span aria-hidden="true" class="w-2 h-2 rounded-sm bg-steel"></span>Muscular {strain.muscular}</span>
        </span>
        <p class="m-0 text-[12px] leading-4 text-text2 text-pretty">Muscular load is session effort × time × sport, for work heart rate misses</p>
      {/if}
    </div>
    {#if strain.workouts.length === 0 && strain.activity === 0}
      <p class="m-0 text-[13px] text-text2">No workouts or all-day activity recorded for this day.</p>
    {/if}
    {#each strain.workouts as p (p.workout.id ?? p.workout.started_at)}
      <!-- The session's time in each heart-rate zone, as on the phone Strain page. -->
      {@const zp = [1, 2, 3, 4, 5].map((z) => Number((p.workout as Record<string, unknown>)[`hr_zone_${z}_pct`]) || 0)}
      <a
        href="/training?workout_id={encodeURIComponent(String(p.workout.id))}"
        class="flex flex-col gap-2 px-4 py-3.5 rounded-2xl bg-bg1 border border-rail-border no-underline text-text0 hover:border-popover-border"
      >
        <span class="flex justify-between gap-3"><span class="text-[14px] font-medium truncate">{p.workout.title || 'Workout'}</span><span class="font-mono text-[14px] text-blue" title="Adds {p.value} to the day's strain">+{p.value}</span></span>
        {#if zp.some((v) => v > 0)}
          <span aria-hidden="true" class="flex gap-1 h-1.5">
            {#each zp as v, i (i)}
              {#if v > 0}<span class="rounded-[3px]" style="flex: {v} 1 0; background: var(--zone-{i + 1})"></span>{/if}
            {/each}
          </span>
        {/if}
        <span class="text-[12px] text-text2">{[workoutMeta(p.workout), p.muscular > 0 ? `Heart rate ${p.cardio} · Muscular ${p.muscular}` : null, ownStrainNote(p), 'open workout'].filter(Boolean).join(' · ')}</span>
      </a>
    {/each}
    {#if strain.activity > 0}
      <div class="flex flex-col gap-2 px-4 py-3.5 rounded-2xl bg-bg1 border border-rail-border">
        <span class="flex justify-between"><span class="text-[14px] font-medium">Daily activity</span><span class="font-mono text-[14px] text-text1">+{strain.activity}</span></span>
        <span aria-hidden="true" class="flex gap-1 h-1.5">
          <span class="rounded-[3px] bg-blue" style="flex: {strain.activity} 1 0; min-width: 4px"></span>
          {#if strain.activity < 100}<span class="rounded-[3px] bg-border" style="flex: {100 - strain.activity} 1 0"></span>{/if}
        </span>
        <span class="text-[12px] text-text2">Time active outside workouts, from your all-day heart rate</span>
      </div>
    {/if}
    <div class="mt-auto"><AnalysisTip kind="strain" {day} variant="inset" /></div>
  </section>

  <section aria-label="Load balance" class="bg-bg2 border border-border rounded-[24px] px-6 py-5 flex flex-col gap-3.5">
    <h2 class="m-0 font-display font-normal text-[26px]">Load balance</h2>
    <dl class="m-0 grid grid-cols-3 gap-2">
      <div class="p-3 rounded-[14px] bg-bg1 flex flex-col-reverse gap-0.5"><dt class="text-[11px] text-text2">Fitness</dt><dd class="m-0 text-[20px] font-medium">{fmt1(ctl)}</dd></div>
      <div class="p-3 rounded-[14px] bg-bg1 flex flex-col-reverse gap-0.5"><dt class="text-[11px] text-text2">Fatigue</dt><dd class="m-0 text-[20px] font-medium">{fmt1(atl)}</dd></div>
      <div class="p-3 rounded-[14px] bg-bg1 flex flex-col-reverse gap-0.5">
        <dt class="text-[11px] text-text2">Form</dt>
        <dd class="m-0 text-[20px] font-medium" style={tsb === null ? '' : `color: ${formCssColor(tsb)}`}>{tsb === null ? '--' : `${tsb > 0 ? '+' : ''}${tsb.toFixed(1)}`}</dd>
      </div>
    </dl>
    <span class="font-mono text-[11px] text-text2">Strain · last 7 days</span>
    <div class="flex-1 min-h-28 portrait:min-h-[200px] flex items-end gap-2">
      {#each days as d, i (d.date)}
        {@const on = i === selected}
        <button
          type="button"
          class="flex-1 h-full p-0 border-0 bg-transparent cursor-pointer flex flex-col justify-end items-stretch gap-1.5"
          aria-label="{format(parseISO(d.date), 'EEE d MMM')}: strain {d.score}"
          aria-pressed={on}
          onclick={() => onSelect(i)}
        >
          <span class="font-mono text-[11px] text-center {on ? 'text-text0' : 'text-text1'}">{shown(d, d.score)}</span>
          <span aria-hidden="true" class="block rounded-md {on ? 'bg-blue' : 'bg-popover-border'}" style="height: {d.score > 0 ? Math.max(4, Math.round((d.score / maxDay) * 100)) : 2}%"></span>
          <span class="font-mono text-[11px] text-center {on ? 'text-text0' : 'text-text2'}">{format(parseISO(d.date), 'EEEEE')}</span>
        </button>
      {/each}
    </div>
    <a href="/trends" class="text-[13px] text-blue no-underline">See fitness and fatigue trends</a>
  </section>
</div>
