<script lang="ts">
  /**
   * Wide Today: the selected day's session (design: WToday "Session").
   * Move reschedules within the week (swapping with that day's session), with the same rules as
   * /plan: only upcoming sessions that aren't done, never into the past. "Ask coach" / "Add a
   * session" hand the change to the coach, which can pick an alternative workout (the phone
   * sheet's Swap trades days instead, so the label here says who does the swapping).
   */
  import { resolve } from '$app/paths';
  import { format } from 'date-fns';
  import { navTo } from '$lib/nav';
  import { sessionNotesSummary } from '$lib/utils/sessionNotes';
  import type { Workout } from '$lib/types/training';
  import { popoverEscape } from '$lib/actions/anchoredPopover';
  import { useHistoryOverlay } from '$lib/actions/historyOverlay.svelte';
  import {
    ZONE_RANGE_LABEL,
    canMoveSession,
    profileBars,
    sessionTarget,
    sportLabel,
    statDuration,
    swapPartner,
    zoneNumber
  } from './todayWide';

  let {
    workout,
    dayIso,
    todayIso,
    days,
    byIso,
    ftp,
    provisional = false,
    saving = false,
    error = null,
    toast = null,
    onMove,
    onUndo,
    onDismissToast
  }: {
    workout: Workout | null;
    dayIso: string;
    todayIso: string;
    days: Date[];
    byIso: Record<string, Workout[]>;
    ftp: number;
    /** Today's readiness hasn't synced yet. */
    provisional?: boolean;
    saving?: boolean;
    error?: string | null;
    toast?: string | null;
    onMove: (targetIso: string) => void;
    onUndo: () => void;
    onDismissToast: () => void;
  } = $props();

  const day = $derived(new Date(dayIso + 'T12:00:00'));
  const isToday = $derived(dayIso === todayIso);
  const dayLabel = $derived(isToday ? 'Today' : format(day, 'EEE d MMM'));
  /** Strength / mobility: no zone in the kicker and grey bars, as on the Plan. */
  const noZone = $derived(workout?.sport === 'strength' || workout?.sport === 'mobility');
  const kicker = $derived(
    workout
      ? [dayLabel, sportLabel(workout.sport), noZone ? '' : (ZONE_RANGE_LABEL[workout.primary_zone] ?? '')].filter(Boolean).join(' · ')
      : `${dayLabel} · Rest`
  );
  const bars = $derived(profileBars(workout));
  /** Long interval sets (e.g. 40 × 25 m): one bar per step at its exact share of the session,
   * with the separator drawn inside each bar so gaps don't eat the time axis. */
  const dense = $derived(bars.length > 16);
  const totalGrow = $derived(bars.reduce((s, b) => s + b.grow, 0) || 1);
  const canMove = $derived(!!workout && canMoveSession(workout, todayIso));

  let menu = $state<'move' | null>(null);
  $effect(() => {
    void dayIso;
    menu = null;
  });
  // Esc closes the "Move to" menu (and only the menu: the helper claims the key).
  $effect(() => {
    if (menu !== 'move') return;
    return popoverEscape(() => (menu = null));
  });
  // Back closes the menu (not the page).
  useHistoryOverlay(() => menu === 'move', () => (menu = null));

  const week = $derived(days.flatMap((d) => byIso[format(d, 'yyyy-MM-dd')] ?? []));

  const moveTargets = $derived(
    days
      .map((d) => format(d, 'yyyy-MM-dd'))
      .filter((iso) => iso !== dayIso)
      .map((iso) => {
        const others = (byIso[iso] ?? []).filter((w) => w.id !== workout?.id);
        const other = workout ? swapPartner(workout, iso, week, todayIso) : null;
        const past = iso < todayIso;
        const stay = others.length - (other ? 1 : 0);
        return {
          iso,
          label: format(new Date(iso + 'T12:00:00'), 'EEEE d MMM'),
          hint: past
            ? 'In the past'
            : other
              ? `Swaps with ${other.title}${stay > 0 ? ` (${stay} more stays)` : ''}`
              : others.length
                ? `Joins ${others.length === 1 ? others[0].title : `${others.length} sessions`}`
                : 'Nothing planned',
          zone: other ? zoneNumber(other.primary_zone) : 0,
          disabled: past
        };
      })
  );

  function swap() {
    const when = isToday ? 'today' : `on ${format(day, 'EEEE d MMM')}`;
    const prompt = workout
      ? `Swap my ${workout.title} ${when} for something else.`
      : `Add a session to my plan ${when}: `;
    navTo(`/chat?prompt=${encodeURIComponent(prompt)}`);
  }

  function pick(iso: string) {
    menu = null;
    onMove(iso);
  }

  const ghost =
    'h-12 px-5 rounded-[14px] border border-popover-border bg-transparent text-text0 text-[14px] font-medium cursor-pointer hover:border-text3 disabled:opacity-50 disabled:cursor-default';
</script>

