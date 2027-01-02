<script lang="ts">
  /**
   * ⌘K "Search or ask" palette (design: WideNav). Jumps to pages, settings and recent
   * workouts; with text and no match (or "Ask coach" picked) it opens the coach with the
   * question in the composer. Free accounts (no coach) get search only.
   */
  import { tick } from 'svelte';
  import { format } from 'date-fns';
  import { navTo } from '$lib/nav';
  import { api } from '$lib/api';
  import { commandPalette } from '$lib/stores/commandPalette.svelte';
  import { authStore } from '$lib/stores/authStore.svelte';
  import { athleteStore } from '$lib/stores/athleteStore.svelte';
  import {
    PALETTE_PAGES,
    filterPalette,
    firstPaletteIndex,
    groupPalette,
    paletteItems,
    workoutsNeedLoading,
    type PaletteRow
  } from '$lib/wideNav';
  import { modalDialog } from '$lib/actions/modalDialog';
  import { historyOverlay } from '$lib/actions/historyOverlay.svelte';
  import UiIcon, { type UiIconName } from '$lib/components/ui/UiIcon.svelte';

  let { left = 264 }: { left?: number } = $props();

  let query = $state('');
  let active = $state(0);
  let inputEl = $state<HTMLInputElement | null>(null);
  let workoutRows = $state<PaletteRow[]>([]);
  /** Coach chat is premium: free accounts get search only (no "Ask coach"). */
  const canAsk = $derived(authStore.premium);

  type ApiWorkout = { id: string; sport?: string; title?: string; started_at?: string; duration_seconds?: number; tss?: number };

  function sportGlyph(sport: string | undefined): UiIconName {
    const s = (sport || '').toLowerCase();
    if (s.includes('ride') || s.includes('bik') || s.includes('cycl')) return 'bike';
    if (s.includes('run')) return 'run';
    if (s.includes('swim')) return 'swim';
    if (s.includes('strength') || s.includes('gym') || s.includes('weight')) return 'strength';
    return 'pulse';
  }

  /** "42m" / "1h 04m", matching the rest of the app. */
  function dur(sec: number | undefined): string {
    if (!sec || sec <= 0) return '';
    const m = Math.round(sec / 60);
    return m >= 60 ? `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, '0')}m` : `${m}m`;
  }

  /**
   * Recent workouts for the results, fetched when the palette opens. Kept for a few minutes;
   * fetched again after that, after a failure, or when the athlete's workouts changed.
   */
  let workoutsFetchedAt = 0;
  let workoutsKey = '';
  let workoutsLoading = false;
  /** Changes when a workout is added, edited away or deleted (the store's list changes). */
  function storeWorkoutsKey(): string {
    const list = athleteStore.workouts ?? [];
    return `${list.length}:${list[0]?.id ?? ''}:${list[list.length - 1]?.id ?? ''}`;
  }

  async function loadWorkouts() {
    if (workoutsLoading) return;
    const key = storeWorkoutsKey();
    if (!workoutsNeedLoading(workoutsFetchedAt, Date.now(), workoutsKey, key)) return;
    workoutsLoading = true;
    let res: unknown;
    try {
      res = await api.getCompletedWorkouts(30);
    } finally {
      workoutsLoading = false;
    }
    if (!Array.isArray(res)) return; // failed: keep what we had, try again next open
    workoutsFetchedAt = Date.now();
    workoutsKey = key;
    const rows = res as ApiWorkout[];
    workoutRows = rows.map((w) => {
      const when = w.started_at ? format(new Date(w.started_at), 'EEE d MMM') : '';
      const hint = [when, dur(w.duration_seconds), w.tss ? `${Math.round(w.tss)} TSS` : ''].filter(Boolean).join(' · ');
      return { group: 'Workouts', glyph: sportGlyph(w.sport), label: w.title || 'Workout', hint, href: `/training?workout_id=${encodeURIComponent(w.id)}` };
    });
  }

  $effect(() => {
    if (!commandPalette.open) return;
    query = '';
    active = 0;
    void loadWorkouts();
    void tick().then(() => inputEl?.focus());
  });

  const q = $derived(query.trim());
  const hits = $derived(
    filterPalette([...PALETTE_PAGES, ...(q ? workoutRows : workoutRows.slice(0, 3))], query)
  );
  const groups = $derived(groupPalette(hits));
  /** Flat order for arrow keys: "Ask coach" (when typing, premium only) then every hit, in the
   *  order the groups show them. */
  const flat = $derived(paletteItems(groups.flatMap((g) => g.rows), q, canAsk));
  // Highlight the first page/workout match; with no match, "Ask coach" (row 0).
  $effect(() => {
    active = firstPaletteIndex(flat);
  });

  // Keep the highlighted row in view while moving with the arrow keys.
  $effect(() => {
    const i = active;
    if (!commandPalette.open) return;
    void tick().then(() => {
      const el = document.getElementById(`palette-opt-${i}`);
      // The first result: back to the very top, so its group heading shows too.
      if (i <= 1 && el?.parentElement) el.parentElement.scrollTop = 0;
      else el?.scrollIntoView({ block: 'nearest' });
    });
  });

  function close() {
    commandPalette.hide();
  }

  function askCoach() {
    if (!canAsk) return;
    // Read the query before closing: nothing of the palette is read once it's gone.
    const href = `/chat?prompt=${encodeURIComponent(q.slice(0, 2000))}`;
    close();
    navTo(href);
  }

  function open(row: PaletteRow) {
    const href = row.href;
    close();
    navTo(href);
  }

  function choose(i: number) {
    const item = flat[i];
    if (!item) {
      // No match: ask the coach (premium); free accounts have nothing to open.
      if (q && canAsk) askCoach();
      return;
    }
    if (item.kind === 'ask') askCoach();
    else open(item.row);
  }

  function onKey(e: KeyboardEvent) {
    if (e.key === 'Escape') {
      e.preventDefault();
      close();
    } else if (e.key === 'ArrowDown') {
      e.preventDefault();
      active = Math.min(active + 1, Math.max(flat.length - 1, 0));
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      active = Math.max(active - 1, 0);
    } else if (e.key === 'Enter') {
      e.preventDefault();
      choose(active);
    }
  }

  function indexOf(row: PaletteRow): number {
    return flat.findIndex((f) => f.kind === 'row' && f.row === row);
  }
