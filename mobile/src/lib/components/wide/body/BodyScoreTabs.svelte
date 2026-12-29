<script lang="ts" module>
  /** Set when a tab was picked from the keyboard: the next page's tabs take focus back. */
  let refocusTab = false;
</script>

<script lang="ts">
  /**
   * Wide Body view: the three score tiles (design: WBody). They act as tabs, switching
   * between /recovery, /sleep and /strain; the picked day carries over via bodyDate.
   */
  import { goto } from '$app/navigation';
  import { today as currentDay } from '$lib/stores/today';
  import { onMount } from 'svelte';
  import { athleteStore } from '$lib/stores/athleteStore.svelte';
  import { boundedScoreCssColor } from '$lib/scoreColors';
  import { baselineBefore, dayStrain, finite, formatMinutes, workoutsOn } from '$lib/utils/bodyWide';

  type Tab = 'recovery' | 'sleep' | 'strain';
  let { active, day }: { active: Tab; day: string } = $props();

  const C = 302; // 2πr for r = 48

  const series = $derived((athleteStore.biometrics?.series ?? []) as Record<string, any>[]);
  const todayStr = $derived(currentDay.str);
  const dayRow = $derived(series.find((r) => r?.date === day) ?? null);
  // Nothing is carried over from an earlier night: before last night syncs, the tiles say so
  // instead of showing yesterday's recovery and sleep as today's.
  const recoveryRow = $derived(dayRow);
  const sleepRow = $derived(dayRow);

  function pos(v: unknown): number | null {
    const n = finite(v);
    return n !== null && n > 0 ? n : null;
  }

  const recovery = $derived.by(() => {
    const score = pos(recoveryRow?.recovery_score);
    if (score === null)
      return {
        value: '--',
        p: 0,
        color: 'var(--text2)',
        state: 'No score',
        blurb: day === todayStr ? 'Last night has not synced yet.' : 'Recovery needs an overnight reading from WHOOP or Garmin.'
      };
    const bits: string[] = [];
    const hrv = pos(recoveryRow?.hrv_rmssd);
    const hrvBase = baselineBefore(series, day, 'hrv_rmssd');
    if (hrv !== null && hrvBase !== null) {
      const pct = ((hrv - hrvBase) / hrvBase) * 100;
      bits.push(Math.abs(pct) < 3 ? 'HRV at baseline' : `HRV ${pct > 0 ? 'above' : 'below'} baseline`);
    }
    const rhr = pos(recoveryRow?.resting_hr);
    const rhrBase = baselineBefore(series, day, 'resting_hr');
    if (rhr !== null && rhrBase !== null) {
      const d = Math.round(rhr - rhrBase);
      bits.push(d === 0 ? 'resting HR steady' : `resting HR ${d > 0 ? 'up' : 'down'}`);
    }
    const blurb = bits.length ? bits.join(', ').replace(/^./, (c) => c.toUpperCase()) + '.' : '';
    const s = Math.round(score);
    return {
      value: `${s}%`,
      p: s,
      color: boundedScoreCssColor(s),
      state: s >= 67 ? 'Recovered' : s >= 34 ? 'Moderate' : 'Fatigued',
      blurb
    };
  });

  const sleep = $derived.by(() => {
    const mins = pos(sleepRow?.sleep_duration_min);
    const score = pos(sleepRow?.sleep_score);
    if (mins === null && score === null)
      return {
        value: '--',
        p: 0,
        color: 'var(--text2)',
        state: 'No sleep',
        blurb: day === todayStr ? 'Last night has not synced yet.' : 'Nothing recorded for this night.'
      };
    let inBed = pos(sleepRow?.sleep_in_bed_min);
    if (inBed === null && sleepRow?.sleep_bedtime && sleepRow?.sleep_wakeup) {
      const span = (Date.parse(sleepRow.sleep_wakeup) - Date.parse(sleepRow.sleep_bedtime)) / 60000;
      if (span > 0) inBed = span;
    }
    const bits: string[] = [];
    if (mins !== null && inBed !== null && inBed > 0) bits.push(`${Math.min(100, Math.round((mins / inBed) * 100))}% efficient`);
    const debt = finite(sleepRow?.sleep_debt_min);
    if (debt !== null) bits.push(debt <= 0 ? 'no sleep debt' : `${Math.round(debt)} min of debt left`);
    return {
      value: score !== null ? String(Math.round(score)) : '--',
      p: score ?? 0,
      color: score !== null ? boundedScoreCssColor(score) : 'var(--text2)',
      state: mins !== null ? `${formatMinutes(mins)} asleep` : 'Asleep: --',
      blurb: bits.length ? bits.join(' · ').replace(/^./, (c) => c.toUpperCase()) + '.' : ''
    };
  });

  const strain = $derived.by(() => {
    const ws = workoutsOn(athleteStore.workouts as Record<string, any>[] | undefined, day, athleteStore.workoutsByLocalDay);
    const r = dayStrain(dayRow, ws);
    const tss = ws.reduce((a, w) => a + (pos(w?.tss) ?? 0), 0);
    const blurb = ws.length
      ? `${ws.length} workout${ws.length > 1 ? 's' : ''}${tss > 0 ? ` · ${Math.round(tss)} TSS` : ''}.`
      : r.score > 0
        ? 'No workouts; all-day activity only.'
        : 'No workouts logged.';
    return {
      value: r.score > 0 || ws.length ? String(r.score) : '--',
      p: r.score,
      color: 'var(--blue)',
      state: r.score >= 67 ? 'High' : r.score >= 34 ? 'Moderate' : r.score > 0 ? 'Light' : 'Rest',
      blurb
    };
  });

  const tiles = $derived([
    { id: 'recovery' as const, name: 'Recovery', href: '/recovery', ...recovery },
    { id: 'sleep' as const, name: 'Sleep', href: '/sleep', ...sleep },
    { id: 'strain' as const, name: 'Strain', href: '/strain', ...strain }
  ]);

  function pick(t: Tab, href: string, fromKeyboard = false) {
    if (t === active) return;
    // Each tab is its own page, so this component is replaced: keep keyboard focus on the tabs.
    refocusTab = fromKeyboard || refocusTab;
    void goto(href, { keepFocus: true, noScroll: true });
  }

  // ARIA tabs: one tab stop (the active tab); Left / Right / Home / End move between tabs,
  // Enter or Space opens the focused one.
  let tabEls = $state<HTMLButtonElement[]>([]);
  function onKey(e: KeyboardEvent, i: number) {
    const n = tiles.length;
    const to =
      e.key === 'ArrowRight' ? (i + 1) % n : e.key === 'ArrowLeft' ? (i - 1 + n) % n : e.key === 'Home' ? 0 : e.key === 'End' ? n - 1 : -1;
    if (to < 0) return;
    e.preventDefault();
    tabEls[to]?.focus();
  }
  onMount(() => {
    if (!refocusTab) return;
    refocusTab = false;
    tabEls[tiles.findIndex((t) => t.id === active)]?.focus();
  });
