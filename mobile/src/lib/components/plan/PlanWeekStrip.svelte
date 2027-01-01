<script lang="ts">
  /**
   * Phone Plan week strip: ‹ [week label ▾] › (+ Today when away from this week) over the
   * seven day buttons. Swipe the strip sideways to move a week; the label opens a calendar to
   * jump to any day. Everything goes through `onselect(iso)`: moving a week keeps the weekday.
   */
  import type { Snippet } from 'svelte';
  import { addDays, format, startOfWeek } from 'date-fns';
  import { WEEK_STARTS_ON } from '$lib/utils/week';
  import DatePicker from '$lib/components/DatePicker.svelte';

  let {
    selectedIso,
    todayIso,
    onselect,
    day
  }: {
    /** Selected day (yyyy-MM-dd); the strip shows its week. */
    selectedIso: string;
    todayIso: string;
    onselect: (iso: string) => void;
    /** Extra content under a day's number (session dot / completion mark). */
    day?: Snippet<[string]>;
  } = $props();

  /** Sideways travel (px) that counts as a swipe; it must also be clearly more sideways than vertical. */
  const SWIPE_PX = 50;

  function parseIso(iso: string): Date {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso);
    return m ? new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]), 12) : new Date();
  }
  const iso = (d: Date) => format(d, 'yyyy-MM-dd');

  const selected = $derived(parseIso(selectedIso));
  const weekStart = $derived(startOfWeek(selected, { weekStartsOn: WEEK_STARTS_ON }));
  const days = $derived(Array.from({ length: 7 }, (_, i) => addDays(weekStart, i)));
  const showsToday = $derived(todayIso >= iso(days[0]) && todayIso <= iso(days[6]));
  const rangeLabel = $derived.by(() => {
    const start = days[0];
    const end = days[6];
    const thisYear = parseIso(todayIso).getFullYear();
    const sameMonth = start.getMonth() === end.getMonth();
    // Day first, like the rest of Plan ("27 Dec"): "3 – 9 Jan", "27 Dec – 2 Jan".
    const base = `${format(start, sameMonth ? 'd' : 'd MMM')} – ${format(end, 'd MMM')}`;
    return start.getFullYear() !== thisYear && end.getFullYear() !== thisYear ? `${base} ${format(end, 'yyyy')}` : base;
  });

  function step(dir: 1 | -1) {
    onselect(iso(addDays(selected, 7 * dir)));
  }

  // --- Swipe: pointer events; `touch-action: pan-y` leaves vertical scrolling to the browser ---
  let start: { x: number; y: number; id: number | undefined } | null = null;
  /** A swipe just ended: swallow the click it would otherwise send to a day button. */
  let swallowClick = false;

  function onPointerDown(e: PointerEvent) {
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    if (start && e.isPrimary === false) return; // a second finger: keep tracking the first
    start = { x: e.clientX, y: e.clientY, id: e.pointerId };
    swallowClick = false;
  }
  function onPointerMove(e: PointerEvent) {
    const s = start;
    if (!s || s.id !== e.pointerId || (e.currentTarget as HTMLElement).hasPointerCapture?.(e.pointerId)) return;
    // Once it's clearly a sideways drag, keep its pointerup even if released off the strip.
    // (Not on pointerdown: a captured tap would send its click to the strip, not the day.)
    const dx = Math.abs(e.clientX - s.x);
    if (dx < 10 || dx < Math.abs(e.clientY - s.y)) return;
    try {
      (e.currentTarget as HTMLElement).setPointerCapture?.(e.pointerId);
    } catch {
      /* pointer already gone */
    }
  }
  function onPointerUp(e: PointerEvent) {
    const s = start;
    start = null;
    if (!s || (s.id !== undefined && e.pointerId !== undefined && s.id !== e.pointerId)) return;
    const dx = e.clientX - s.x;
    const dy = e.clientY - s.y;
    if (Math.abs(dx) < SWIPE_PX || Math.abs(dx) < Math.abs(dy) * 1.5) return;
    swallowClick = true;
    // Touch swipes send no click: don't let a stale flag eat the next keyboard activation.
    setTimeout(() => (swallowClick = false), 0);
    // Finger moved left → content follows it → the next week comes in from the right.
    step(dx < 0 ? 1 : -1);
  }
  function onPointerCancel() {
    start = null;
  }
  function onClickCapture(e: MouseEvent) {
    if (!swallowClick) return;
    swallowClick = false;
    e.stopPropagation();
    e.preventDefault();
  }
</script>

<div class="flex flex-col gap-2">
  <div class="flex items-center gap-1">
    <button
      type="button"
      aria-label="Previous week"
      class="w-11 h-11 shrink-0 rounded-xl border-0 bg-transparent text-text1 flex items-center justify-center cursor-pointer"
      onclick={() => step(-1)}
    >
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="m15 6-6 6 6 6"></path></svg>
    </button>
    <div class="flex-1 min-w-0">
      <DatePicker
        value={selectedIso}
        label={rangeLabel}
        ariaLabel="Pick a week, showing {rangeLabel}"
        align="center"
        buttonClass="h-11 px-3 !justify-center !bg-transparent !border-transparent rounded-xl text-[15px] font-medium text-text0"
        onchange={(v) => onselect(v)}
      />
    </div>
    <button
      type="button"
      aria-label="Next week"
      class="w-11 h-11 shrink-0 rounded-xl border-0 bg-transparent text-text1 flex items-center justify-center cursor-pointer"
      onclick={() => step(1)}
    >
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="m9 6 6 6-6 6"></path></svg>
    </button>
    {#if !showsToday}
      <button
        type="button"
        aria-label="Go to today"
        class="shrink-0 h-11 px-4 rounded-[14px] border-0 bg-blue text-on-accent text-[13px] font-medium cursor-pointer"
        onclick={() => onselect(todayIso)}
      >Today</button>
    {/if}
  </div>

  <p class="sr-only" aria-live="polite">Showing {rangeLabel}</p>
  <!-- svelte-ignore a11y_no_static_element_interactions -->
  <div
    role="tablist"
    aria-label="Week of {rangeLabel}"
    tabindex="-1"
    class="grid grid-cols-7 gap-1.5 select-none"
    style="touch-action: pan-y"
    onpointerdown={onPointerDown}
    onpointermove={onPointerMove}
    onpointerup={onPointerUp}
    onpointercancel={onPointerCancel}
    onclickcapture={onClickCapture}
  >
    {#each days as d (d.toISOString())}
      {@const dIso = iso(d)}
      {@const sel = dIso === selectedIso}
      {@const isToday = dIso === todayIso}
      <button
        type="button"
        role="tab"
        aria-selected={sel}
        aria-current={isToday ? 'date' : undefined}
        aria-label="{isToday ? 'Today, ' : ''}{format(d, 'EEEE d MMMM')}"
        class="h-[72px] rounded-[14px] flex flex-col items-center justify-center gap-1 cursor-pointer {sel ? 'bg-text0 text-bg0 border border-text0' : 'bg-bg2 text-text0 border border-border'}"
        onclick={() => onselect(dIso)}
      >
        <span class="font-mono text-[11px] {isToday ? (sel ? 'text-bg0' : 'text-blue') : 'opacity-75'}">{isToday ? 'Today' : format(d, 'EEE')}</span>
        <span class="text-base font-medium {isToday && !sel ? 'text-blue' : ''}">{format(d, 'd')}</span>
        <span class="h-4 flex items-center justify-center">{@render day?.(dIso)}</span>
      </button>
    {/each}
  </div>
</div>
