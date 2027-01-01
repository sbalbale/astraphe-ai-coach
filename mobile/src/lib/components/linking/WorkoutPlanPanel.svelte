<script lang="ts" module>
  import {
    WORKOUT_PLAN_LINK_FRESH_MS as FRESH_MS,
    clearWorkoutPlanLinkCache,
    deleteWorkoutPlanLink,
    getWorkoutPlanLink,
    setWorkoutPlanLink
  } from '$lib/stores/workoutPlanLinkCache';

  /** Per-workout cache (lib/stores/workoutPlanLinkCache.ts): the detail pane can remount this
   * panel while it refreshes the workout, so a remount shows the last data at once and only
   * refetches after 30 s. Cleared on sign-out / user switch and on any plan write. */
  const cache = { get: getWorkoutPlanLink, set: setWorkoutPlanLink, delete: deleteWorkoutPlanLink };

  /** A failed Undo whose message is already written for the user. */
  class UndoError extends Error {}

  /** Drop cached links (call after linking / unlinking elsewhere, e.g. on the Plan page). */
  export function invalidateWorkoutPlanLinks(): void {
    clearWorkoutPlanLinkCache();
  }
</script>

<script lang="ts">
  /**
   * Planned session for a recorded workout (design: PWorkoutLink).
   * Linked: the session it completes (auto-matched or linked by hand), planned vs actual
   * (PlanVsActual: target windows per block with the recorded trace, and a row per block),
   * Change session / Unlink. Not linked: why, a one-tap "Looks like a match" suggestion, and a session picker.
   */
  import { untrack } from 'svelte';
  import UiIcon from '$lib/components/ui/UiIcon.svelte';
  import { api, errorMessage } from '$lib/api';
  import { planStore } from '$lib/stores/planStore.svelte';
  import { athleteStore } from '$lib/stores/athleteStore.svelte';
  import { confirm } from '$lib/confirm';
  import type { ActivityStreams } from '$lib/services/activityService';
  import type { Interval } from '$lib/types/training';
  import type { PlanCandidate, PlanSummary, WorkoutPlanLink } from '$lib/types/linking';
  import type { ZoneDefLike } from '$lib/utils/planVsActual';
  import { dayShort, sessionMeta, unlinkConfirmText, unlinkedText } from '$lib/utils/workoutLinking';
  import PlanVsActual from './PlanVsActual.svelte';
  import WorkoutSessionPicker from './WorkoutSessionPicker.svelte';

  let {
    workoutId,
    streams = null,
    ftp: ftpProp = 0,
    zones = [],
    onchange
  }: {
    workoutId: string;
    streams?: ActivityStreams | null;
    ftp?: number;
    /** The athlete's heart-rate zones (bpm), for heart-rate target windows. */
    zones?: ZoneDefLike[];
    /** Called after a link change (e.g. to refresh the plan). */
    onchange?: () => void;
  } = $props();

  /** FTP for the power trace scale and time at threshold (the profile when not passed). */
  const ftp = $derived(ftpProp || Number(athleteStore.profile?.ftp_watts) || 0);
  const cached = untrack(() => cache.get(workoutId));
  let data = $state<WorkoutPlanLink | null>(cached?.data ?? null);
  let structure = $state<Interval[]>(cached?.structure ?? []);
  let loading = $state(!cached);
  let busy = $state(false);
  let error = $state<string | null>(null);
  let picking = $state(false);
  let toast = $state<{ text: string; undo: ((wid: string) => Promise<void>) | null; workoutId: string } | null>(null);
  let toastTimer: ReturnType<typeof setTimeout> | null = null;

  async function load(id: string, force = false) {
    const hit = cache.get(id);
    if (hit) {
      data = hit.data;
      structure = hit.structure;
      loading = false;
      if (!force && Date.now() - hit.at < FRESH_MS) return;
    } else {
      data = null;
      structure = [];
      loading = true;
    }
    error = null;
    const res = await api.getWorkoutPlanLink(id);
    if (id !== workoutId) return; // a newer workout was opened meanwhile
    let steps: Interval[] = [];
    if (res?.linked) {
      // The plan summary has no intervals; read them from the plan list for that day.
      const day = res.linked.date;
      // A forced load (after a link change) asks the server; so does a cached day that doesn't
      // hold the linked session yet (added or moved since), rather than caching no intervals.
      const session = await planStore.findSession(day, res.linked.id, { force }).catch(() => null);
      steps = session?.structure ?? [];
    }
    if (res) cache.set(id, { at: Date.now(), data: res, structure: steps });
    if (id !== workoutId) return;
    data = res;
    structure = steps;
    loading = false;
  }

  $effect(() => {
    const id = workoutId;
    untrack(() => {
      // The wide detail reuses this panel for the next workout: an Undo toast from the
      // previous one must not act on (or be shown over) the new workout.
      if (toast && toast.workoutId !== id) clearToast();
      void load(id);
    });
  });

  $effect(() => () => {
    if (toastTimer) clearTimeout(toastTimer);
  });

  function clearToast() {
    toast = null;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = null;
  }

  /** `undo` gets the workout id captured when the toast was made. */
  function flash(text: string, undo: ((wid: string) => Promise<void>) | null) {
    toast = { text, undo, workoutId };
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => (toast = null), 6000);
  }

  /** Re-link for an Undo. linkWorkoutToPlan reports failure as `{ ok: false }`; throw so it is shown. */
  async function relink(planId: string, wid: string) {
    const res = await api.linkWorkoutToPlan(planId, wid, true);
    if (!res.ok) throw new UndoError('conflict' in res ? `Already linked to ${res.conflict.title}.` : "Couldn't undo that. Try again.");
  }

  /** After an Undo: refresh this panel if it still shows that workout. */
  async function afterUndo(wid: string) {
    cache.delete(wid);
    if (wid === workoutId) await load(wid, true);
    onchange?.();
  }

  async function run(fn: () => Promise<boolean>) {
    if (busy) return;
    busy = true;
    error = null;
    try {
      if (await fn()) {
        await load(workoutId, true);
        onchange?.();
      }
    } catch (e) {
      error = errorMessage(e, "Couldn't update. Try again.");
    } finally {
      busy = false;
    }
  }

  async function linkTo(planId: string, title: string, previous: PlanSummary | null, wasDone = false) {
    await run(async () => {
      // Changing session: this workout already completes another one, so move the link.
      const res = await api.linkWorkoutToPlan(planId, workoutId, Boolean(previous));
      if (!res.ok) {
        error = 'conflict' in res ? `Already linked to ${res.conflict.title}.` : "Couldn't link the workout. Try again.";
        return false;
      }
      picking = false;
      flash(`Linked to ${title}.`, async (wid) => {
        if (previous) await relink(previous.id, wid);
        // Undo: keep the workout suggestible, and a session done by hand stays done.
        else await api.unlinkPlanWorkout(planId, { dismiss: false, done: wasDone });
        await afterUndo(wid);
      });
      return true;
    });
  }

  function openPicker() {
    error = null;
    picking = true;
  }

  function pick(c: PlanCandidate) {
    void linkTo(c.id, c.title, data?.linked ?? null, !c.has_other_workout && c.completed);
  }

  async function dismiss(c: PlanCandidate) {
    await run(async () => {
      await api.dismissPlanSuggestion(c.id, workoutId);
      return true;
    });
  }

  async function unlink() {
    const linked = data?.linked;
    if (!linked) return;
    const ok = await confirm({
      title: `Unlink from ${linked.title}?`,
      message: unlinkConfirmText(linked, linked.link_source),
      confirmText: 'Unlink',
      cancelText: 'Cancel',
      confirmTone: 'danger'
    });
    if (!ok) return;
    await run(async () => {
      try {
        await api.unlinkPlanWorkout(linked.id);
      } catch (e) {
        error = errorMessage(e, "Couldn't unlink. Try again.");
        return false;
      }
      flash(`Unlinked from ${linked.title}.`, async (wid) => {
        await relink(linked.id, wid);
        await afterUndo(wid);
      });
      return true;
    });
  }

  const sug = $derived(data?.suggestion ?? null);
  const pickTitle = $derived(data?.linked ? 'Change session' : 'Link to a session');
  const dateLabel = $derived(data?.workout.started_at ? dayShort(data.workout.started_at) : '');
