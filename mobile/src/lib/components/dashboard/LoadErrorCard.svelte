<script lang="ts">
  /**
   * Quiet "couldn't load" state with Retry. Shown in place of an empty state when a request
   * failed, so a 429 / 500 / offline never reads as "nothing here".
   * (Lives with the dashboard components; Plan, Weight and Chat use it too.)
   */
  import Button from '$lib/components/ui/Button.svelte';
  import UiIcon from '$lib/components/ui/UiIcon.svelte';

  let {
    title,
    message = 'Check your connection and try again',
    retrying = false,
    onretry,
    compact = false,
    class: className = ''
  }: {
    title: string;
    message?: string;
    retrying?: boolean;
    onretry: () => void;
    /** Narrow places (a list column): stacks the button under the text. */
    compact?: boolean;
    class?: string;
  } = $props();
</script>

<div
  role="status"
  class="bg-bg2 border border-border rounded-[20px] {compact ? 'p-4 flex flex-col items-start gap-3' : 'px-5 py-4 flex items-center gap-4'} {className}"
>
  <div class="flex items-start gap-3 min-w-0 flex-1">
    <span class="shrink-0 w-8 h-8 rounded-xl bg-bg3 border border-border text-text1 flex items-center justify-center">
      <UiIcon name="alert" size={16} />
    </span>
    <div class="min-w-0 flex flex-col gap-1">
      <p class="m-0 text-[15px] font-medium text-text0">{title}</p>
      <p class="m-0 text-[13px] leading-[1.45] text-text2">{message}</p>
    </div>
  </div>
  <Button variant="secondary" size="sm" full={false} disabled={retrying} onclick={onretry} class="shrink-0">
    <UiIcon name="refresh" size={14} />
    {retrying ? 'Retrying…' : 'Retry'}
  </Button>
</div>
