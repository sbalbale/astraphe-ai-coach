<script lang="ts">
  import { WEEK_STARTS_ON } from '$lib/utils/week';
  /**
   * Today on tablets / desktop (designs: WToday landscape, WTodayPortrait).
   * Landscape: session + week on the left, readiness + coach on the right.
   * Portrait: session, week, then readiness and coach side by side.
   */
  import { addDays, format, startOfWeek } from 'date-fns';
  import { api, errorMessage } from '$lib/api';
  import { planStore } from '$lib/stores/planStore.svelte';
  import { untrack } from 'svelte';
  import { isPremiumRequired } from '$lib/apiError';
  import { authStore } from '$lib/stores/authStore.svelte';
  import PremiumNote from '$lib/components/ui/PremiumNote.svelte';
  import type { Workout } from '$lib/types/training';
  import TodaySessionCard from './TodaySessionCard.svelte';
  import TodayWeekStrip from './TodayWeekStrip.svelte';
  import TodayReadinessCard from './TodayReadinessCard.svelte';
  import TodayCoachCard from './TodayCoachCard.svelte';
  import { daySessions, moveChanges } from './todayWide';
  import LoadErrorCard from '$lib/components/dashboard/LoadErrorCard.svelte';
  import RpePromptCard from '$lib/components/workout/RpePromptCard.svelte';

  let {
    todayIso,
    landscape,
    ftp,
    provisional = false,
    readiness,
    coachNote,
    premium,
    onPlanChanged
  }: {
    todayIso: string;
    landscape: boolean;
    ftp: number;
    provisional?: boolean;
    readiness: {
      score: number | null;
      recovery: number | null;
      hrv: number | null;
      sleepLabel: string | null;
      form: number | null;
      stale: boolean;
      notes: string[];
    } | null;
    coachNote: string;
    /** Premium or trial: free accounts see no plan here (no request, no week strip, no Move). */
    premium: boolean;
    /** After a move, so the page can refresh anything else showing the plan. */
    onPlanChanged?: () => void;
  } = $props();

  const weekStart = $derived(startOfWeek(new Date(todayIso + 'T12:00:00'), { weekStartsOn: WEEK_STARTS_ON }));
  const days = $derived(Array.from({ length: 7 }, (_, i) => addDays(weekStart, i)));
  const startIso = $derived(format(days[0], 'yyyy-MM-dd'));
  const endIso = $derived(format(days[6], 'yyyy-MM-dd'));

  let reloadTick = $state(0);
  /** The next reload follows a write of ours: refetch instead of serving the held week. */
  let forceReload = false;
  /** The week's plan request failed: show Retry, not a week of rest days. */
  let weekFailed = $state(false);
  /** The first answer (rows or failure) is in: until then show a placeholder, not "Rest day". */
  let weekLoaded = $state(false);
  $effect(() => {
    const from = startIso;
    const to = endIso;
    void reloadTick;
    void planStore.version; // the plan changed elsewhere (or access was lost): ask again
    // Mid-move: the reload after the saves follows (forced), so skip the per-save bumps.
    if (untrack(() => saving)) return;
    // After our own move, wait for the server's answer rather than showing the old days.
    const force = untrack(() => forceReload);
    forceReload = false;
    if (!premium) {
      weekFailed = false;
      weekLoaded = true;
      return;
    }
    let cancelled = false;
    // Shared plan cache: a held week is served at once unless a write made it stale (then,
    // and after our own move or a Retry, this waits for the server).
    planStore.ensureRange(from, to, { force }).then(
      () => {
        if (cancelled) return;
        weekFailed = false;
        weekLoaded = true;
      },
      (e) => {
        if (cancelled) return;
        weekLoaded = true;
        if (isPremiumRequired(e)) {
          // No plan access after all: no error card; the tier refresh shows the premium note.
          weekFailed = false;
          void authStore.refreshUser({ token: true });
          return;
        }
        console.warn('[Today] week plan failed:', e);
        weekFailed = true;
      }
    );
    return () => {
      cancelled = true;
    };
  });

  /** The week's sessions from the shared plan cache. */
  const week = $derived<Workout[]>(premium && !weekFailed ? planStore.slice(startIso, endIso) : []);

  const byIso = $derived.by(() => {
    const out: Record<string, Workout[]> = {};
    for (const w of week) (out[w.date] ??= []).push(w);
    return out;
  });

  let selectedIso = $state('');
  $effect(() => {
    // Back to today when the day rolls over.
    selectedIso = todayIso;
  });
  /** Every session on the selected day, hardest first. */
  const sessions = $derived(daySessions(week, selectedIso));
  /** The session the last move / error / toast belongs to (shown on its card only). */
  let activeId = $state<string | null>(null);

  let saving = $state(false);
  let error = $state<string | null>(null);
  let toast = $state<string | null>(null);
  let undoChanges: { id: string; date: string }[] = [];

  async function apply(changes: { id: string; date: string }[]): Promise<boolean> {
    saving = true;
    error = null;
    try {
      const done: Workout[] = [];
      let ok = true;
      try {
        for (const c of changes) {
          const current = week.find((w) => w.id === c.id);
          if (!current) throw new Error('unknown session');
          await api.saveWorkout({ ...current, date: c.date });
          done.push(current);
        }
      } catch (e) {
        ok = false;
        error = errorMessage(e, "Couldn't update the plan. Try again.");
        // The account lost premium (trial ended, downgraded): refresh the tier so the
        // premium note replaces the plan.
        if (isPremiumRequired(e)) void authStore.refreshUser({ token: true });
        // Put back what already saved, so a half-done swap never leaves two sessions on one day.
        for (const w of done.reverse()) await api.saveWorkout(w).catch(() => {});
      }
      forceReload = true;
      saving = false; // before the reload, so the effect doesn't skip it
      reloadTick++;
      onPlanChanged?.();
      return ok;
    } finally {
      saving = false;
    }
  }

  async function move(w: Workout, targetIso: string) {
    activeId = w.id;
    const changes = moveChanges(w, targetIso, week, todayIso);
    if (!changes.length) return;
    const other = changes[1] ? week.find((x) => x.id === changes[1].id) : null;
    const before = changes.map((c) => ({ id: c.id, date: week.find((x) => x.id === c.id)?.date ?? c.date }));
    if (await apply(changes)) {
      undoChanges = before;
      const dayName = format(new Date(targetIso + 'T12:00:00'), 'EEEE');
      toast = other ? `${w.title} moved to ${dayName}. ${other.title} takes its place.` : `${w.title} moved to ${dayName}.`;
      selectedIso = targetIso;
    }
  }

  async function undo() {
    const changes = undoChanges;
    if (!changes.length) return;
    if (await apply(changes)) {
      const back = changes.find((c) => c.id === activeId)?.date ?? changes[0].date;
      selectedIso = back;
      toast = null;
      undoChanges = [];
    }
  }
