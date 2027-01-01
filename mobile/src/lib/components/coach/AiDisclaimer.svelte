<script lang="ts">
  /** Persistent line under the coach composer: the coach is an AI, can be wrong, isn't medical advice. */
  import { LEGAL_URLS } from '$lib/legalLinks';
  import { GARMIN_COACH_NOTE } from '$lib/utils/garminConnect';

  /**
   * `garmin`: the athlete has Garmin data, so the coach's insights draw partly on it. The line
   * then ends "· uses Garmin data", naming Garmin as a contributing source (Garmin brand guidelines).
   */
  let { class: className = '', garmin = false }: { class?: string; garmin?: boolean } = $props();
</script>

<p class="m-0 text-center font-mono text-[11px] leading-snug text-text2 {className}" data-testid="ai-disclaimer">
  AI coach · can make mistakes · not medical advice ·
  <a
    href={LEGAL_URLS.aiTransparency}
    target="_blank"
    rel="noopener noreferrer"
    class="text-text1 underline underline-offset-2 hover:text-text0"
  >How the AI works<span class="sr-only"> (opens in a new tab)</span></a
  >{#if garmin}<span data-testid="garmin-derived-note">{` · ${GARMIN_COACH_NOTE}`}</span>{/if}
</p>
