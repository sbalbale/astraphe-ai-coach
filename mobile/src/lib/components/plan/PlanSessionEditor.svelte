<script lang="ts">
  /**
   * Plan a session by hand, or edit a planned one: name, date, sport, main intensity, length,
   * notes, and its blocks (m:ss, zone, optional %FTP), with an "interval set" helper.
   * Strength / mobility have no blocks: one easy block for the whole session is saved.
   * A workout with no id is a new session (saved with POST).
   */
  import Modal from '$lib/components/Modal.svelte';
  import { confirm } from '$lib/confirm';
  import { openOverlay } from '$lib/actions/historyOverlay.svelte';
  import { coachMarkdown } from '$lib/lazyCoachMarkdown.svelte';
  import { errorMessage } from '$lib/apiError';
  import DatePicker from '$lib/components/DatePicker.svelte';
  import DropdownSelect from '$lib/components/DropdownSelect.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import MinSecInput from './MinSecInput.svelte';
  import type { Workout } from '$lib/types/training';
  import { athleteStore } from '$lib/stores/athleteStore.svelte';
  import { formatStepDuration } from '$lib/utils/stepDuration';
  import { format } from 'date-fns';
  import {
    SPORTS,
    ZONES,
    draftErrors,
    draftMinutes,
    estimateTss,
    fromDraft,
    hasBlocks,
    intervalSet,
    moveBlock,
    newBlock,
    pastDateError,
    toDraft,
    type Draft
  } from '$lib/utils/planEditor';

  let {
    workout,
    onSave,
    onClose
  }: {
    /** The session to edit (no id = a new one); null closes the editor. */
    workout: Workout | null;
    /** Saves; throws (ApiError) when the save failed, which the editor shows. */
    onSave: (w: Workout) => Promise<void>;
    onClose: () => void;
  } = $props();

  let draft = $state<Draft | null>(null);
  let saving = $state(false);
  let error = $state<string | null>(null);
  let showSet = $state(false);
  let set = $state({ reps: 6, work: 3, zone: '5', rest: 2 });

  /** The draft as it opened, to tell whether anything was changed. */
  let initial = '';
  /** Notes with markdown (the coach's tables, bold…) show rendered until "Edit notes". */
  let editNotes = $state(false);
  $effect(() => {
    // A fresh draft each time the editor opens.
    // (Built in a local first: reading `draft` back here would make the effect depend on it.)
    const fresh = workout ? toDraft(workout) : null;
    draft = fresh;
    initial = fresh ? JSON.stringify(fresh) : '';
    error = null;
    showSet = false;
    editNotes = !hasMarkdown(fresh?.notes ?? '');
    // Rendered notes need the (lazy) markdown renderer: plain text shows until it lands.
    if (!editNotes) void coachMarkdown.load();
  });

  function hasMarkdown(text: string): boolean {
    return /(^|\n)\s*\|.*\||\*\*|__|(^|\n)\s*(#{1,6}\s|[-*+]\s|\d+\.\s|>)/.test(text);
  }

  const dirty = () => !!draft && JSON.stringify($state.snapshot(draft)) !== initial;

  /**
   * Backdrop, Esc, Cancel, ×, Back: ask before throwing away changes. Keeping on editing after
   * Back (which already used up the modal's history entry) re-arms Back with an entry of its own.
   */
  let asking = false;
  let releaseKeep: (() => void) | null = null;
  async function requestClose() {
    if (asking) return;
    if (!dirty()) return close();
    asking = true;
    const ok = await confirm({
      title: 'Discard changes?',
      message: 'Your changes to this session will be lost.',
      confirmText: 'Discard',
      cancelText: 'Keep editing',
      confirmTone: 'danger'
    });
    asking = false;
    if (ok) return close();
    releaseKeep?.();
    releaseKeep = openOverlay(() => {
      releaseKeep = null;
      void requestClose();
    });
  }
  function close() {
    releaseKeep?.();
    releaseKeep = null;
    onClose();
  }

  const isNew = $derived(!!workout && !workout.id);
  /** Read when it's used, so an editor left open past midnight still knows today. */
  const todayIso = () => format(new Date(), 'yyyy-MM-dd');
  /** Today or later (a session already on a past day keeps its own date pickable). */
  const dateMin = $derived.by(() => {
    const t = todayIso();
    return workout?.id && workout.date && workout.date < t ? workout.date : t;
  });
  const blocksOn = $derived(!!draft && hasBlocks(draft.sport));
  const total = $derived(draft ? draftMinutes(draft) : 0);
  /** The athlete's strength / mobility TSS per hour (from their history; 14 until the profile has it). */
  const gymRates = $derived(athleteStore.profile?.gym_tss_per_hour);
  const tss = $derived(draft ? estimateTss(draft, gymRates) : 0);
  const zoneOptions = ZONES.map((z) => ({ value: z.value, label: z.label }));
  const blockZones = [{ value: '0', label: '—' }, ...[1, 2, 3, 4, 5].map((z) => ({ value: String(z), label: `Z${z}` }))];
  const setZones = blockZones.slice(1);

  function addBlock() {
    if (!draft) return;
    draft.blocks = [...draft.blocks, newBlock('Step', 10, 2)];
  }

  function addSet() {
    if (!draft || set.work <= 0) return;
    draft.blocks = [...draft.blocks, ...intervalSet(Number(set.reps), set.work, Number(set.zone), set.rest)];
    showSet = false;
  }

  async function save(e: SubmitEvent) {
    e.preventDefault();
    if (!draft || !workout || saving) return;
    const pastError = pastDateError(draft.date, workout.id ? workout.date : undefined, todayIso());
    const problems = pastError ? [pastError, ...draftErrors(draft)] : draftErrors(draft);
    if (problems.length) {
      error = problems[0];
      return;
    }
    saving = true;
    error = null;
    try {
      await onSave(fromDraft(draft, workout, gymRates));
      close();
    } catch (err) {
      error = errorMessage(err, "Couldn't save the session. Try again.");
    } finally {
      saving = false;
    }
  }

  // Number fields without the browser's spinner arrows.
  const noSpin = '[appearance:textfield] [&::-webkit-inner-spin-button]:appearance-none [&::-webkit-outer-spin-button]:appearance-none';
  const field = 'w-full p-2.5 bg-glass2 border border-border rounded-lg text-[16px] text-text0 outline-none focus:border-blue';
  const small = `w-full min-w-0 p-2 bg-glass2 border border-border rounded-lg text-[16px] text-text0 font-mono outline-none focus:border-blue text-center ${noSpin}`;
  const label = 'block text-[11px] text-text2 mb-1';
  const cap = 'block font-mono text-[11px] text-text2 mb-1';
  const iconBtn =
    'w-8 h-8 shrink-0 rounded-lg border border-border bg-transparent text-text2 cursor-pointer hover:text-text0 hover:border-text3 disabled:opacity-30 disabled:cursor-default flex items-center justify-center';
  // Phone: name + buttons, then time / zone / %FTP. sm+: one row.
  const row = 'grid grid-cols-3 sm:grid-cols-[minmax(0,1fr)_4.5rem_4.75rem_3.75rem_6.5rem] gap-1.5 items-center';
</script>

<Modal show={!!workout && !!draft} title={isNew ? 'Plan a session' : 'Edit session'} onClose={requestClose}>
  {#if draft}
    <form novalidate onsubmit={save} class="flex flex-col gap-4">
      {#if error}
        <p role="alert" class="m-0 text-[12px] text-red font-medium">{error}</p>
      {/if}

      <div>
        <label for="pse-title" class={label}>Name</label>
        <input id="pse-title" type="text" enterkeyhint="next" maxlength={120} placeholder="e.g. Steady ride" bind:value={draft.title} class={field} />
      </div>

      <div class="grid grid-cols-2 gap-3">
        <div>
          <label for="pse-date" class={label}>Date</label>
          <DatePicker id="pse-date" bind:value={draft.date} min={dateMin} ariaLabel="Session date" buttonClass="p-2.5 text-[16px]" />
        </div>
        <div>
          <label for="pse-sport" class={label}>Sport</label>
          <DropdownSelect id="pse-sport" bind:value={draft.sport} options={SPORTS} ariaLabel="Sport" buttonClass="p-2.5 text-[16px]" />
        </div>
      </div>

      {#if blocksOn}
        <div>
          <label for="pse-zone" class={label}>Main intensity</label>
          <DropdownSelect id="pse-zone" bind:value={draft.zone} options={zoneOptions} ariaLabel="Main intensity" buttonClass="p-2.5 text-[16px]" />
        </div>
      {/if}

      {#if !blocksOn || draft.blocks.length === 0}
        <fieldset class="m-0 p-0 border-0">
          <legend class={label}>Length</legend>
          <div class="flex gap-2">
            <div class="flex-1 relative">
              <input type="number" min="0" max="10" inputmode="numeric" aria-label="Hours" bind:value={draft.hours} class="{field} font-mono pr-8 {noSpin}" />
              <span class="absolute right-2.5 top-1/2 -translate-y-1/2 text-[11px] text-text2 pointer-events-none">hr</span>
            </div>
            <div class="flex-1 relative">
              <input type="number" min="0" max="59" inputmode="numeric" aria-label="Minutes" bind:value={draft.mins} class="{field} font-mono pr-9 {noSpin}" />
              <span class="absolute right-2.5 top-1/2 -translate-y-1/2 text-[11px] text-text2 pointer-events-none">min</span>
            </div>
          </div>
          <p class="m-0 mt-1.5 text-[11px] text-text2">
            {blocksOn ? 'Or build it from blocks below.' : 'Saved as one easy block for the whole session.'}
          </p>
        </fieldset>
      {/if}

      {#if blocksOn}
        <fieldset class="m-0 p-0 border-0 flex flex-col gap-2">
          <legend class={label}>Blocks</legend>
          {#if draft.blocks.length > 0}
            <div class="hidden sm:grid grid-cols-[minmax(0,1fr)_4.5rem_4.75rem_3.75rem_6.5rem] gap-1.5 {cap} !mb-0" aria-hidden="true">
              <span>Step</span><span class="text-center">Time</span><span class="text-center">Zone</span><span class="text-center">%FTP</span><span></span>
            </div>
          {/if}
          {#each draft.blocks as b, i (b.key)}
            <div class="{row} pb-2 sm:pb-0 border-b border-border/60 sm:border-0">
              <input type="text" enterkeyhint="next" aria-label="Block {i + 1} name" bind:value={b.name} class="{field} !p-2 min-w-0 col-span-2 sm:col-span-1" />
              <span class="flex gap-1 justify-end sm:order-last">
                <button type="button" class={iconBtn} aria-label="Move block {i + 1} up" disabled={i === 0} onclick={() => draft && (draft.blocks = moveBlock(draft.blocks, i, i - 1))}>
                  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="m6 15 6-6 6 6"></path></svg>
                </button>
                <button type="button" class={iconBtn} aria-label="Move block {i + 1} down" disabled={i === draft.blocks.length - 1} onclick={() => draft && (draft.blocks = moveBlock(draft.blocks, i, i + 1))}>
                  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="m6 9 6 6 6-6"></path></svg>
                </button>
                <button type="button" class={iconBtn} aria-label="Remove block {i + 1}" onclick={() => draft && (draft.blocks = draft.blocks.filter((x) => x.key !== b.key))}>
                  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M18 6 6 18M6 6l12 12"></path></svg>
                </button>
              </span>
              <MinSecInput bind:value={b.duration} ariaLabel="Block {i + 1} time (m:ss)" class={small} />
              <DropdownSelect
                bind:value={() => String(b.zone), (v) => (b.zone = Number(v))}
                options={blockZones}
                ariaLabel="Block {i + 1} zone"
                buttonClass="p-2 text-[16px] font-mono"
                popoverClass="min-w-[5.5rem]"
              />
              <input type="number" min="0" max="300" inputmode="numeric" placeholder="%FTP" aria-label="Block {i + 1} percent of FTP" bind:value={b.ftp} class={small} />
            </div>
          {/each}

          {#if showSet}
            <div class="flex flex-col gap-3 p-3 rounded-xl border border-border bg-bg2">
              <span class="text-[12px] text-text1">Interval set</span>
              <div class="grid grid-cols-2 sm:grid-cols-4 gap-2">
                <label class="flex flex-col">
                  <span class={cap}>Repeats</span>
                  <input type="number" min="1" max="50" inputmode="numeric" bind:value={set.reps} class={small} />
                </label>
                <div class="flex flex-col">
                  <span class={cap}>Work</span>
                  <MinSecInput bind:value={set.work} ariaLabel="Work time (m:ss)" class={small} />
                </div>
                <div class="flex flex-col">
                  <span class={cap}>Zone</span>
                  <DropdownSelect bind:value={set.zone} options={setZones} ariaLabel="Work zone" buttonClass="p-2 text-[16px] font-mono" />
                </div>
                <div class="flex flex-col">
                  <span class={cap}>Rest</span>
                  <MinSecInput bind:value={set.rest} ariaLabel="Rest time (m:ss)" class={small} />
                </div>
              </div>
              <span class="flex gap-2">
                <Button size="sm" full={false} onclick={addSet}>Add {set.reps} × {formatStepDuration(set.work)}</Button>
                <Button size="sm" full={false} variant="ghost" onclick={() => (showSet = false)}>Cancel</Button>
              </span>
            </div>
          {/if}

          <span class="flex flex-wrap gap-2">
            <Button size="sm" full={false} variant="secondary" onclick={addBlock}>Add block</Button>
            {#if !showSet}
              <Button size="sm" full={false} variant="secondary" onclick={() => (showSet = true)}>Add interval set</Button>
            {/if}
          </span>
        </fieldset>
      {/if}

      <div>
        {#if editNotes}
          <label for="pse-notes" class={label}>Notes</label>
          <textarea id="pse-notes" rows="4" bind:value={draft.notes} class="{field} resize-y min-h-[88px] leading-relaxed"></textarea>
        {:else}
          <div class="flex items-center justify-between mb-1">
            <span class="text-[11px] text-text2">Notes</span>
            <button type="button" class="h-8 px-2 -mr-2 border-0 bg-transparent text-[12px] text-blue cursor-pointer" onclick={() => (editNotes = true)}>Edit notes</button>
          </div>
          <div class="max-h-[240px] overflow-y-auto p-3 rounded-lg border border-border bg-glass2 prose prose-invert max-w-none text-[13px] leading-relaxed text-text0 prose-p:my-1.5 prose-ul:my-1.5 prose-table:my-1 [&_table]:w-full [&_table]:text-[12px] [&_th]:text-left [&_th]:text-text2 [&_th]:font-medium [&_td]:align-top [&_th]:pr-2 [&_td]:pr-2">
            {#if coachMarkdown.render}
              {@html coachMarkdown.render(draft.notes)}
            {:else}
              <p class="whitespace-pre-wrap">{draft.notes}</p>
            {/if}
          </div>
        {/if}
      </div>

      <div class="flex items-center justify-between gap-3 pt-1">
        <span class="font-mono text-[12px] text-text2">{formatStepDuration(total)} · {tss} TSS</span>
        <span class="flex gap-2">
          <Button size="sm" full={false} variant="ghost" onclick={requestClose}>Cancel</Button>
          <Button size="sm" full={false} type="submit" disabled={saving}>{saving ? 'Saving…' : isNew ? 'Add to plan' : 'Save'}</Button>
        </span>
      </div>
    </form>
  {/if}
</Modal>
