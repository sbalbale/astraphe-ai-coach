<script lang="ts">
  import type { Snippet } from 'svelte';

  let { children, color } = $props<{
    children: Snippet;
    color: string;
  }>();
</script>

<span class="inline-flex items-center gap-1.5 text-[11px] font-mono text-text1 px-2 py-0.5 rounded-full border border-border">
  <span class="w-1.5 h-1.5 rounded-full shrink-0" style="background: {color}" aria-hidden="true"></span>
  {@render children()}
</span>
