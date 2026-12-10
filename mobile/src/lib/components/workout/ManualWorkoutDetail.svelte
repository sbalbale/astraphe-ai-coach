<script lang="ts">
  import type { Snippet } from 'svelte';
  import { format } from 'date-fns';
  import EmptyStateCard from '$lib/components/ui/EmptyStateCard.svelte';
  import DashedNote from '$lib/components/ui/DashedNote.svelte';
  import UiIcon from '$lib/components/ui/UiIcon.svelte';
  import WorkoutEffort from './WorkoutEffort.svelte';
  import { workoutNotes } from '$lib/utils/manualWorkout';
  import { manualWorkoutTiles } from '$lib/utils/trainingFormat';
  import type { Units } from '$lib/utils/units';

  /**
   * Detail view for a workout logged by hand (design: empty states, page 9): no map,
   * charts or laps, so it's what the athlete entered, an explanation, and their notes.
   * The parent decides when to use it (isManualWorkout) and owns back / edit / delete.
   */
  let {
    workout,
    sportLabel,
    units = 'metric',
    backLabel = 'Training',
    onBack,
    onEdit,
    onDelete,
    onRpeSave,
    children,
  }: {
    workout: Record<string, any>;
    /** Display name for the sport, e.g. getWorkoutLabel(sport). */
    sportLabel: string;
    units?: Units;
    backLabel?: string;
    /** Omit to hide the back link (the wide master–detail layout has no back). */
    onBack?: () => void;
    onEdit?: () => void;
    onDelete?: () => void;
    /** Saves the session RPE (null clears it); shows the Effort row in place of the Effort tile. */
    onRpeSave?: (rpe: number | null) => Promise<unknown>;
    /** Extra panels under the figures (the planned-session panel). */
    children?: Snippet;
  } = $props();

  const started = $derived(workout?.started_at ? new Date(workout.started_at) : null);
  const dayLabel = $derived(started && !Number.isNaN(started.getTime()) ? format(started, 'EEE d MMM') : null);
  const tiles = $derived(manualWorkoutTiles(workout, units).filter((t) => !onRpeSave || t.k !== 'Effort'));
  const hasHr = $derived(Number(workout?.avg_hr) > 0 || Number(workout?.max_hr) > 0);
  const notes = $derived(workoutNotes(workout));
</script>

<div class="flex flex-col gap-4">
  <div class="flex items-center {onBack ? 'justify-between' : 'justify-end'}">
    {#if onBack}
      <button type="button" class="-ml-2 inline-flex h-11 items-center gap-1.5 rounded-xl bg-transparent border-0 px-2 text-[16px] leading-none text-text1 cursor-pointer hover:text-text0" onclick={onBack}>
        <UiIcon name="chevron-left" size={18} />
        {backLabel}
      </button>
    {/if}
    <div class="flex items-center gap-2">
      {#if onDelete}
        <button type="button" aria-label="Delete workout" class="w-11 h-11 rounded-[14px] border border-border bg-transparent text-red flex items-center justify-center cursor-pointer" onclick={onDelete}>
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13"></path></svg>
        </button>
      {/if}
      {#if onEdit}
        <button type="button" class="h-11 px-4 rounded-[14px] border border-border bg-transparent text-[15px] font-medium text-text0 cursor-pointer" onclick={onEdit}>Edit</button>
      {/if}
    </div>
  </div>

  <header class="flex flex-col gap-1.5">
    <span class="font-mono text-[12px] text-blue">
      {sportLabel}{dayLabel ? ` · ${dayLabel}` : ''} · Logged by hand
    </span>
    <h1 class="m-0 font-display font-normal text-[38px] leading-[1.05] text-text0">{workout?.title || `${sportLabel} session`}</h1>
  </header>

  <dl class="m-0 grid gap-2.5 grid-cols-[repeat(auto-fill,minmax(104px,1fr))]">
    {#each tiles as t (t.k)}
      <div class="bg-bg2 border border-border rounded-[18px] px-3.5 py-3.5 flex flex-col-reverse gap-0.5 min-w-0">
        <dt class="text-[13px] text-text2">{t.k}</dt>
        <dd class="m-0 text-[22px] font-medium text-text0 truncate">{t.v}{#if t.unit}<span class="ml-1 text-[13px] font-normal text-text2">{t.unit}</span>{/if}</dd>
      </div>
    {/each}
  </dl>

  {#if onRpeSave}
    <WorkoutEffort {workout} onSave={onRpeSave} />
  {/if}

  {@render children?.()}

  <EmptyStateCard
    icon="pulse"
    tone="neutral"
    align="left"
    eyebrow="Logged by hand"
    title={hasHr ? 'No charts or map' : 'No heart rate or GPS'}
    message={hasHr
      ? 'This was logged by hand, so there are no charts, laps or map. Load is estimated from the duration and the heart rate or power you entered, and strain also counts the effort you rated. Record with your watch next time to get the full breakdown.'
      : 'This was logged by hand, so there are no charts, laps or map. Load is estimated from the duration and any power you entered, and strain from the effort you rated. Record with your watch next time to get the full breakdown.'}
  />

  {#if notes}
    <DashedNote label="Your notes">
      <p class="m-0 text-text0 whitespace-pre-wrap">{notes}</p>
    </DashedNote>
  {/if}
</div>
