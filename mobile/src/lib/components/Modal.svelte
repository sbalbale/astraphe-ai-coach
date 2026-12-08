<script lang="ts">
  import { fade, slide } from 'svelte/transition';
  import { modalDialog } from '$lib/actions/modalDialog';
  import { useHistoryOverlay } from '$lib/actions/historyOverlay.svelte';
  import UiIcon from '$lib/components/ui/UiIcon.svelte';
  
  interface Props {
    show: boolean;
    title?: string;
    onClose: () => void;
    children: import('svelte').Snippet;
  }

  let { show, title, onClose, children }: Props = $props();

  const titleId = `modal-title-${Math.random().toString(36).slice(2, 9)}`;

  // Back (gesture or browser button) closes the modal before it leaves the page.
  useHistoryOverlay(() => show, () => onClose());
</script>

{#if show}
  <div 
    class="fixed inset-0 z-50 flex items-end justify-center p-0 sm:p-4 sm:items-center"
    transition:fade={{ duration: 200 }}
  >
    <!-- Backdrop -->
    <button
      type="button"
      class="absolute inset-0 bg-bg0/70"
      onclick={onClose}
      aria-label="Close modal"
    ></button>

    <!-- Modal Content -->
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby={titleId}
      use:modalDialog={{ onEscape: onClose }}
      class="relative w-full max-w-lg outline-none bg-bg1 border-t sm:border border-border rounded-t-[24px] sm:rounded-[24px] overflow-hidden max-h-[90vh] flex flex-col"
      transition:slide={{ axis: 'y', duration: 300 }}
    >
      <!-- Header -->
      <div class="px-6 py-4 flex items-center justify-between border-b border-border shrink-0">
        <h2 id={titleId} class="text-[17px] font-medium">{title || 'Details'}</h2>
        <button 
          type="button" 
          class="w-8 h-8 rounded-full bg-bg2 border border-border flex items-center justify-center text-text2 hover:text-text0 hover:bg-bg3 transition-colors"
          onclick={onClose}
          aria-label="Close"
        >
          <UiIcon name="close" size={16} />
        </button>
      </div>

      <!-- Body -->
      <div class="p-6 overflow-y-auto">
        {@render children()}
      </div>
    </div>
  </div>
{/if}
