<script lang="ts">
  /**
   * Coach chats (Profile → Privacy → Coach chats): read and delete past coach conversations.
   * Read-only and available on every plan, so an account without Premium (or that withdrew
   * the AI consent) can still see and delete its chats. Chatting happens in the Coach tab.
   */
  import { onMount } from 'svelte';
  import SubpageHeader from '$lib/components/SubpageHeader.svelte';
  import FormAlert from '$lib/components/ui/FormAlert.svelte';
  import { confirm } from '$lib/confirm';
  import { errorMessage } from '$lib/apiError';
  import {
    CHAT_MESSAGE_LIMIT,
    deleteCoachChat,
    getCoachChatMessages,
    listCoachChats,
    type CoachChat,
    type CoachChatMessage
  } from '$lib/api/accountData';

  let chats = $state<CoachChat[] | null>(null);
  let openId = $state<string | null>(null);
  let messages = $state<CoachChatMessage[] | null>(null);
  let error = $state('');
  let busyId = $state<string | null>(null);
  let next = $state<number | null>(null);
  let loadingMore = $state(false);

  async function loadPage(offset: number) {
    try {
      const page = await listCoachChats(offset);
      // Deleting shifts later rows up a little; drop any repeat rather than show it twice.
      const seen = new Set((chats ?? []).map((c) => c.id));
      chats = [...(offset ? (chats ?? []) : []), ...page.chats.filter((c) => !seen.has(c.id))];
      next = page.next;
    } catch (e) {
      error = errorMessage(e, "Couldn't load your coach chats. Try again.");
      chats ??= [];
    }
  }

  onMount(() => loadPage(0));

  async function loadMore() {
    if (next === null || loadingMore) return;
    loadingMore = true;
    error = '';
    await loadPage(next);
    loadingMore = false;
  }

  async function toggle(c: CoachChat) {
    if (openId === c.id) {
      openId = null;
      messages = null;
      return;
    }
    openId = c.id;
    messages = null;
    error = '';
    try {
      const rows = await getCoachChatMessages(c.id);
      if (openId === c.id) messages = rows;
    } catch (e) {
      if (openId === c.id) {
        error = errorMessage(e, "Couldn't load that chat. Try again.");
        openId = null;
      }
    }
  }

  async function remove(c: CoachChat) {
    const ok = await confirm({
      title: 'Delete this chat?',
      message: 'Its messages and any photos you sent in it are deleted. What the coach saved to memory stays until you delete it there.',
      confirmText: 'Delete',
      confirmTone: 'danger'
    });
    if (!ok) return;
    busyId = c.id;
    error = '';
    try {
      await deleteCoachChat(c.id);
      chats = (chats ?? []).filter((x) => x.id !== c.id);
      if (next !== null) next = Math.max(0, next - 1);
      if (openId === c.id) {
        openId = null;
        messages = null;
      }
    } catch (e) {
      error = errorMessage(e, "Couldn't delete that chat. Try again.");
    } finally {
      busyId = null;
    }
  }

  const fmt = (iso: string | null | undefined) => {
    const d = iso ? new Date(iso) : null;
    return d && !Number.isNaN(d.getTime()) ? d.toLocaleDateString() : '';
  };
</script>

<svelte:head><title>Coach chats · Astraphe AI</title></svelte:head>

<div class="flex flex-col gap-4 pb-6">
  <SubpageHeader title="Coach chats" backLabel="Privacy" backHref="/profile/privacy" />

  <p class="m-0 text-[13px] leading-[1.45] text-text2">Read or delete your past conversations with the AI coach.</p>

  {#if error}
    <FormAlert>{error}</FormAlert>
  {/if}

  {#if chats === null}
    <p class="m-0 text-[13px] text-text2" role="status">Loading…</p>
  {:else if chats.length === 0}
    <p class="m-0 px-5 py-4 rounded-[24px] bg-bg2 border border-border text-[14px] text-text2" data-testid="chats-empty">
      You have no coach chats.
    </p>
  {:else}
    <ul aria-label="Coach chats" class="m-0 p-0 list-none bg-bg2 border border-border rounded-[24px] px-5 py-1 flex flex-col">
      {#each chats as c, i (c.id)}
        <li class="flex flex-col gap-2 py-3.5 {i ? 'border-t border-border' : ''}">
          <div class="flex items-center gap-4">
            <button
              type="button"
              class="flex-1 min-w-0 flex flex-col gap-0.5 text-left bg-transparent border-0 p-0 cursor-pointer text-text0"
              aria-expanded={openId === c.id}
              onclick={() => toggle(c)}
            >
              <span class="text-[15px] font-medium truncate">{c.title || 'Untitled chat'}</span>
              <span class="text-[12px] text-text2">{fmt(c.updated_at ?? c.created_at)}</span>
            </button>
            <button
              type="button"
              class="h-9 px-3 rounded-[10px] border border-red/70 bg-transparent text-red text-[13px] font-medium cursor-pointer disabled:opacity-40"
              aria-label="Delete chat: {c.title || 'Untitled chat'}"
              disabled={busyId !== null}
              onclick={() => remove(c)}
            >
              {busyId === c.id ? 'Deleting…' : 'Delete'}
            </button>
          </div>
          {#if openId === c.id}
            {#if messages === null}
              <p class="m-0 text-[13px] text-text2" role="status">Loading…</p>
            {:else}
              <ol class="m-0 p-0 list-none flex flex-col gap-2" aria-label="Messages">
                {#each messages as m (m.id)}
                  <li class="flex flex-col gap-0.5 px-3 py-2 rounded-[12px] {m.role === 'user' ? 'bg-bg1' : 'bg-bg3'}">
                    <span class="font-mono text-[11px] text-text2">{m.role === 'user' ? 'You' : 'Coach'} · {fmt(m.created_at)}</span>
                    <span class="text-[14px] leading-[1.45] text-text0 whitespace-pre-wrap break-words">{m.content}</span>
                    {#if (m.image_urls?.length ?? 0) > 0 || (m.attachments?.length ?? 0) > 0}
                      <span class="text-[12px] text-text2">
                        {(m.image_urls?.length ?? 0) + (m.attachments?.length ?? 0)} attachment(s)
                      </span>
                    {/if}
                  </li>
                {/each}
              </ol>
              {#if messages.length >= CHAT_MESSAGE_LIMIT}
                <p class="m-0 text-[12px] text-text2">
                  Showing the first {CHAT_MESSAGE_LIMIT} messages. The whole chat is in Download my data.
                </p>
              {/if}
            {/if}
          {/if}
        </li>
      {/each}
    </ul>
    {#if next !== null}
      <button
        type="button"
        class="h-11 rounded-[14px] border border-border bg-transparent text-text0 text-sm font-medium cursor-pointer disabled:opacity-40"
        disabled={loadingMore}
        onclick={loadMore}
      >
        {loadingMore ? 'Loading…' : 'Show older chats'}
      </button>
    {/if}
  {/if}
</div>
