<script lang="ts">
  import { tick } from 'svelte';
  import { errorMessage } from '$lib/apiError';
  import UiIcon from '$lib/components/ui/UiIcon.svelte';
  import RpePicker from './RpePicker.svelte';
  import { workoutEffort } from '$lib/utils/manualWorkout';
  import { strainLoads, workoutStrainSplit } from '$lib/utils/bodyWide';
  import { formatRpe, normalizeRpe, rpeLabel, rpeSourceNote, rpeSummary } from '$lib/utils/rpe';

  /**
   * The workout detail's Effort row (every sport): the athlete's session RPE, editable in
   * place, or an "Add effort" prompt when none is logged. Below it, the workout's strain
   * split into heart rate and muscular once the backend stores the loads. The parent saves
   * (PATCH rpe) and refreshes; strain is recomputed server-side.
   */
  let {
    workout,
    onSave
  }: {
    workout: Record<string, any>;
    /** PATCH { rpe } (null clears it). Throws on failure. */
    onSave: (rpe: number | null) => Promise<unknown>;
  } = $props();

  let editing = $state(false);
  let draft = $state<number | null>(null);
  let saving = $state(false);
  let error = $state('');
  let section = $state<HTMLElement | null>(null);
  let toggle = $state<HTMLButtonElement | null>(null);

  const rpe = $derived(workoutEffort(workout));
  const summary = $derived(rpeSummary(workout));
  const note = $derived(rpe != null ? rpeSourceNote(workout) : null);
  const split = $derived(workoutStrainSplit(workout));
  const showSplit = $derived(strainLoads(workout) != null && split.score > 0);

  // Another workout opened: leave edit mode.
  $effect(() => {
    void workout?.id;
    editing = false;
    error = '';
  });

  async function startEdit() {
    draft = rpe;
    error = '';
    editing = true;
    await tick();
    const input = section?.querySelector<HTMLInputElement>('input[type="radio"]:checked') ?? section?.querySelector<HTMLInputElement>('input[type="radio"]');
    input?.focus();
  }

  async function stopEdit() {
    editing = false;
    await tick();
    toggle?.focus();
  }

  async function save(v: number | null) {
    if (saving) return;
    saving = true;
    error = '';
    try {
      await onSave(normalizeRpe(v));
      await stopEdit();
    } catch (e) {
      error = errorMessage(e, "Couldn't save the effort. Try again.");
    } finally {
      saving = false;
    }
  }
</script>

<section bind:this={section} aria-label="Effort" class="bg-bg2 border border-border rounded-[18px] p-4 flex flex-col gap-3">
  {#if editing}
    <div class="flex flex-col gap-3 w-full max-w-[360px]">
      <RpePicker bind:value={draft} disabled={saving} />
      <div class="flex items-center gap-2">
        <button
          type="button"
          class="h-10 px-4 rounded-[10px] border-0 bg-blue text-on-accent text-[14px] font-medium cursor-pointer hover:bg-blue/90 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue disabled:bg-bg3 disabled:text-text2 disabled:cursor-not-allowed"
          disabled={saving || draft == null || draft === rpe}
          onclick={() => save(draft)}
        >{saving ? 'Saving…' : 'Save'}</button>
        <button
          type="button"
          class="h-10 px-4 rounded-[10px] border border-border bg-transparent text-[14px] text-text1 cursor-pointer hover:text-text0 hover:border-popover-border focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue disabled:opacity-50"
          disabled={saving}
          onclick={() => void stopEdit()}
        >Cancel</button>
        {#if rpe != null}
          <button
            type="button"
            class="ml-auto h-10 px-4 rounded-[10px] border border-border bg-transparent text-[14px] text-text1 cursor-pointer hover:text-text0 hover:border-popover-border focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue disabled:opacity-50"
            aria-label="Clear effort"
            disabled={saving}
            onclick={() => save(null)}
          >Clear</button>
        {/if}
      </div>
    </div>
  {:else}
    <div class="flex items-center justify-between gap-3">
      <div class="flex flex-col gap-0.5 min-w-0">
        <span class="text-[12px] text-text2">Effort</span>
        {#if rpe != null}
          <span class="text-[15px] font-medium text-text0 truncate">
            <span class="tabular-nums">RPE {formatRpe(rpe)}</span> · {rpeLabel(rpe)}{#if note}<span class="ml-2 text-[12px] font-normal text-text2">{note}</span>{/if}
          </span>
        {:else}
          <span class="text-[14px] text-text1">How hard was it?</span>
        {/if}
      </div>
      <button
        bind:this={toggle}
        type="button"
        class="shrink-0 h-10 px-4 rounded-[10px] border border-border bg-transparent text-[14px] font-medium text-text0 inline-flex items-center gap-2 cursor-pointer hover:border-popover-border hover:bg-bg3 focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue"
        aria-label={summary ? `Edit effort, ${summary}` : 'Add effort'}
        onclick={() => void startEdit()}
      >
        {#if !summary}<UiIcon name="plus" size={14} />{/if}
        {summary ? 'Edit' : 'Add effort'}
      </button>
    </div>
  {/if}
  {#if showSplit}
    <div class="flex flex-col gap-2">
      <span aria-hidden="true" class="flex gap-1 h-1.5">
        {#if split.cardio > 0}<span class="rounded-[3px] bg-blue" style="flex: {split.cardio} 1 0; min-width: 4px"></span>{/if}
        {#if split.muscular > 0}<span class="rounded-[3px] bg-steel" style="flex: {split.muscular} 1 0; min-width: 4px"></span>{/if}
        {#if split.score < 100}<span class="rounded-[3px] bg-border" style="flex: {100 - split.score} 1 0"></span>{/if}
      </span>
      <span class="text-[12px] text-text2 tabular-nums">{split.cardio > 0 ? `Heart rate ${split.cardio} · ` : ''}Muscular {split.muscular}</span>
    </div>
  {/if}
  {#if error}
    <p class="m-0 text-[12px] text-red" role="alert">{error}</p>
  {/if}
</section>
