<script lang="ts">
  const SAVE_FALLBACK = "Couldn't save your changes. Try again.";
  import { errorMessage, readableDetail } from '$lib/apiError';
  import SubpageHeader from '$lib/components/SubpageHeader.svelte';
  import SelectMenu from '$lib/components/SelectMenu.svelte';
  import { athleteStore } from '$lib/stores/athleteStore.svelte';
  import { convertPace, isValidPace, normalizeUnits, type Units, formatPaceInput } from '$lib/utils/units';
  import { onMount } from 'svelte';
  import { useUnsavedChanges } from '$lib/unsavedChanges';
  import { trainingSettingsPatch, validateTrainingAnchors, type FieldErrors, type TrainingSettingsForm } from '$lib/utils/profileValidation';

  // Empty until the athlete sets them: invented values (280 W / 185 bpm / 5:00) used to
  // be saved as real anchors on any save, then drove zones, plan targets and W/kg.
  let maxHR = $state<number | null>(null);
  let restingHR = $state<number | null>(null);
  /** Writable preference — use profile.hr_zone_method, not generated profile.zone_method */
  let hrZoneMethod = $state('lthr');
  let thresholdHR = $state<number | null>(null);
  let ftp = $state<number | null>(null);
  let pace = $state('');
  const LEGACY_SPORT_FOCUS: Record<string, string> = {
    running: 'run',
    cycling: 'bike',
    swimming: 'swim',
    rowing: 'row',
    strength: 'strength',
    mobility: 'mobility'
  };

  function coerceSportFocus(raw: string): string {
    const t = raw.toLowerCase();
    return LEGACY_SPORT_FOCUS[t] ?? t;
  }

  let sport = $state('run');
  let units = $state<Units>('metric');
  let timeFormat = $state('12h');
  let initialized = $state(false);
  let saving = $state(false);
  let saved = $state(false);
  let saveError = $state<string | null>(null);

  /** Field messages show after the first Save and then follow the edits. */
  let attempted = $state(false);
  function findErrors(): FieldErrors {
    const e = validateTrainingAnchors({ ftp, lthr: thresholdHR, maxHr: maxHR, restingHr: restingHR });
    if (pace.trim() && !isValidPace(pace)) e.pace = 'Use minutes:seconds, like 5:00';
    return e;
  }
  const errors = $derived<FieldErrors>(attempted ? findErrors() : {});

  /** Form values as last loaded or saved; anything else is an unsaved change. */
  let cleanSig = $state('');
  function formSig(): string {
    return JSON.stringify([sport, units, timeFormat, hrZoneMethod, maxHR, restingHR, thresholdHR, ftp, pace.trim()]);
  }
  const unsaved = $derived(initialized && formSig() !== cleanSig);
  useUnsavedChanges(() => unsaved);

  const hrZoneMethodOptions: { value: string; label: string }[] = [
    { value: 'lthr', label: '5 zones from LTHR (Coggan)' },
    { value: 'hrr', label: '5 zones from HR reserve (Karvonen)' },
    { value: 'max_hr', label: '5 zones from max HR' }
  ];

  const sportOptions = [
    { value: 'triathlon', label: 'Triathlon' },
    { value: 'run', label: 'Run' },
    { value: 'bike', label: 'Bike' },
    { value: 'swim', label: 'Swim' },
    { value: 'row', label: 'Row' },
    { value: 'strength', label: 'Strength' },
    { value: 'mobility', label: 'Mobility' }
  ];

  onMount(async () => {
    try {
      await athleteStore.fetchAll();
      // The form starts from the database values, not a cached profile.
      await athleteStore.refreshProfile();
    } catch {
      // ignore
    }

    if (initialized) return;
    syncAnchorsFromProfile();
    const hm = (athleteStore.profile as { hr_zone_method?: string })?.hr_zone_method;
    if (hm === 'hrr' || hm === 'max_hr' || hm === 'lthr') {
      hrZoneMethod = hm;
    }
    sport = coerceSportFocus(String(athleteStore.profile?.sport_focus?.[0] || 'run'));
    units = normalizeUnits((athleteStore.profile as any)?.measurement_units);
    timeFormat = (athleteStore.profile as any)?.time_format || '12h';
    cleanSig = formSig();
    baseline = currentForm();
    initialized = true;
  });

  /** The form as last loaded or saved: what a save compares against. */
  let baseline = $state<TrainingSettingsForm | null>(null);
  function currentForm(): TrainingSettingsForm {
    return { sport, units, timeFormat, hrZoneMethod, maxHR, thresholdHR, ftp, pace, restingHR, restingMeasured };
  }

  /** Anchors as stored (a cleared max / threshold HR may come back as the app's estimate). */
  function syncAnchorsFromProfile() {
    const p = athleteStore.profile;
    maxHR = Number(p?.max_hr) > 0 ? Number(p?.max_hr) : null;
    thresholdHR = Number(p?.threshold_hr) > 0 ? Number(p?.threshold_hr) : null;
    ftp = Number(p?.ftp_watts) > 0 ? Number(p?.ftp_watts) : null;
    pace = p?.threshold_pace || '';
    syncRestingFromProfile();
  }


  /** Resting HR as stored, and whether it follows the wearable ('measured') or was entered. */
  let savedRestingHR = $state<number | null>(null);
  let restingMeasured = $state(false);
  let usingMeasured = $state(false);

  function syncRestingFromProfile() {
    const p = athleteStore.profile as { resting_hr?: unknown; resting_hr_source?: string } | null;
    savedRestingHR = typeof p?.resting_hr === 'number' ? p.resting_hr : null;
    restingHR = savedRestingHR;
    restingMeasured = p?.resting_hr_source === 'measured';
  }

  async function useMeasuredResting() {
    usingMeasured = true;
    saveError = null;
    try {
      await athleteStore.updateProfile({ resting_hr_source: 'measured' });
      await athleteStore.refreshProfile();
      const wasUnsaved = unsaved;
      syncRestingFromProfile();
      if (!wasUnsaved) cleanSig = formSig();
      if (baseline) baseline = { ...baseline, restingHR, restingMeasured };
    } catch (e) {
      saveError = readableDetail(errorMessage(e, SAVE_FALLBACK)) ?? SAVE_FALLBACK;
    } finally {
      usingMeasured = false;
    }
  }

  function setUnits(next: Units) {
    if (next === units) return;
    if (isValidPace(pace)) pace = convertPace(pace, units, next);
    units = next;
  }

  async function handleSave(e: Event) {
    e.preventDefault();
    saved = false;
    saveError = null;
    attempted = true;
    const found = findErrors();
    if (Object.keys(found).length) {
      document.getElementById(Object.keys(found)[0])?.focus();
      return;
    }
    // Only what changed; an emptied anchor is sent as null (see trainingSettingsPatch).
    const updates = baseline ? trainingSettingsPatch(baseline, currentForm()) : {};
    if (Object.keys(updates).length > 0) {
      saving = true;
      try {
        await athleteStore.updateProfile(updates);
      } catch (e) {
        saveError = readableDetail(errorMessage(e, SAVE_FALLBACK)) ?? SAVE_FALLBACK;
        return;
      } finally {
        saving = false;
      }
      syncAnchorsFromProfile();
    }
    cleanSig = formSig();
    baseline = currentForm();
    saved = true;
    window.setTimeout(() => {
      saved = false;
    }, 2500);
  }

  const anchorInput =
    'w-[88px] h-11 px-3 rounded-xl border border-border bg-bg0 text-right font-mono text-[16px] text-text0 outline-none focus:border-blue aria-[invalid=true]:border-red';
