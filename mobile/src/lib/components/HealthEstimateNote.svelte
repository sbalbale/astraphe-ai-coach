<script lang="ts">
  /** Small persistent note on readiness/recovery screens: the scores are estimates, not medical advice. */
  let { class: className = '' }: { class?: string } = $props();
</script>

<p class="m-0 px-1 text-[12px] leading-snug text-text2 {className}" data-testid="health-estimate-note">
  Estimates for training guidance, not medical advice. If you feel unwell, talk to a doctor.
</p>
