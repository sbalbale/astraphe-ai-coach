<script lang="ts">
  import { afterNavigate } from '$app/navigation';
  import ConfirmDialog from '$lib/components/ConfirmDialog.svelte';
  import { confirmState, closeConfirm } from '$lib/confirm';

  const state = confirmState;

  // A question asked on one page means nothing on the next: a page change answers it "no"
  // (e.g. Ctrl+K and a palette pick with "Delete chat?" still up).
  afterNavigate((nav) => {
    if (nav.type !== 'enter' && $state) closeConfirm(false);
  });
</script>

{#if $state}
  <ConfirmDialog
    show={$state.open}
    title={$state.title}
    message={$state.message}
    confirmText={$state.confirmText}
    cancelText={$state.cancelText}
    confirmTone={$state.confirmTone}
    onCancel={() => closeConfirm(false)}
    onConfirm={() => closeConfirm(true)}
  />
{/if}