</script>

<svelte:head><title>Training settings · Astraphe AI</title></svelte:head>

<form onsubmit={handleSave} novalidate class="flex flex-col gap-4 pb-6">
  <SubpageHeader title="Training settings" />

  <div class="flex flex-col gap-2">
    <label for="sport" class="font-mono text-[11px] text-text2">Main sport</label>
    <SelectMenu
      id="sport"
      bind:value={sport}
      options={sportOptions}
      ariaLabel="Main sport"
      buttonClass="w-full h-14 px-4 pr-3 bg-bg2 border border-border rounded-[14px] text-base text-text0 outline-none focus:border-blue"
    />
  </div>

  <section aria-label="Performance anchors" class="bg-bg2 border border-border rounded-[24px] px-5 py-1 flex flex-col">
    {#each [
      { id: 'ftp', label: 'Cycling FTP', unit: 'W' },
      { id: 'lthr', label: 'Lactate threshold HR', unit: 'bpm' },
      { id: 'maxhr', label: 'Max HR', unit: 'bpm' },
      { id: 'restinghr', label: 'Resting HR', unit: 'bpm' },
      { id: 'pace', label: 'Threshold pace', unit: units === 'metric' ? '/km' : '/mi' }
    ] as row, i (row.id)}
      <div class="flex flex-wrap items-center gap-x-3 gap-y-1 py-2.5 {i ? 'border-t border-border' : ''}">
        <label for={row.id} class="flex-1 text-[15px]">{row.label}</label>
        {#if row.id === 'ftp'}
          <input id="ftp" type="number" inputmode="numeric" min="50" max="600" placeholder="—" aria-invalid={!!errors.ftp} aria-describedby={errors.ftp ? 'ftp-error' : undefined} bind:value={ftp} class={anchorInput} />
        {:else if row.id === 'lthr'}
          <input id="lthr" type="number" inputmode="numeric" min="100" max="220" step="1" placeholder="—" aria-invalid={!!errors.lthr} aria-describedby={errors.lthr ? 'lthr-error' : undefined} bind:value={thresholdHR} class={anchorInput} />
        {:else if row.id === 'maxhr'}
          <input id="maxhr" type="number" inputmode="numeric" min="120" max="230" placeholder="—" aria-invalid={!!errors.maxhr} aria-describedby={errors.maxhr ? 'maxhr-error' : undefined} bind:value={maxHR} class={anchorInput} />
        {:else if row.id === 'restinghr'}
          <input
            id="restinghr"
            type="number"
            inputmode="numeric"
            min="30"
            max="120"
            placeholder="—"
            aria-invalid={!!errors.restinghr}
            aria-describedby={errors.restinghr ? 'restinghr-error' : undefined}
            value={restingHR ?? ''}
            oninput={(e) => {
              const v = e.currentTarget.value;
              restingHR = v === '' ? null : Number(v);
            }}
            class={anchorInput}
          />
        {:else}
          <!-- The number pad has no colon: digits are formatted as m:ss while typing. -->
          <input
            id="pace"
            type="text"
            inputmode="numeric"
            autocomplete="off"
            placeholder="5:00"
            aria-invalid={!!errors.pace}
            aria-describedby={errors.pace ? 'pace-error' : undefined}
            value={pace}
            oninput={(e) => {
              pace = formatPaceInput(e.currentTarget.value);
              e.currentTarget.value = pace;
            }}
            class={anchorInput}
          />
        {/if}
        <span class="w-9 text-[13px] text-text2">{row.unit}</span>
        {#if errors[row.id]}<p id="{row.id}-error" class="m-0 w-full text-right text-[13px] text-red">{errors[row.id]}</p>{/if}
      </div>
    {/each}
  </section>
  <p class="m-0 -mt-1 px-1 text-xs leading-[1.45] text-text2">
    {#if restingMeasured && restingHR === savedRestingHR}
      Resting HR is automatic: the 42-day average from your wearable, updated as days sync. Type a value to use your own.
    {:else if restingMeasured}
      Saving makes this resting HR yours; it will stop following your wearable.
    {:else if savedRestingHR != null}
      Resting HR is set by you, so syncs leave it alone.
      <button
        type="button"
        onclick={useMeasuredResting}
        disabled={usingMeasured}
        class="p-0 border-0 bg-transparent text-blue text-xs font-medium cursor-pointer disabled:opacity-60"
      >{usingMeasured ? 'Switching…' : 'Use measured instead'}</button>
    {:else}
      Resting HR fills in from your wearable once a few days have synced.
    {/if}
  </p>
  <p class="m-0 -mt-2 px-1 text-xs leading-[1.45] text-text2">
    To clear a value, empty it and save. Max and threshold HR then go back to the app's estimate.
  </p>

  <div class="flex flex-col gap-2">
    <label for="hrzone-method" class="font-mono text-[11px] text-text2">Heart-rate zones</label>
    <SelectMenu
      id="hrzone-method"
      bind:value={hrZoneMethod}
      options={hrZoneMethodOptions}
      ariaLabel="Heart-rate zone calculation"
      buttonClass="w-full h-14 px-4 pr-3 bg-bg2 border border-border rounded-[14px] text-base text-text0 outline-none focus:border-blue"
    />
    <p class="m-0 text-xs leading-[1.45] text-text2">Karvonen needs max and resting HR. Coggan uses your lactate threshold HR.</p>
  </div>

  <div class="grid grid-cols-2 gap-3">
    <div class="flex flex-col gap-2">
      <span class="font-mono text-[11px] text-text2">Units</span>
      <div role="radiogroup" aria-label="Units" class="grid grid-cols-2 gap-0.5 p-1 rounded-[14px] bg-bg2 border border-border">
        {#each [['metric', 'Metric'], ['imperial', 'Imperial']] as [v, l] (v)}
          <button type="button" role="radio" aria-checked={units === v} class="h-10 rounded-[10px] border-0 text-[13px] font-medium cursor-pointer {units === v ? 'bg-bg3 text-text0' : 'bg-transparent text-text2'}" onclick={() => setUnits(v as Units)}>{l}</button>
        {/each}
      </div>
    </div>
    <div class="flex flex-col gap-2">
      <span class="font-mono text-[11px] text-text2">Time</span>
      <div role="radiogroup" aria-label="Time format" class="grid grid-cols-2 gap-0.5 p-1 rounded-[14px] bg-bg2 border border-border">
        {#each [['12h', '12h'], ['24h', '24h']] as [v, l] (v)}
          <button type="button" role="radio" aria-checked={timeFormat === v} class="h-10 rounded-[10px] border-0 text-[13px] font-medium cursor-pointer {timeFormat === v ? 'bg-bg3 text-text0' : 'bg-transparent text-text2'}" onclick={() => (timeFormat = v)}>{l}</button>
        {/each}
      </div>
    </div>
  </div>

  {#if saved}
    <p class="m-0 px-4 py-3 rounded-[14px] bg-teal-dim border border-teal/30 text-[13px] text-teal">Saved</p>
  {/if}
  {#if saveError}
    <p class="m-0 px-4 py-3 rounded-[14px] bg-red-dim border border-red/30 text-[13px] text-red">{saveError}</p>
  {/if}

  <button type="submit" disabled={saving} class="mt-2 h-14 rounded-[16px] border-0 bg-blue text-[#0B1420] text-base font-medium cursor-pointer disabled:opacity-50">
    {saving ? 'Saving…' : 'Save changes'}
  </button>
</form>
