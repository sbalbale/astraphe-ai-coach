<script lang="ts">
  import type { Snippet } from 'svelte';
  
  let {
    children,
    style = '',
    glass2 = false,
    paddingClass = 'p-4',
    class: className = '',
  }: {
    children: Snippet;
    style?: string;
    glass2?: boolean;
    /** Overrides default inner padding when you need tighter/aligned metric cards */
    paddingClass?: string;
    class?: string;
  } = $props();
</script>

<div
  class="rounded-card border border-border {glass2 ? 'bg-bg3' : 'bg-bg2'} {paddingClass} {className}"
  style={style}
>
  {@render children()}
</div>
