<script lang="ts">
  /**
   * One-screen health & AI disclaimer shown before profile setup. The user must tick the box
   * to continue. Separate from the Terms / Privacy consent at signup.
   */
  import Button from '$lib/components/ui/Button.svelte';
  import { LEGAL_URLS } from '$lib/legalLinks';

  let { onAccept }: { onAccept: () => void } = $props();

  let checked = $state(false);

  function submit(e: Event) {
    e.preventDefault();
    if (checked) onAccept();
  }
</script>

<form class="flex-1 flex flex-col" onsubmit={submit} aria-labelledby="health-ack-title">
  <h1 id="health-ack-title" class="font-display text-[40px] leading-[1.05] text-text0 mt-5 mb-3">Before you start</h1>
  <p class="text-[17px] text-text1 leading-relaxed mb-6">Astraphe AI is a training tool. Please read this once.</p>

  <ul class="m-0 p-0 list-none flex flex-col gap-4 text-[15px] leading-relaxed text-text0">
    <li class="flex gap-3">
      <span aria-hidden="true" class="mt-2 w-1.5 h-1.5 rounded-full bg-blue shrink-0"></span>
      <span><strong class="font-medium">Not medical advice.</strong> Astraphe AI isn't a medical device. Scores like readiness and recovery are estimates for training guidance, not a diagnosis. Talk to a doctor before starting a new program, and about any health concern.</span>
    </li>
    <li class="flex gap-3">
      <span aria-hidden="true" class="mt-2 w-1.5 h-1.5 rounded-full bg-blue shrink-0"></span>
      <span><strong class="font-medium">The coach is an AI, not a person.</strong> It can be wrong. Check anything important, and stop if something hurts or feels wrong.</span>
    </li>
    <li class="flex gap-3">
      <span aria-hidden="true" class="mt-2 w-1.5 h-1.5 rounded-full bg-blue shrink-0"></span>
      <span><strong class="font-medium">Exercise has risks.</strong> You decide what you do and train at your own risk. In an emergency, call 911.</span>
    </li>
  </ul>

  <p class="mt-6 mb-0 text-[14px] text-text1">
    Learn more:
    <a href={LEGAL_URLS.aiTransparency} target="_blank" rel="noopener noreferrer" class="text-blue underline underline-offset-2">how the AI works</a>,
    <a href={LEGAL_URLS.terms} target="_blank" rel="noopener noreferrer" class="text-blue underline underline-offset-2">Terms of Service</a>.
  </p>

  <label class="mt-8 flex items-start gap-3 px-4 py-4 rounded-[18px] bg-bg2 border border-border cursor-pointer">
    <input type="checkbox" bind:checked class="mt-1 w-5 h-5 shrink-0 accent-[var(--blue)]" data-testid="health-ack-checkbox" />
    <span class="text-[15px] leading-relaxed text-text0">I understand Astraphe AI and its AI coach don't give medical advice, and I'll talk to a doctor about health concerns.</span>
  </label>

  <div class="mt-auto pt-10">
    <Button type="submit" disabled={!checked}>Continue</Button>
  </div>
</form>
