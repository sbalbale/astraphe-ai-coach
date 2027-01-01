<script lang="ts">
  /**
   * What the coach remembers (Profile → Privacy → Coach memories): the facts the AI coach
   * saved about you (injuries, goals, races, preferences), each deletable. Works without
   * Premium or the AI consent: it's your data.
   */
  import { onMount } from 'svelte';
  import SubpageHeader from '$lib/components/SubpageHeader.svelte';
  import FormAlert from '$lib/components/ui/FormAlert.svelte';
  import { confirm } from '$lib/confirm';
  import { errorMessage } from '$lib/apiError';
  import { deleteCoachMemory, listCoachMemories, MEMORY_PAGE, type CoachMemory } from '$lib/api/accountData';

  let memories = $state<CoachMemory[] | null>(null);
  let error = $state('');
  let busyId = $state<string | null>(null);
  /** The last page was full, so there may be more. */
  let more = $state(false);
  let loadingMore = $state(false);

  async function load(offset: number) {
    error = '';
    try {
      const page = await listCoachMemories(offset);
      const seen = new Set((memories ?? []).map((m) => m.id));
      memories = [...(offset ? (memories ?? []) : []), ...page.filter((m) => !seen.has(m.id))];
      more = page.length === MEMORY_PAGE;
    } catch (e) {
      error = errorMessage(e, "Couldn't load what the coach remembers. Try again.");
      memories ??= [];
    }
  }

  onMount(() => load(0));

  async function loadMore() {
    if (loadingMore) return;
    loadingMore = true;
    // Deleted rows shifted the rest up; a repeat is filtered out by id.
    await load(Math.max(0, (memories ?? []).length));
    loadingMore = false;
  }

  async function remove(m: CoachMemory) {
    const ok = await confirm({
      title: 'Delete this memory?',
      message: `The coach will forget: "${m.content}"`,
      confirmText: 'Delete',
      confirmTone: 'danger'
    });
    if (!ok) return;
    busyId = m.id;
    error = '';
    try {
      await deleteCoachMemory(m.id);
      memories = (memories ?? []).filter((x) => x.id !== m.id);
    } catch (e) {
      error = errorMessage(e, "Couldn't delete that. Try again.");
    } finally {
      busyId = null;
    }
  }

  function fmt(iso: string | null | undefined): string {
    if (!iso) return '';
    // A bare date (event_date) is a calendar day: read it as local, not UTC midnight.
    const d = /^\d{4}-\d{2}-\d{2}$/.test(iso) ? new Date(`${iso}T00:00:00`) : new Date(iso);
    return Number.isNaN(d.getTime()) ? '' : d.toLocaleDateString();
  }
</script>

<svelte:head><title>Coach memories · Astraphe AI</title></svelte:head>

<div class="flex flex-col gap-4 pb-6">
  <SubpageHeader title="Coach memories" backLabel="Privacy" backHref="/profile/privacy" />

  <p class="m-0 text-[13px] leading-[1.45] text-text2">
    Things the AI coach saved about you to use in later chats. Delete anything you don't want it to keep.
    Deleting a chat doesn't delete what was saved from it.
  </p>

  {#if error}
    <FormAlert>{error}</FormAlert>
  {/if}

  {#if memories === null}
    <p class="m-0 text-[13px] text-text2" role="status">Loading…</p>
  {:else if memories.length === 0}
    <p class="m-0 px-5 py-4 rounded-[24px] bg-bg2 border border-border text-[14px] text-text2" data-testid="memories-empty">
      The coach hasn't saved anything about you.
    </p>
  {:else}
    <ul aria-label="Coach memories" class="m-0 p-0 list-none bg-bg2 border border-border rounded-[24px] px-5 py-1 flex flex-col">
      {#each memories as m, i (m.id)}
        <li class="flex items-start gap-4 py-3.5 {i ? 'border-t border-border' : ''}">
          <div class="flex-1 min-w-0 flex flex-col gap-0.5">
            <span class="text-[15px] leading-[1.4] text-text0 break-words">{m.content}</span>
            <span class="text-[12px] text-text2">
              {m.memory_type === 'race' ? 'Race' : 'Note'}{#if m.event_date} · {fmt(m.event_date)}{/if} · saved {fmt(m.created_at)}
            </span>
          </div>
          <button
            type="button"
            class="h-9 px-3 rounded-[10px] border border-red/70 bg-transparent text-red text-[13px] font-medium cursor-pointer disabled:opacity-40"
            aria-label="Delete memory: {m.content}"
            disabled={busyId !== null}
            onclick={() => remove(m)}
          >
            {busyId === m.id ? 'Deleting…' : 'Delete'}
          </button>
        </li>
      {/each}
    </ul>
    {#if more}
      <button
        type="button"
        class="h-11 rounded-[14px] border border-border bg-transparent text-text0 text-sm font-medium cursor-pointer disabled:opacity-40"
        disabled={loadingMore}
        onclick={loadMore}
      >
        {loadingMore ? 'Loading…' : 'Show more'}
      </button>
    {/if}
  {/if}
</div>
