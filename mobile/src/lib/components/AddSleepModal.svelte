<script lang="ts">
  import { format, isValid, parseISO } from 'date-fns';
  import { errorMessage } from '$lib/apiError';
  import { ensureFocusAfterClose } from '$lib/utils/focusFallback';
  import Modal from './Modal.svelte';
  import DatePicker from './DatePicker.svelte';
  import TimePicker from './TimePicker.svelte';

  let {
    show,
    onClose,
    onSaved,
    night,
  }: {
    show: boolean;
    onClose: () => void;
    onSaved: (payload: object) => Promise<void>;
    /** The night being viewed (its bedtime date, YYYY-MM-DD); "Night of" starts there. */
    night?: string;
  } = $props();

  function yesterdayStr() {
    const d = new Date();
    d.setDate(d.getDate() - 1);
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  }

  function todayStr() {
    const d = new Date();
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  }

  const isDay = (s: string | undefined): s is string => !!s && s.length === 10 && isValid(parseISO(s));
  /** Night of the viewed night, or last night; never after last night (it hasn't ended). */
  function defaultNight(): string {
    const y = yesterdayStr();
    return isDay(night) && night <= y ? night : y;
  }

  let nightOf = $state(defaultNight());
  // Each time the form opens, start on the night being viewed.
  let wasOpen = false;
  $effect.pre(() => {
    if (show && !wasOpen) nightOf = defaultNight();
    wasOpen = show;
  });
  const nightLabel = $derived(isDay(nightOf) ? format(parseISO(nightOf), 'EEE d MMM yyyy') : '');
  let bedtime = $state('22:00');
  let wakeTime = $state('06:30');

  let saving = $state(false);
  let error = $state('');

  function computeTimes(): { bedtimeDt: Date; wakeupDt: Date; durationMin: number } | null {
    const [by, bm, bd] = nightOf.split('-').map(Number);
    const [bhrs, bmins] = bedtime.split(':').map(Number);
    const [whrs, wmins] = wakeTime.split(':').map(Number);

    const bedtimeDt = new Date(by, bm - 1, bd, bhrs, bmins, 0, 0);
    // Wake time on next day if wake hour <= bedtime hour (crosses midnight)
    const sameDay = whrs > bhrs || (whrs === bhrs && wmins > bmins);
    const wakeDate = sameDay ? new Date(by, bm - 1, bd) : new Date(by, bm - 1, bd + 1);
    const wakeupDt = new Date(wakeDate.getFullYear(), wakeDate.getMonth(), wakeDate.getDate(), whrs, wmins, 0, 0);

    const durationMin = Math.round((wakeupDt.getTime() - bedtimeDt.getTime()) / 60000);
    return { bedtimeDt, wakeupDt, durationMin };
  }

  const computed = $derived(computeTimes());
  const durationMin = $derived(computed?.durationMin ?? 0);
  /** A wake time that hasn't happened yet (e.g. last night with a 22:00 bedtime and a wake time later today). */
  const wakeInFuture = $derived(!!computed && computed.wakeupDt.getTime() > Date.now());

  function formatDuration(mins: number) {
    if (mins <= 0) return '--';
    const h = Math.floor(mins / 60);
    const m = mins % 60;
    return h > 0 ? `${h}h ${m}m` : `${m}m`;
  }

  const canSubmit = $derived(
    nightOf.length === 10 &&
    bedtime.length === 5 &&
    wakeTime.length === 5 &&
    durationMin >= 30 &&
    durationMin <= 720 &&
    !wakeInFuture &&
    !saving
  );

  function resetForm() {
    nightOf = defaultNight();
    bedtime = '22:00';
    wakeTime = '06:30';
    error = '';
  }

  // If the layout changed while open (phone <-> wide), the button that opened the form is
  // gone: send focus to the new layout's Log sleep button, else the page heading.
  const TRIGGER = '[data-log-sleep]';

  function handleClose() {
    resetForm();
    onClose();
    ensureFocusAfterClose(TRIGGER);
  }

  async function handleSubmit(e: Event) {
    e.preventDefault();
    if (!canSubmit || !computed) return;
    error = '';

    const { bedtimeDt, wakeupDt, durationMin: durMin } = computed;
    // date = wake-up date (calendar day the sleep ended on)
    const wakeDate = wakeupDt;
    const dateStr = `${wakeDate.getFullYear()}-${String(wakeDate.getMonth() + 1).padStart(2, '0')}-${String(wakeDate.getDate()).padStart(2, '0')}`;

    const payload = {
      date: dateStr,
      source: 'manual',
      sleep_bedtime: bedtimeDt.toISOString(),
      sleep_wakeup: wakeupDt.toISOString(),
      sleep_duration_min: durMin,
      sleep_in_bed_min: durMin,
    };

    saving = true;
    try {
      await onSaved(payload);
      resetForm();
      onClose();
      ensureFocusAfterClose(TRIGGER);
    } catch (e) {
      error = errorMessage(e, "Couldn't save your sleep. Try again.");
    } finally {
      saving = false;
    }
  }
</script>

<Modal {show} title="Log sleep" onClose={handleClose}>
  <form onsubmit={handleSubmit} class="flex flex-col gap-4">
    {#if error}
      <p class="text-[12px] text-red font-medium">{error}</p>
    {/if}

    <div>
      <label for="sleep-night" class="block text-[11px] text-text2 mb-1">Night of</label>
      <DatePicker
        id="sleep-night"
        bind:value={nightOf}
        max={todayStr()}
        label={nightLabel}
        ariaLabel="Night of"
        buttonClass="p-2.5 text-sm"
      />
    </div>

    <div class="grid grid-cols-2 gap-3">
      <div>
        <label for="sleep-bedtime" class="block text-[11px] text-text2 mb-1">Bedtime</label>
        <TimePicker
          id="sleep-bedtime"
          bind:value={bedtime}
          ariaLabel="Bedtime"
          buttonClass="p-2.5 text-sm"
          minuteStep={1}
        />
      </div>
      <div>
        <label for="sleep-wake" class="block text-[11px] text-text2 mb-1">Wake time</label>
        <TimePicker
          id="sleep-wake"
          bind:value={wakeTime}
          ariaLabel="Wake time"
          buttonClass="p-2.5 text-sm"
          minuteStep={1}
        />
      </div>
    </div>

    <div class="px-3 py-3 bg-bg3 border border-border rounded-xl">
      <p class="text-[11px] text-text2 font-mono mb-0.5">Duration</p>
      <p class="text-sm font-medium text-text0 tabular-nums">{formatDuration(durationMin)}</p>
      {#if wakeInFuture}
        <p class="text-[12px] text-red mt-1">That wake time hasn't happened yet. Pick an earlier night or time.</p>
      {:else if durationMin > 0 && durationMin < 30}
        <p class="text-[12px] text-red mt-1">Duration seems too short (min 30 min).</p>
      {:else if durationMin > 720}
        <p class="text-[12px] text-red mt-1">Duration over 12 hours — check your times.</p>
      {/if}
    </div>

    <button
      type="submit"
      disabled={!canSubmit}
      class="w-full py-3 bg-blue text-bg0 text-sm font-medium rounded-xl hover:bg-blue/90 transition-colors disabled:opacity-50 disabled:cursor-not-allowed mt-1"
    >
      {saving ? 'Saving…' : 'Log sleep'}
    </button>
  </form>
</Modal>
