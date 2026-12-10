<script lang="ts" module>
  import { SvelteMap } from 'svelte/reactivity';

  export type TipKind = 'recovery' | 'strain' | 'training-load';

  // Per kind + day, for the session: going back to a day shows its tip at once.
  const memo = new SvelteMap<string, string | null>();
  const inFlight = new Map<string, Promise<string | null>>();
</script>

<script lang="ts">
  /**
   * The coach's note for one screen and day (Recovery, Strain, Trends), as Sleep shows it.
   * Premium gets the AI text; free gets the backend's rule-based tip. Hidden when there's none.
   *   variant 'card'   a dashed card of its own, blue label (phone pages, desktop rows)
   *   variant 'inset'  a quieter card inside a desktop panel, as on Sleep
   */
  import { api } from '$lib/api';
  import { analysisNavEpoch } from '$lib/analysisNavEpoch.svelte';
  import { sharedRequest } from '$lib/utils/sharedRequest';

  let { kind, day, variant = 'card' }: { kind: TipKind; day: string | null | undefined; variant?: 'card' | 'inset' } = $props();

  let text = $state<string | null>(null);
  let loading = $state(false);
  let activeKey: string | null = null;

  $effect(() => {
    void analysisNavEpoch.epoch;
    if (!day) {
      text = null;
      return;
    }
    const key = `${kind}:${day}`;
    activeKey = key;
    const cached = memo.get(key);
    if (cached !== undefined) {
      text = cached;
      loading = false;
      return;
    }
    text = null;
    loading = true;
    const param = kind === 'training-load' ? 'end_day' : 'day';
    sharedRequest(inFlight, key, async () => {
      const res = await api.get<{ analysis?: { content?: unknown } }>(`/v1/analysis/${kind}?${param}=${encodeURIComponent(day)}`);
      const content = typeof res?.analysis?.content === 'string' ? res.analysis.content.trim() : '';
      return content || null;
    })
      .then((next) => {
        memo.set(key, next);
        if (activeKey === key) text = next;
      })
      .catch(() => {
        // Not memoised: the next visit asks again.
      })
      .finally(() => {
        if (activeKey === key) loading = false;
      });
  });
</script>

{#if text || loading}
  {#if variant === 'inset'}
    <div class="flex gap-3 items-start px-3.5 py-3 rounded-[14px] bg-bg1 border border-dashed border-popover-border">
      <span class="font-mono text-[11px] text-text2 pt-0.5">Tip</span>
      <span class="text-[13px] leading-[1.45] text-text0/85" aria-live="polite">{text ?? 'Analyzing…'}</span>
    </div>
  {:else}
    <div class="flex gap-3 items-start px-4 py-3.5 rounded-[18px] bg-bg1 border border-dashed border-border">
      <span class="font-mono text-[11px] text-blue pt-0.5">Tip</span>
      <span class="text-[13px] leading-[1.45] text-text1" aria-live="polite">{text ?? 'Analyzing…'}</span>
    </div>
  {/if}
{/if}
