<script lang="ts">
  import { WEEKDAY_SHORT } from '$lib/utils/week';
  /** Wide Plan month grid: 7 day cells + a weekly TSS column; sessions drag onto other days. */
  import { format, isSameMonth } from 'date-fns';
  import { totals, type WideSession } from './planWide';
  import PlanSessionChip from './PlanSessionChip.svelte';

  let {
    weeks,
    viewMonth,
    byIso,
    selectedIso,
    todayIso,
    dragId,
    selectedId = null,
    onpick,
    onpicksession,
    ondragstart,
    ondragend,
    ondrop
  }: {
    weeks: Date[][];
    viewMonth: Date;
    byIso: Record<string, WideSession[]>;
    selectedIso: string;
    todayIso: string;
    dragId: string | null;
    /** The session shown in the inspector (highlighted in its day). */
    selectedId?: string | null;
    onpick: (iso: string) => void;
    /** Pick one session of a day (days can hold several). */
    onpicksession: (iso: string, id: string) => void;
    ondragstart: (id: string) => void;
    ondragend: () => void;
    ondrop: (fromId: string, toIso: string) => void;
  } = $props();

  /** Measured height of each week row (all cells in a row share it). */
  let rowHeights = $state<number[]>([]);

  /**
   * How many chips a cell of height `rowH` shows for `count` sessions, so nothing is cut off
   * mid-chip and anything hidden is counted by "+N more". Heights follow the classes below:
   * p-2.5 padding and border, the day number, gap-1, and a one-line `sm` chip (bar, title, meta, py-1).
   */
  function visibleCount(rowH: number, count: number): number {
    const PAD = 22; // p-2.5 plus the 1px border
    const DAY_LABEL = 16;
    const GAP = 4;
    const CHIP = 50;
    const MORE = 16;
    if (!rowH) return Math.min(count, 1);
    const avail = rowH - PAD - DAY_LABEL;
    const fitsAll = Math.floor(avail / (GAP + CHIP));
    if (count <= fitsAll) return count;
    return Math.max(0, Math.floor((avail - GAP - MORE) / (GAP + CHIP)));
  }

  function weekLabel(days: Date[]): string {
    const first = format(days[0], 'yyyy-MM-dd');
    const last = format(days[6], 'yyyy-MM-dd');
    return todayIso >= first && todayIso <= last ? 'This wk' : '';
  }
</script>

<div aria-hidden="true" class="grid grid-cols-[repeat(7,minmax(0,1fr))_64px] gap-1.5 font-mono text-[11px] text-text2">
  {#each WEEKDAY_SHORT as d (d)}<span>{d}</span>{/each}<span class="text-right">TSS</span>
</div>
<div class="flex-1 min-h-0 flex flex-col gap-1.5">
  {#each weeks as days, wi (days[0].toISOString())}
    {@const t = totals(days, byIso)}
    <div bind:clientHeight={rowHeights[wi]} class="flex-1 min-h-[88px] grid grid-cols-[repeat(7,minmax(0,1fr))_64px] gap-1.5">
      {#each days as d (d.toISOString())}
        {@const iso = format(d, 'yyyy-MM-dd')}
        {@const items = byIso[iso] ?? []}
        {@const past = iso < todayIso}
        {@const today = iso === todayIso}
        {@const sel = iso === selectedIso}
        {@const inMonth = isSameMonth(d, viewMonth)}
        {@const dropTarget = dragId !== null && !past}
        {@const shown = visibleCount(rowHeights[wi] ?? 0, items.length)}
        <!-- The cell is a drop target and a mouse shortcut for its day button; keyboard users get
             the day button and each session's own button (no nested interactive roles). -->
        <!-- svelte-ignore a11y_click_events_have_key_events, a11y_no_static_element_interactions -->
        <div
          class="h-full min-h-0 p-2.5 gap-1 overflow-hidden rounded-[14px] flex flex-col items-start text-left text-text0 cursor-pointer transition-colors {sel
            ? 'bg-accent-surface border border-blue'
            : today
              ? 'bg-bg2 border border-accent-surface-border hover:border-text3'
              : dropTarget
                ? 'bg-bg1 border border-dashed border-text3'
                : 'bg-bg1 border border-rail-border hover:border-text3'}"
          onclick={() => onpick(iso)}
          ondragover={(e) => {
            if (!past && dragId !== null) e.preventDefault();
          }}
          ondrop={(e) => {
            e.preventDefault();
            const from = e.dataTransfer?.getData('text/plain') || dragId;
            if (from && !past) ondrop(from, iso);
          }}
        >
          <button
            type="button"
            aria-pressed={sel}
            aria-label="{format(d, 'EEE d MMM')}{today ? ', today' : ''}: {items.length ? items.map((s) => s.title).join(', ') : 'rest'}"
            class="shrink-0 self-stretch p-0 border-0 bg-transparent text-left cursor-pointer rounded-sm font-mono text-[11px] leading-4 font-medium {today ? 'text-blue' : inMonth ? 'text-text1' : 'text-text3'}"
            onclick={(e) => {
              e.stopPropagation();
              onpick(iso);
            }}
          >{format(d, 'd')}</button>
          {#each items.slice(0, shown) as s (s.id)}
            <PlanSessionChip
              {s}
              {todayIso}
              {past}
              selected={sel && s.id === selectedId}
              onpick={() => onpicksession(iso, s.id)}
              {ondragstart}
              {ondragend}
            />
          {/each}
          {#if items.length > shown}
            <span class="shrink-0 font-mono text-[11px] leading-4 text-text2">{shown > 0 ? `+${items.length - shown} more` : items.length === 1 ? '1 session' : `${items.length} sessions`}</span>
          {/if}
        </div>
      {/each}
      <span class="flex flex-col items-end justify-center gap-0.5">
        <span class="font-mono text-[13px]">{t.tss}</span>
        <span class="text-[11px] text-text2">{weekLabel(days)}</span>
      </span>
    </div>
  {/each}
</div>