</script>

{#if commandPalette.open}
  <div class="fixed inset-0 z-[60] bg-[rgba(6,6,8,0.62)]" aria-hidden="true" onclick={close}></div>
  <div
    role="dialog"
    aria-modal="true"
    aria-label={canAsk ? 'Search or ask' : 'Search'}
    use:modalDialog={{ onEscape: close }}
    use:historyOverlay={close}
    class="fixed top-6 z-[61] w-[600px] max-w-[calc(100vw-120px)] rounded-[20px] bg-popover border border-popover-border shadow-[0_24px_60px_rgba(0,0,0,0.55)] overflow-hidden text-text0 outline-none"
    style="left: {left}px"
  >
    <div class="relative flex items-center gap-2.5 px-4 h-14 border-b border-border">
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true" class="text-text2"><circle cx="11" cy="11" r="6.5"></circle><path d="m20 20-4-4"></path></svg>
      <label for="palette-q" class="sr-only">{canAsk ? 'Search or ask' : 'Search'}</label>
      <input
        id="palette-q"
        bind:this={inputEl}
        bind:value={query}
        autocomplete="off"
        role="combobox"
        aria-expanded="true"
        aria-controls="palette-list"
        aria-activedescendant={flat.length ? `palette-opt-${active}` : undefined}
        placeholder={canAsk ? 'Search pages and workouts, or ask your coach…' : 'Search pages and workouts'}
        enterkeyhint="go"
        class="flex-1 min-w-0 h-10 border-0 bg-transparent text-text0 text-[16px] outline-none placeholder:text-text3"
        onkeydown={onKey}
      />
      <button type="button" class="h-7 px-2 rounded-lg border border-popover-border bg-transparent text-text2 font-mono text-[11px] cursor-pointer" onclick={close}>Esc</button>
    </div>

    <div id="palette-list" role="listbox" aria-label="Results" class="max-h-[420px] overflow-y-auto p-2 flex flex-col gap-0.5">
      {#if q && canAsk}
        <button
          type="button"
          id="palette-opt-0"
          role="option"
          aria-selected={active === 0}
          class="flex items-center gap-3 px-3 py-2.5 rounded-xl border text-left cursor-pointer {active === 0 ? 'bg-accent-surface border-accent-surface-border' : 'bg-transparent border-transparent'}"
          onmouseenter={() => (active = 0)}
          onclick={askCoach}
        >
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" class="text-blue flex-none"><path d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12z"></path></svg>
          <span class="flex-1 min-w-0 text-[14px] text-text0 truncate">Ask coach: <span class="text-blue">“{q}”</span></span>
          <span class="w-3 font-mono text-[11px] text-text2" aria-hidden="true">{active === 0 ? '↵' : ''}</span>
        </button>
      {/if}
      {#each groups as g (g.name)}
        <span class="px-3 pt-3 pb-1 font-mono text-[11px] text-text3">{g.name}</span>
        {#each g.rows as r (r.href + r.label)}
          {@const i = indexOf(r)}
          <button
            type="button"
            id="palette-opt-{i}"
            role="option"
            aria-selected={active === i}
            class="flex items-center gap-3 px-3 py-2 rounded-xl border-0 text-left cursor-pointer text-text0 {active === i ? 'bg-border' : 'bg-transparent'}"
            onmouseenter={() => (active = i)}
            onclick={() => open(r)}
          >
            <span aria-hidden="true" class="flex-none w-8 h-8 rounded-lg bg-bg3 flex items-center justify-center text-text1">
              {#if r.glyph}
                <UiIcon name={r.glyph as UiIconName} size={16} />
              {:else if r.icon}
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d={r.icon}></path></svg>
              {/if}
            </span>
            <span class="flex-1 min-w-0 flex flex-col gap-px">
              <span class="text-[14px] truncate">{r.label}</span>
              {#if r.hint}<span class="text-[12px] text-text2 truncate">{r.hint}</span>{/if}
            </span>
            {#if r.key}<span class="font-mono text-[11px] text-text3">{r.key}</span>{/if}
            <span class="w-3 font-mono text-[11px] text-text2" aria-hidden="true">{active === i ? '↵' : ''}</span>
          </button>
        {/each}
      {/each}
      {#if q && hits.length === 0}
        <span class="px-3 py-5 text-[13px] text-text2">{canAsk ? 'No pages or workouts match. Press Enter to ask your coach instead.' : 'No pages or workouts match'}</span>
      {/if}
    </div>

    <div class="flex gap-4 px-4 py-2.5 border-t border-border font-mono text-[11px] text-text3">
      <span>1–5 jump to section</span><span>↑↓ move</span><span>↵ open</span><span>Esc close</span>
    </div>
  </div>
{/if}
