<script lang="ts">
  /**
   * Explainer shown before the OS notification prompt (see $lib/pushPrimer). The system
   * prompt appears only after "Turn on notifications"; "Not now" asks nothing.
   */
  import Modal from '$lib/components/Modal.svelte';

  let {
    show,
    busy = false,
    onenable,
    ondismiss
  }: {
    show: boolean;
    busy?: boolean;
    onenable: () => void;
    ondismiss: () => void;
  } = $props();
</script>

<Modal {show} title="Turn on notifications?" onClose={ondismiss}>
  <div data-testid="push-primer">
    <p class="text-[13px] text-text1 leading-relaxed">
      Astraphe AI can let you know when something needs your attention:
    </p>
    <ul class="mt-3 space-y-1.5 text-[13px] text-text1 leading-relaxed list-disc pl-5">
      <li>your coach replied, or a post-workout debrief is ready</li>
      <li>your morning readiness and weekly summary</li>
      <li>a connected app stopped sending data</li>
    </ul>
    <p class="mt-3 text-[12px] text-text2 leading-relaxed">
      Your device will ask for permission next. You can choose which notifications you get,
      set quiet hours, or turn them off any time in Profile → Notifications.
    </p>
    <div class="mt-5 flex gap-2 justify-end">
      <button
        type="button"
        class="px-4 py-2 rounded-xl text-[12px] bg-bg3 border border-border text-text1 hover:text-text0 transition-colors"
        onclick={ondismiss}
        disabled={busy}
      >
        Not now
      </button>
      <button
        type="button"
        class="px-4 py-2 rounded-xl text-[12px] border transition-colors bg-blue border-blue text-bg0 hover:brightness-110 disabled:opacity-60"
        onclick={onenable}
        disabled={busy}
      >
        {busy ? 'Turning on…' : 'Turn on notifications'}
      </button>
    </div>
  </div>
</Modal>