</script>

<!-- Ring beside the text from 1280 px; above it on narrower wide screens, where a third of the row is too narrow for both. -->
<div role="tablist" aria-label="Body scores" class="grid grid-cols-3 gap-4">
  {#each tiles as t, i (t.id)}
    {@const on = t.id === active}
    <button
      bind:this={tabEls[i]}
      type="button"
      role="tab"
      aria-selected={on}
      tabindex={on ? 0 : -1}
      onkeydown={(e) => onKey(e, i)}
      class="min-w-0 rounded-[24px] p-5 flex flex-col items-start xl:flex-row xl:items-center gap-4 text-left cursor-pointer text-text0 border transition-colors {on ? 'bg-accent-surface border-blue' : 'bg-bg2 border-border hover:border-popover-border'}"
      onclick={(e) => pick(t.id, t.href, e.detail === 0)}
    >
      <span class="relative flex-none w-[104px] h-[104px]">
        <svg width="104" height="104" viewBox="0 0 112 112" aria-hidden="true" class="block -rotate-90">
          <circle cx="56" cy="56" r="48" fill="none" stroke="var(--border)" stroke-width="8"></circle>
          {#if t.p > 0}
            <circle cx="56" cy="56" r="48" fill="none" stroke={t.color} stroke-width="8" stroke-linecap="round" stroke-dasharray="{Math.round((C * Math.min(t.p, 100)) / 100)} {C}"></circle>
          {/if}
        </svg>
        <span class="absolute inset-0 flex items-center justify-center font-display text-[38px] leading-none">{t.value}</span>
      </span>
      <span class="flex flex-col gap-1.5 min-w-0">
        <span class="font-mono text-[11px] {on ? 'text-text0' : 'text-text2'}">{t.name}</span>
        <span class="text-[13px] font-medium" style="color: {t.color}">{t.state}</span>
        {#if t.blurb}<span class="text-[13px] leading-[1.45] text-text1">{t.blurb}</span>{/if}
      </span>
    </button>
  {/each}
</div>
