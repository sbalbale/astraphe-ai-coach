<script lang="ts">
  /**
   * Persistent line under the coach composer: the coach is an AI, can be wrong, isn't medical
   * advice. Always on screen in the chat (AI-disclosure rules want it visible, not buried), so it
   * is kept to one short line on a 375 px phone (343 px of room; the longest, Garmin version is
   * about 326 px in 11 px Inter, where 11 px JetBrains Mono needed ~410): the disclosure itself is the
   * link to "How the AI works", rather than a separate link that wrapped it onto a second line.
   * (On a narrower screen, under 375 px, the Garmin version wraps to two lines, which is fine.)
   */
  import { LEGAL_URLS } from '$lib/legalLinks';
  import { GARMIN_COACH_NOTE } from '$lib/utils/garminConnect';

  /**
   * `garmin`: the athlete has Garmin data, so the coach's insights draw partly on it. The line
   * then ends "· uses Garmin data", naming Garmin as a contributing source (Garmin brand guidelines).
   */
  let { class: className = '', garmin = false }: { class?: string; garmin?: boolean } = $props();
</script>

<p class="m-0 text-center font-sans text-[11px] leading-snug text-text2 {className}" data-testid="ai-disclaimer">
  <a
    href={LEGAL_URLS.aiTransparency}
    target="_blank"
    rel="noopener noreferrer"
    class="text-text1 underline decoration-dotted decoration-text2 underline-offset-[3px] hover:text-text0"
  >AI · can make mistakes · not medical advice<span class="sr-only"> · How the AI works (opens in a new tab)</span></a
  >{#if garmin}<span data-testid="garmin-derived-note">{` · ${GARMIN_COACH_NOTE}`}</span>{/if}
</p>
