<script lang="ts">
  import type { Snippet } from 'svelte';

  /**
   * Dashed secondary card: a side note under an empty state ("Meanwhile …"), a
   * placeholder for something that appears later, or a quiet info block.
   *   layout 'inline'  mono label left, text right (Meanwhile)
   *   layout 'stacked' mono label above the content (Your notes)
   */
  let {
    label,
    layout = 'stacked',
    children,
  }: { label?: string; layout?: 'inline' | 'stacked'; children: Snippet } = $props();
</script>

<div class="border border-dashed border-border rounded-card px-6 py-5 {layout === 'inline' ? 'flex gap-5 items-start' : ''}">
  {#if label}
    <p class="font-mono text-[11px] text-text2 shrink-0 {layout === 'inline' ? 'pt-1' : 'mb-2'}">{label}</p>
  {/if}
  <div class="text-[16px] leading-relaxed text-text1 min-w-0 flex-1">{@render children()}</div>
</div>