</script>

{#if loading && !data}
  <div aria-hidden="true" class="h-[120px] rounded-[24px] bg-bg2 border border-border animate-pulse"></div>
{:else if data}
  <section aria-label="Planned session" class="bg-bg2 border border-border rounded-[24px] p-4 flex flex-col gap-3">
    {#if data.linked}
      {@const p = data.linked}
      <div class="flex justify-between items-center gap-2">
        <span class="flex items-center gap-1.5 font-mono text-[12px] text-green"><UiIcon name="check" size={14} />Planned session</span>
        <span
          class="font-mono text-[11px] px-2 py-1 rounded-md {p.link_source === 'auto'
            ? 'bg-bg3 text-text1'
            : 'bg-accent-surface text-blue'}">{p.link_source === 'auto' ? 'Auto-matched' : 'Linked by you'}</span
        >
      </div>
      <a href="/plan?session={encodeURIComponent(p.id)}&date={encodeURIComponent(p.date)}" class="flex items-center gap-3 p-3 rounded-2xl bg-bg1 border border-rail-border no-underline text-text0">
        <span aria-hidden="true" class="shrink-0 w-1 h-9 rounded-sm bg-blue"></span>
        <span class="flex-1 min-w-0 flex flex-col gap-0.5">
          <span class="text-[15px] font-medium truncate">{p.title}</span>
          <span class="text-[12px] text-text2">{sessionMeta(p)}</span>
        </span>
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true" class="text-text3"><path d="m9 6 6 6-6 6"></path></svg>
      </a>

      <PlanVsActual
        {structure}
        {streams}
        {ftp}
        {zones}
        plannedMin={p.duration_minutes}
        plannedTss={p.projected_tss}
        actualSecs={data.workout.duration_seconds ?? 0}
        actualTss={data.workout.tss ?? null}
      />
      <div class="grid grid-cols-2 gap-2">
        <button type="button" disabled={busy} class="h-11 rounded-xl border border-popover-border bg-transparent text-text0 text-[14px] font-medium cursor-pointer disabled:opacity-50" onclick={openPicker}>Change session</button>
        <button type="button" disabled={busy} class="h-11 rounded-xl border border-red/40 bg-transparent text-red text-[14px] font-medium cursor-pointer disabled:opacity-50" onclick={unlink}>Unlink</button>
      </div>
    {:else}
      <span class="font-mono text-[12px] text-text2">Planned session</span>
      <span class="text-[14px] leading-normal text-text1">{unlinkedText(Boolean(sug))}</span>
      {#if sug}
        <div class="flex flex-col gap-2.5 p-3.5 rounded-2xl bg-accent-surface border border-accent-surface-border">
          <span class="font-mono text-[11px] text-blue">Looks like a match</span>
          <span class="text-[15px] leading-snug"><strong class="font-medium">{sug.title}</strong> · {sessionMeta(sug)} ({sug.fit.reason}) — link it?</span>
          <div class="grid grid-cols-2 gap-2">
            <button type="button" disabled={busy} class="h-11 rounded-xl border-0 bg-blue text-on-accent text-[14px] font-medium cursor-pointer disabled:opacity-50" onclick={() => linkTo(sug.id, sug.title, null, sug.completed)}>Link it</button>
            <button type="button" disabled={busy} class="h-11 rounded-xl border border-accent-surface-border bg-transparent text-text0 text-[14px] font-medium cursor-pointer disabled:opacity-50" onclick={() => dismiss(sug)}>Not this one</button>
          </div>
        </div>
      {/if}
      <button type="button" disabled={busy} class="h-12 rounded-xl border border-popover-border bg-transparent text-text0 text-[14px] font-medium cursor-pointer disabled:opacity-50" onclick={openPicker}>Link to a planned session…</button>
    {/if}
    {#if error && !picking}
      <p role="alert" class="m-0 text-[13px] text-red">{error}</p>
    {/if}
  </section>

  {#if toast}
    <div role="status" class="fixed left-4 right-4 bottom-[calc(5.5rem+max(12px,env(safe-area-inset-bottom,0px)))] z-[65] mx-auto max-w-[480px] flex items-center gap-2.5 min-h-12 pl-4 pr-2 rounded-[14px] bg-border shadow-[0_8px_24px_rgba(0,0,0,0.45)] text-[14px] text-text0">
      <span class="flex-1">{toast.text}</span>
      {#if toast.undo}
        <button
          type="button"
          class="h-10 px-3 border-0 bg-transparent text-blue text-[14px] font-medium cursor-pointer"
          onclick={async () => {
            const t = toast;
            clearToast();
            // Only undo for the workout the toast was made for (it is dismissed on a switch).
            if (!t?.undo || t.workoutId !== workoutId) return;
            const wid = t.workoutId;
            error = null;
            await t.undo(wid).catch((e) => {
              if (wid !== workoutId) return;
              error = e instanceof UndoError ? e.message : errorMessage(e, "Couldn't undo that. Try again.");
            });
          }}
        >Undo</button>
      {/if}
    </div>
  {/if}

  {#if picking}
    <WorkoutSessionPicker
      title={pickTitle}
      {dateLabel}
      rows={data.candidates}
      workoutSport={data.workout.sport}
      {busy}
      {error}
      onpick={pick}
      onclose={() => {
        picking = false;
        error = null;
      }}
    />
  {/if}
{/if}
