<script lang="ts">
  /** Persistent line under the coach composer: the coach is an AI, can be wrong, isn't medical advice. */
  import { LEGAL_URLS } from '$lib/legalLinks';

  let { class: className = '' }: { class?: string } = $props();
</script>

<p class="m-0 text-center font-mono text-[11px] leading-snug text-text2 {className}" data-testid="ai-disclaimer">
  AI coach · can make mistakes · not medical advice ·
  <a
    href={LEGAL_URLS.aiTransparency}
    target="_blank"
    rel="noopener noreferrer"
    class="text-text1 underline underline-offset-2 hover:text-text0"
  >How the AI works<span class="sr-only"> (opens in a new tab)</span></a>
</p>