</script>

{#snippet card(w: Workout | null)}
  {@const mine = !!w && w.id === activeId}
  <TodaySessionCard
    workout={w}
    dayIso={selectedIso || todayIso}
    {todayIso}
    {days}
    {byIso}
    {ftp}
    {provisional}
    saving={mine && saving}
    error={mine ? error : null}
    toast={mine ? toast : null}
    onMove={(iso) => w && move(w, iso)}
    onUndo={undo}
    onDismissToast={() => {
      toast = null;
      undoChanges = [];
    }}
  />
{/snippet}

{#snippet session()}
  {#if premium && error && !sessions.some((w) => w.id === activeId)}
    <!-- The session the failed move was for isn't on this day (any more): say it here. -->
    <p role="alert" class="m-0 px-1 text-[13px] text-red">{error}</p>
  {/if}
  {#if !premium}
    <PremiumNote feature="plan" />
  {:else if !weekLoaded}
    <div aria-busy="true" aria-label="Loading today's session" class="h-[340px] rounded-[28px] bg-bg2 animate-pulse"></div>
  {:else if weekFailed}
    <LoadErrorCard title="Couldn't load this week's plan" onretry={() => { forceReload = true; reloadTick++; }} />
  {:else if sessions.length === 0}
    {@render card(null)}
  {:else}
    {#each sessions as w (w.id)}
      {@render card(w)}
    {/each}
  {/if}
  <RpePromptCard {todayIso} />
{/snippet}

{#snippet weekStrip()}
  {#if premium && weekLoaded && !weekFailed}
  <TodayWeekStrip {days} {byIso} selectedIso={selectedIso || todayIso} {todayIso} onSelect={(iso) => {
    selectedIso = iso;
    error = null;
  }} />
  {/if}
{/snippet}

{#if landscape}
  <div class="grid grid-cols-[minmax(0,1.4fr)_minmax(0,1fr)] gap-5 min-h-[calc(100vh-180px)]">
    <div class="flex flex-col gap-5 min-h-0">
      {@render session()}
      {@render weekStrip()}
    </div>
    <div class="flex flex-col gap-5 min-h-0">
      {#if readiness}
        <TodayReadinessCard {...readiness} />
      {/if}
      <div class="flex-1 min-h-[320px] min-w-0 flex">
        <TodayCoachCard note={coachNote} {premium} fill />
      </div>
    </div>
  </div>
{:else}
  <div class="flex flex-col gap-6">
    {@render session()}
    {@render weekStrip()}
    <div class="grid grid-cols-2 gap-5 items-stretch">
      {#if readiness}
        <TodayReadinessCard {...readiness} vertical />
      {/if}
      <div class="h-[420px] min-w-0 flex {readiness ? '' : 'col-span-2'}">
        <TodayCoachCard note={coachNote} {premium} fill />
      </div>
    </div>
  </div>
{/if}
