<script lang="ts">
  import { tick } from 'svelte';
  import { errorMessage } from '$lib/apiError';
  import { athleteStore } from '$lib/stores/athleteStore.svelte';
  import { workoutMeta } from '$lib/utils/bodyWide';
  import { normalizeRpe } from '$lib/utils/rpe';
  import { dismissRpePrompt, loadRpeDismissals, rpePromptQueue } from '$lib/utils/rpePrompt';
  import { getWorkoutLabel } from '$lib/utils/trainingFormat';
  import RpePicker from './RpePicker.svelte';

  /**
   * Today: "How hard was {title}?" for workouts that started today with no session RPE,
   * one at a time, oldest first. Save PATCHes the RPE (the server recomputes strain) and the
   * store refresh drops it from the queue; Not now is remembered per workout, per user.
   * Renders nothing once every one is rated or dismissed.
   */
  let { todayIso }: { todayIso: string } = $props();
  const uid = $props.id();

  let dismissed = $state<string[]>(Object.keys(loadRpeDismissals()));
  /** Saved here: hidden at once, even before the refreshed workouts arrive. */
  let saved = $state<string[]>([]);
  let draft = $state<number | null>(null);
  let saving = $state(false);
  let error = $state('');
  let section = $state<HTMLElement | null>(null);

  const queue = $derived(rpePromptQueue(athleteStore.workouts, todayIso, [...dismissed, ...saved]));
  const current = $derived(queue[0] ?? null);
  const currentId = $derived(current ? String(current.id) : null);
  const title = $derived(current ? current.title?.trim() || `${getWorkoutLabel(current.sport)} session` : '');
  const meta = $derived.by(() => {
    if (!current) return '';
    const start = new Date(current.started_at);
    const time = Number.isNaN(start.getTime()) ? '' : start.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
    return [time, workoutMeta(current)].filter(Boolean).join(' · ');
  });

  // Another workout comes up: start from a blank pick.
  $effect(() => {
    void currentId;
    draft = null;
    error = '';
  });

  /** Keep keyboard users in place when the next workout replaces this one. */
  async function focusNext() {
    await tick();
    section?.focus();
  }

  async function save() {
    const id = currentId;
    const rpe = normalizeRpe(draft);
    if (!id || rpe == null || saving) return;
    saving = true;
    error = '';
    try {
      await athleteStore.updateWorkout(id, { rpe });
      saved = [...saved, id];
      void focusNext();
    } catch (e) {
      error = errorMessage(e, "Couldn't save the effort. Try again.");
    } finally {
      saving = false;
    }
  }

  function notNow() {
    const id = currentId;
    if (!id) return;
    dismissed = Object.keys(dismissRpePrompt(id));
    // Unknown user (nothing stored): still hide it for this visit.
    if (!dismissed.includes(id)) dismissed = [...dismissed, id];
    void focusNext();
  }
</script>

{#if current}
  <section
    bind:this={section}
    tabindex="-1"
    aria-labelledby="{uid}-title"
    class="bg-bg2 border border-border rounded-card p-5 flex flex-col gap-3 outline-none focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue"
  >
    <div class="flex items-baseline justify-between gap-3 min-w-0">
      <div class="flex flex-col gap-1 min-w-0">
        <h2 id="{uid}-title" class="m-0 text-[15px] font-medium text-text0 leading-snug break-words">How hard was {title}?</h2>
        {#if meta}<span class="font-mono text-[12px] text-text2 tabular-nums">{meta}</span>{/if}
      </div>
      {#if queue.length > 1}
        <span class="shrink-0 font-mono text-[12px] text-text2 tabular-nums">{queue.length - 1} more today</span>
      {/if}
    </div>
    {#key currentId}
      <RpePicker bind:value={draft} legend="How hard was {title}?" legendHidden compact disabled={saving} />
    {/key}
    <div class="flex items-center gap-2">
      <button
        type="button"
        class="h-10 px-4 rounded-xl border-0 bg-blue text-on-accent text-[14px] font-medium cursor-pointer hover:bg-blue/90 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-blue disabled:opacity-50 disabled:cursor-not-allowed"
        disabled={saving || draft == null}
        onclick={() => void save()}
      >{saving ? 'Saving…' : 'Save'}</button>
      <button
        type="button"
        class="h-10 px-4 rounded-xl border border-border bg-transparent text-[14px] text-text1 cursor-pointer hover:text-text0 hover:border-popover-border focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue disabled:opacity-50"
        disabled={saving}
        onclick={notNow}
      >Not now</button>
    </div>
    {#if error}
      <p class="m-0 text-[12px] text-red" role="alert">{error}</p>
    {/if}
  </section>
{/if}