<section aria-label="Session" class="relative {menu ? 'z-[6]' : 'z-[4]'} bg-bg2 border border-border rounded-[28px] p-7 flex flex-col gap-4">
  <div class="flex justify-between items-center gap-4">
    <span class="font-mono text-[11px] text-blue">{kicker}{provisional && isToday && workout ? ' · provisional' : ''}</span>
    {#if workout}
      <a
        href={resolve(`/plan?session=${encodeURIComponent(workout.id)}`)}
        class="flex items-center gap-1 text-[13px] text-text1 no-underline hover:text-text0"
      >Session details<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="m9 6 6 6-6 6"></path></svg></a>
    {/if}
  </div>

  <div class="flex justify-between gap-6 items-end flex-wrap">
    <div class="flex flex-col gap-1.5 max-w-[360px] min-w-0">
      <h2 class="m-0 font-display font-normal text-[44px] leading-none">{workout ? workout.title : 'Rest day'}</h2>
      <p class="m-0 text-[15px] leading-normal text-text1">
        {#if !workout}
          Nothing planned. Sleep in, eat well, maybe a walk. Ask your coach if you want to add something.
        {:else if provisional && isToday}
          Your coach will confirm or adjust this once recovery comes in. Training before then? Go by feel and ease off if it feels harder than it should.
        {:else}
          {sessionNotesSummary(workout.description)}
        {/if}
      </p>
    </div>
    {#if workout}
      <dl class="m-0 flex gap-7">
        <div class="flex flex-col-reverse gap-0.5"><dt class="text-[12px] text-text2">Duration</dt><dd class="m-0 text-[28px] font-medium tracking-[-0.02em]">{statDuration(workout.duration_minutes)}</dd></div>
        <div class="flex flex-col-reverse gap-0.5"><dt class="text-[12px] text-text2">Target</dt><dd class="m-0 text-[28px] font-medium tracking-[-0.02em]">{sessionTarget(workout, ftp)}</dd></div>
        <div class="flex flex-col-reverse gap-0.5"><dt class="text-[12px] text-text2">TSS</dt><dd class="m-0 text-[28px] font-medium tracking-[-0.02em]">{workout.projected_tss ? Math.round(workout.projected_tss) : '—'}</dd></div>
      </dl>
    {/if}
  </div>

  <div role="img" aria-label={workout ? `${workout.title} workout profile` : 'No session'} class="flex items-end h-24 {dense ? '' : 'gap-1'}">
    {#each bars as b, i (i)}
      <span
        class="block rounded {dense ? 'border-r border-transparent bg-clip-padding' : ''}"
        style="flex: {dense ? `0 0 ${(b.grow / totalGrow) * 100}%` : `${b.grow} 1 0`}; height: {b.pct}%; background: {!noZone && b.zone > 0 ? `var(--zone-${b.zone})` : 'var(--text2)'}"
        title={b.name || undefined}
      ></span>
    {/each}
  </div>

  <div class="relative flex gap-2.5 items-center">
    <button type="button" class={ghost} title={workout ? 'Ask your coach to swap this session for a different one' : undefined} onclick={swap}>{workout ? 'Ask coach' : 'Add a session'}</button>
    {#if canMove}
      <button
        type="button"
        class={ghost}
        aria-expanded={menu === 'move'}
        aria-haspopup="menu"
        disabled={saving}
        onclick={() => (menu = menu === 'move' ? null : 'move')}
      >{saving ? 'Moving…' : 'Move'}</button>
    {/if}
    {#if menu === 'move'}
      <div class="fixed inset-0 z-[3]" aria-hidden="true" onclick={() => (menu = null)}></div>
      <div
        role="menu"
        aria-label="Move to"
        class="absolute left-0 top-14 z-30 w-[340px] p-2 rounded-[18px] bg-popover border border-popover-border shadow-[0_18px_44px_rgba(0,0,0,0.5)] flex flex-col gap-0.5"
      >
        <span class="px-2.5 py-1.5 font-mono text-[11px] text-text2">Move to</span>
        {#each moveTargets as t (t.iso)}
          <button
            type="button"
            role="menuitem"
            disabled={t.disabled}
            class="flex items-center gap-2.5 p-2.5 border-0 rounded-xl bg-transparent text-text0 text-[14px] text-left cursor-pointer hover:bg-border disabled:opacity-40 disabled:cursor-default disabled:hover:bg-transparent"
            onclick={() => pick(t.iso)}
          >
            <span aria-hidden="true" class="flex-none w-1 h-8 rounded-sm" style="background: {t.zone ? `var(--zone-${t.zone})` : 'var(--bg3)'}"></span>
            <span class="flex-1 flex flex-col gap-px"><span>{t.label}</span><span class="text-[12px] text-text2">{t.hint}</span></span>
          </button>
        {/each}
      </div>
    {/if}
  </div>

  {#if error}
    <p role="alert" class="m-0 text-[13px] text-red">{error}</p>
  {/if}
  {#if toast}
    <div role="status" class="flex items-center gap-3 px-3.5 py-2.5 rounded-[14px] bg-accent-surface border border-accent-surface-border text-[13px]">
      <span class="flex-1">{toast}</span>
      <button type="button" class="h-8 px-2.5 border-0 rounded-lg bg-transparent text-blue text-[13px] font-medium cursor-pointer disabled:opacity-50" disabled={saving} onclick={onUndo}>Undo</button>
      <button type="button" aria-label="Dismiss" class="w-8 h-8 border-0 rounded-lg bg-transparent text-text2 cursor-pointer" onclick={onDismissToast}>
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18"></path></svg>
      </button>
    </div>
  {/if}
</section>
