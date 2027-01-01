<script lang="ts">
  /**
   * "Report this reply" under an AI coach message (App Store Review Guidelines 1.2 / 4.7):
   * a small flag button that opens a reason picker, then thanks the user with a notice.
   */
  import Modal from '$lib/components/Modal.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import FormAlert from '$lib/components/ui/FormAlert.svelte';
  import { errorMessage } from '$lib/apiError';
  import { notice } from '$lib/notice.svelte';
  import {
    REPORT_NOTE_MAX,
    REPORT_REASONS,
    reportCoachMessage,
    type ReportReason
  } from '$lib/api/coachReports';

  let {
    messageId,
    report = reportCoachMessage
  }: {
    messageId: string;
    /** Injected in tests. */
    report?: (id: string, reason: ReportReason, note?: string) => Promise<void>;
  } = $props();

  let open = $state(false);
  let reason = $state<ReportReason | null>(null);
  let note = $state('');
  let sending = $state(false);
  let error = $state<string | null>(null);
  let reported = $state(false);

  const groupName = `report-reason-${Math.random().toString(36).slice(2, 9)}`;

  function openPicker() {
    reason = null;
    note = '';
    error = null;
    open = true;
  }

  // Always closes (Back from the modal's history entry must too); a report still in flight
  // finishes and thanks the user.
  function close() {
    open = false;
  }

  async function submit(e: Event) {
    e.preventDefault();
    if (!reason || sending) return;
    sending = true;
    error = null;
    try {
      await report(messageId, reason, note);
      reported = true;
      open = false;
      notice.info("Thanks for the report. We'll review this reply.");
    } catch (err) {
      error = errorMessage(err, "Couldn't send your report. Try again.");
    } finally {
      sending = false;
    }
  }
</script>

<button
  type="button"
  class="self-end -mt-1 h-8 px-2 inline-flex items-center gap-1.5 rounded-lg border-0 bg-transparent font-mono text-[11px] text-text2 cursor-pointer hover:text-text0 disabled:cursor-default disabled:hover:text-text2"
  aria-label={reported ? 'Reply reported' : 'Report this reply'}
  title={reported ? 'Reported' : 'Report this reply'}
  disabled={reported}
  onclick={openPicker}
>
  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 21V4M5 4h11l-2 4 2 4H5"></path></svg>
  <span aria-hidden="true">{reported ? 'Reported' : 'Report'}</span>
</button>

<Modal show={open} title="Report this reply" onClose={close}>
  <form class="flex flex-col gap-5" onsubmit={submit}>
    <fieldset class="m-0 p-0 border-0 flex flex-col gap-2">
      <legend class="mb-2 text-[14px] text-text1">What's wrong with it?</legend>
      {#each REPORT_REASONS as r (r.value)}
        <label class="flex items-start gap-3 px-4 py-3 rounded-[14px] border cursor-pointer {reason === r.value ? 'border-blue bg-bg3' : 'border-border bg-bg2'}">
          <input type="radio" name={groupName} value={r.value} bind:group={reason} class="mt-1 accent-[var(--blue)]" />
          <span class="flex flex-col gap-0.5">
            <span class="text-[15px] text-text0">{r.label}</span>
            <span class="text-[13px] text-text2">{r.hint}</span>
          </span>
        </label>
      {/each}
    </fieldset>
    <div>
      <label for="{groupName}-note" class="block text-[14px] text-text1 mb-2">Anything else? <span class="text-text2">· optional</span></label>
      <textarea
        id="{groupName}-note"
        bind:value={note}
        maxlength={REPORT_NOTE_MAX}
        rows="3"
        class="w-full px-4 py-3 bg-bg2 border border-border rounded-[14px] text-[16px] text-text0 outline-none focus:border-blue resize-none"
      ></textarea>
    </div>
    {#if error}<FormAlert>{error}</FormAlert>{/if}
    <p class="m-0 text-[13px] text-text2">
      If a reply suggested something that could hurt you, don't follow it. For a medical emergency, call 911.
    </p>
    <div class="flex gap-3">
      <Button variant="secondary" full={false} class="flex-1" onclick={close} disabled={sending}>Cancel</Button>
      <Button type="submit" full={false} class="flex-1" disabled={!reason || sending}>{sending ? 'Sending…' : 'Send report'}</Button>
    </div>
  </form>
</Modal>
