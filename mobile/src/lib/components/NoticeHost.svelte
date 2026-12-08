<script lang="ts">
  /** Renders the app-wide notice from lib/notice.svelte.ts (mounted once in the root layout). */
  import { fade } from 'svelte/transition';
  import UiIcon from '$lib/components/ui/UiIcon.svelte';
  import { notice } from '$lib/notice.svelte';
  import { viewport } from '$lib/stores/viewport.svelte';
</script>

<!-- Phone: at the top, over the page title. At the bottom it covered the controls a
     page keeps there for 6 s (the coach composer and its quick replies, bottom sheets). -->
<div
  aria-live="assertive"
  class="fixed left-4 right-4 z-[90] mx-auto max-w-[480px] pointer-events-none {viewport.wide ? 'bottom-6' : 'top-[calc(env(safe-area-inset-top,0px)+12px)]'}"
>
  {#if notice.current}
    {#key notice.current.id}
      <div
        role={notice.current.tone === 'error' ? 'alert' : 'status'}
        transition:fade={{ duration: 150 }}
        class="pointer-events-auto flex items-center gap-3 min-h-12 pl-4 pr-1 rounded-[14px] border shadow-[0_8px_24px_rgba(0,0,0,0.45)] text-[14px] text-text0 {notice.current.tone === 'error' ? 'bg-bg2 border-red/40' : 'bg-bg2 border-border'}"
      >
        {#if notice.current.tone === 'error'}<span class="shrink-0 text-red"><UiIcon name="alert" size={16} /></span>{/if}
        <span class="flex-1 py-3">{notice.current.message}</span>
        <button
          type="button"
          aria-label="Dismiss"
          class="shrink-0 w-10 h-10 rounded-xl border-0 bg-transparent text-text2 flex items-center justify-center cursor-pointer hover:text-text0"
          onclick={() => notice.dismiss()}
        >
          <UiIcon name="close" size={16} />
        </button>
      </div>
    {/key}
  {/if}
</div>
