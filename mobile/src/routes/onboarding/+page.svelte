<script lang="ts">
  import { errorMessage } from '$lib/apiError';
  import DatePicker from '$lib/components/DatePicker.svelte';
  import SelectMenu from '$lib/components/SelectMenu.svelte';
  import BrandMark from '$lib/components/ui/BrandMark.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import FormAlert from '$lib/components/ui/FormAlert.svelte';
  import HealthAiAcknowledgement from '$lib/components/onboarding/HealthAiAcknowledgement.svelte';
  import { athleteStore } from '$lib/stores/athleteStore.svelte';
  import { convertPace, isValidPace, normalizeUnits, kgToLbRoundedHalf, lbToKg, cmToFtIn, ftInToCm, formatPaceInput, type Units } from '$lib/utils/units';
  import { ageBand, isGender, latestToday, localToday, roundBody, validatePersonalInfo, validateTrainingAnchors, type FieldErrors, type Gender } from '$lib/utils/profileValidation';
  import { confirm } from '$lib/confirm';
  import { goto } from '$app/navigation';
  import { page } from '$app/state';
  import { onMount } from 'svelte';
  import { authStore } from '$lib/stores/authStore.svelte';
  import { consentStore } from '$lib/stores/consentStore.svelte';
  import { previousEntryPath } from '$lib/nav';

  let initialized = $state(false);
  let saving = $state(false);
  let saveError = $state<string | null>(null);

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
  let timeFormat = $state<'12h' | '24h'>('12h');

  // Start empty: "Finish setup" was enabled straight away with an invented birth date,
  // gender, 75 kg and 180 cm, which were then stored as the athlete's real data.
  let dob = $state('');
  /** Date of birth already on the profile (given at sign-up): shown, not asked again. */
  let dobOnFile = $state('');
  let gender = $state<'' | Gender>('');

  // canonical fields (what the backend expects); NaN = not entered (empty input)
  let weightKg = $state(NaN);
  let heightCm = $state(NaN);

  // imperial display fields (only used when units === 'imperial')
  let weightLb = $state(NaN);
  let heightFt = $state(NaN);
  let heightIn = $state(NaN);

  // Optional thresholds
  let maxHrRaw = $state(''); // bpm
  let ftpRaw = $state(''); // watts
  let pace = $state(''); // mm:ss

  const sportOptions = [
    { value: 'row', label: 'Row' },
    { value: 'bike', label: 'Bike' },
    { value: 'swim', label: 'Swim' },
    { value: 'run', label: 'Run' },
    { value: 'strength', label: 'Strength' },
    { value: 'mobility', label: 'Mobility' },
    { value: 'triathlon', label: 'Triathlon' }
  ];

  const genderOptions = [
    { value: '', label: 'Select…' },
    { value: 'male', label: 'Male' },
    { value: 'female', label: 'Female' },
    { value: 'unspecified', label: 'Prefer not to say' }
  ];

  // The setup form is shown in four steps; everything is still saved once, at the end.
  const STEPS = [
    {
      label: 'Preferences',
      title: 'How do you like your numbers?',
      subtitle: 'Units and time format for everything you see. You can change these later in Settings.'
    },
    {
      label: 'About you',
      title: 'A little about you',
      subtitle: 'Part of your athlete profile. You can change it later in Personal info.'
    },
    {
      label: 'Thresholds',
      title: 'Where are you starting from?',
      subtitle: "These set your zones. Skip any you don't know; you can add them later in Training settings."
    },
    {
      label: 'Body',
      title: 'Last, your body',
      subtitle: 'Weight and height for your profile. You can change them later in Personal info.'
    }
  ] as const;
  /**
   * The step lives in the URL (?step=1…4) so browser / phone Back goes to the previous step
   * and a reload stays on the current one. Typed answers are kept in sessionStorage until
   * setup is saved, so a reload doesn't lose them.
   */
  const step = $derived(
    Math.min(STEPS.length - 1, Math.max(0, (parseInt(page.url.searchParams.get('step') ?? '1', 10) || 1) - 1))
  );
  const stepHref = (i: number) => `/onboarding?step=${i + 1}`;
  const current = $derived(STEPS[step]);
  const isLastStep = $derived(step === STEPS.length - 1);

  function syncDisplayFromCanonical() {
    if (units !== 'imperial') return;
    weightLb = Number.isFinite(weightKg) && weightKg > 0 ? kgToLbRoundedHalf(weightKg) : NaN;
    if (Number.isFinite(heightCm) && heightCm > 0) {
      const { ft, inch } = cmToFtIn(heightCm);
      heightFt = ft;
      heightIn = inch;
    } else {
      heightFt = NaN;
      heightIn = NaN;
    }
  }

  function applyImperialToCanonical() {
    weightKg = lbToKg(weightLb);
    heightCm = ftInToCm(heightFt, heightIn);
  }

  function setUnits(next: Units) {
    if (next === units) return;

    if (units === 'imperial') {
      applyImperialToCanonical();
    }

    if (pace.trim()) {
      pace = convertPace(pace, units, next);
    }

    units = next;
    if (units === 'imperial') syncDisplayFromCanonical();
  }

  onMount(async () => {
    try {
      await athleteStore.fetchAll();
    } catch {
      // ignore
    }

    if (initialized) return;
    const p = athleteStore.profile;

    sport = coerceSportFocus(String(p?.sport_focus?.[0] || 'run'));
    units = normalizeUnits(p?.measurement_units);
    timeFormat = (p?.time_format === '24h' ? '24h' : '12h') as any;
    dob = p?.date_of_birth || '';
    dobOnFile = /^\d{4}-\d{2}-\d{2}$/.test(dob) ? dob : '';
    gender = isGender(p?.gender) ? p.gender : '';

    weightKg = Number(p?.weight_kg) > 0 ? Number(p?.weight_kg) : NaN;
    heightCm = Number(p?.height_cm) > 0 ? Number(p?.height_cm) : NaN;
    if (units === 'imperial') syncDisplayFromCanonical();

    // Optional thresholds (keep blank if missing to preserve "optional")
    maxHrRaw = p?.max_hr ? String(p.max_hr) : '';
    ftpRaw = p?.ftp_watts ? String(p.ftp_watts) : '';
    pace = p?.threshold_pace ? String(p.threshold_pace) : '';

    restoreDraft();
    initialized = true;
    // Don't open on a step whose earlier steps aren't filled in (e.g. a stale ?step=4).
    // A step number that isn't 1–4 (?step=99, ?step=x) shows the nearest step; put that in the URL too.
    const reachable = firstIncompleteStep();
    const target = Math.min(step, reachable);
    if (target !== step || page.url.searchParams.get('step') !== String(step + 1)) {
      void goto(stepHref(target), { replaceState: true, keepFocus: true, noScroll: true });
    }
  });

  const DRAFT_KEY = $derived(`astraphe:onboarding-draft:${authStore.user?.id ?? 'anon'}`);

  /**
   * The health & AI disclaimer must be acknowledged before setup. Kept for the session with
   * the draft, so a reload or Back doesn't ask again.
   */
  const ACK_KEY = $derived(`astraphe:health-ai-ack:${authStore.user?.id ?? 'anon'}`);
  function readHealthAck(key: string): boolean {
    try {
      return typeof sessionStorage !== 'undefined' && sessionStorage.getItem(key) === '1';
    } catch {
      return false; // storage blocked: ask on this visit
    }
  }
  // Read before the first render, so a reload doesn't flash the disclaimer over the form.
  let healthAck = $state(readHealthAck(`astraphe:health-ai-ack:${authStore.user?.id ?? 'anon'}`));
  $effect(() => {
    if (!healthAck && readHealthAck(ACK_KEY)) healthAck = true;
  });
  function acceptHealthAck() {
    healthAck = true;
    try {
      sessionStorage.setItem(ACK_KEY, '1');
    } catch {
      // storage blocked: the acknowledgement lasts for this page only
    }
  }

  function restoreDraft() {
    try {
      const raw = sessionStorage.getItem(DRAFT_KEY);
      if (!raw) return;
      const d = JSON.parse(raw) as Record<string, unknown>;
      const num = (v: unknown) => (typeof v === 'number' ? v : NaN);
      if (typeof d.sport === 'string') sport = d.sport;
      if (d.units === 'metric' || d.units === 'imperial') units = d.units;
      if (d.timeFormat === '12h' || d.timeFormat === '24h') timeFormat = d.timeFormat;
      if (typeof d.dob === 'string' && !dobOnFile) dob = d.dob;
      if (isGender(d.gender) || d.gender === '') gender = d.gender;
      weightKg = num(d.weightKg);
      heightCm = num(d.heightCm);
      weightLb = num(d.weightLb);
      heightFt = num(d.heightFt);
      heightIn = num(d.heightIn);
      if (typeof d.maxHrRaw === 'string') maxHrRaw = d.maxHrRaw;
      if (typeof d.ftpRaw === 'string') ftpRaw = d.ftpRaw;
      if (typeof d.pace === 'string') pace = d.pace;
    } catch {
      // a broken draft just means starting from the profile
    }
  }

  $effect(() => {
    if (!initialized) return;
    const n = (v: number) => (Number.isFinite(v) ? v : null);
    const draft = {
      sport, units, timeFormat, dob, gender,
      weightKg: n(Number(weightKg)), heightCm: n(Number(heightCm)), weightLb: n(Number(weightLb)),
      heightFt: n(Number(heightFt)), heightIn: n(Number(heightIn)),
      maxHrRaw: optionalNumericText(maxHrRaw), ftpRaw: optionalNumericText(ftpRaw), pace
    };
    try {
      sessionStorage.setItem(DRAFT_KEY, JSON.stringify(draft));
    } catch {
      // storage blocked: the draft just isn't kept
    }
  });

  function clearDraft() {
    try {
      sessionStorage.removeItem(DRAFT_KEY);
    } catch {
      // ignore
    }
  }

  const haveSport = $derived(!!sport?.trim());
  const haveUnits = $derived(units === 'metric' || units === 'imperial');
  const haveTime = $derived(timeFormat === '12h' || timeFormat === '24h');
  const haveAboutYou = $derived(/^\d{4}-\d{2}-\d{2}$/.test(dob) && isGender(gender));
  const haveBio = $derived.by(() => {
    const w = units === 'imperial' ? lbToKg(weightLb) : Number(weightKg);
    const h = units === 'imperial' ? ftInToCm(heightFt, heightIn) : Number(heightCm);
    return Number.isFinite(w) && w > 0 && Number.isFinite(h) && h > 0;
  });

  const canSubmit = $derived(haveSport && haveUnits && haveTime && haveAboutYou && haveBio && !saving);

  /** Whether the current step's required fields are filled (later steps can't be skipped to). */
  const stepComplete = $derived.by(() => {
    if (step === 0) return haveUnits && haveTime;
    if (step === 1) return haveAboutYou;
    if (step === 2) return haveSport;
    return canSubmit;
  });

  /** The first step whose required answers are missing (or the last step). */
  function firstIncompleteStep(): number {
    if (!(haveUnits && haveTime)) return 0;
    if (!haveAboutYou) return 1;
    if (!haveSport) return 2;
    return STEPS.length - 1;
  }

  /** Back: step back in history when that's where we came from, so Back and Forward stay in step. */
  function back() {
    saveError = null;
    if (step === 0) return;
    const prev = previousEntryPath();
    if (prev === stepHref(step - 1) || (step === 1 && prev === '/onboarding')) history.back();
    else void goto(stepHref(step - 1), { replaceState: true, keepFocus: true, noScroll: true });
  }

  /** Per-step checks, the same ranges as Personal info and Training settings. */
  function stepErrors(i: number): FieldErrors {
    if (i === 1) {
      const e = validatePersonalInfo({ units, dob, gender, required: { dob: true, gender: true } });
      return e.dob ? { dob: e.dob } : {};
    }
    if (i === 2) {
      const e = validateTrainingAnchors({ ftp: optionalNumericText(ftpRaw), maxHr: optionalNumericText(maxHrRaw) });
      if (pace.trim() && !isValidPace(pace)) e.pace = 'Use minutes:seconds, like 5:00';
      return e;
    }
    if (i === 3) {
      const e = validatePersonalInfo({ units, dob, heightCm, heightFt, heightIn, weightKg, weightLb, required: { height: true, weight: true } });
      const out: FieldErrors = {};
      if (e.height) out.height = e.height;
      if (e.weight) out.weight = e.weight;
      return out;
    }
    return {};
  }
  /** Messages show for a step once Continue was pressed on it, then follow the edits. */
  let attempted = $state<boolean[]>([false, false, false, false]);
  const errors = $derived<FieldErrors>(attempted[step] ? stepErrors(step) : {});
  function fieldId(k: string): string {
    if (k === 'height') return units === 'imperial' ? 'height-ft' : 'height-cm';
    if (k === 'weight') return units === 'imperial' ? 'weight-lb' : 'weight-kg';
    return k;
  }

  /** Optional numeric fields use `type="number"`; bind values may be number or empty, never call .trim() blindly. */
  function optionalNumericText(v: unknown): string {
    if (v == null || v === '') return '';
    return typeof v === 'string' ? v.trim() : String(v).trim();
  }

  /** Enter / Continue: advance a step, or save on the last one. */
  function handleFormSubmit(e: Event) {
    e.preventDefault();
    if (!stepComplete) return;
    attempted[step] = true;
    const found = stepErrors(step);
    if (Object.keys(found).length) {
      document.getElementById(fieldId(Object.keys(found)[0]))?.focus();
      return;
    }
    if (!isLastStep) {
      void goto(stepHref(step + 1), { keepFocus: true, noScroll: true });
      return;
    }
    // A restored draft can hold a bad answer on an earlier step: show it there.
    const bad = [1, 2].find((i) => Object.keys(stepErrors(i)).length > 0);
    if (bad != null) {
      attempted[bad] = true;
      void goto(stepHref(bad), { keepFocus: true, noScroll: true });
      return;
    }
    void handleSubmit();
  }

  async function handleSubmit() {
    saveError = null;
    // An under-minimum-age date closes the account on the server: make sure it isn't a
    // slip of the year picker first (neutral wording; the limit isn't shown).
    if (ageBand(dob, latestToday()) === 'under_minimum') {
      const ok = await confirm({
        title: 'Check your date of birth',
        message: `You entered ${dob}. Is that right?`,
        confirmText: "Yes, that's right",
        cancelText: 'Change it'
      });
      if (!ok) {
        void goto(stepHref(1), { keepFocus: true, noScroll: true });
        return;
      }
    }
    saving = true;
    try {
      const nextWeightKg = units === 'imperial' ? lbToKg(weightLb) : Number(weightKg);
      const nextHeightCm = units === 'imperial' ? ftInToCm(heightFt, heightIn) : Number(heightCm);

      const payload: Record<string, unknown> = {
        sport_focus: [String(sport).toLowerCase()],
        measurement_units: units,
        time_format: timeFormat,
        ...(dob !== dobOnFile ? { date_of_birth: dob } : {}),
        gender,
        ...roundBody(nextWeightKg, nextHeightCm)
      };

      const maxHrStr = optionalNumericText(maxHrRaw);
      const maxHr = Number(maxHrStr);
      if (maxHrStr && Number.isFinite(maxHr) && maxHr > 0) payload.max_hr = maxHr;

      const ftpStr = optionalNumericText(ftpRaw);
      const ftp = Number(ftpStr);
      if (ftpStr && Number.isFinite(ftp) && ftp > 0) payload.ftp_watts = ftp;

      const paceTrim = pace.trim();
      if (paceTrim) payload.threshold_pace = paceTrim;

      await athleteStore.updateProfile(payload);
      clearDraft();
      // A changed date of birth can change what needs agreeing to (13-17: a parent or
      // guardian's consent); the layout sends the user to /consent if so.
      await consentStore.refresh(authStore.user?.id ?? null);
      goto('/dashboard', { replaceState: true });
    } catch (e) {
      saveError = errorMessage(e, "Couldn't save your setup. Try again.");
    } finally {
      saving = false;
    }
  }

  /** "5 Feb 2005" from YYYY-MM-DD, without time-zone shifts. */
  function formatDobForDisplay(iso: string): string {
    const [y, m, d] = iso.split('-').map(Number);
    return new Date(Date.UTC(y, m - 1, d)).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' });
  }

  const errorClass = 'mt-2 mb-0 text-[13px] text-red';

  const fieldClass =
    'w-full h-14 px-5 bg-bg2 border border-border rounded-[18px] text-[16px] text-text0 outline-none focus:border-blue transition-colors placeholder:text-text2/70';
  const segBtn = (on: boolean) =>
    `h-12 rounded-[14px] text-[16px] font-medium border-none cursor-pointer transition-colors ${on ? 'bg-bg3 text-text0' : 'bg-transparent text-text2 hover:text-text1'}`;
</script>

{#snippet fieldError(key: string)}
  {#if errors[key]}<p id="{key}-error" role="alert" class={errorClass}>{errors[key]}</p>{/if}
{/snippet}

<svelte:head><title>Set up your profile · Astraphe AI</title></svelte:head>

<div
  class="min-h-full flex flex-col bg-bg0 px-6"
  style="padding-top: max(24px, env(safe-area-inset-top, 0px)); padding-bottom: max(24px, env(safe-area-inset-bottom, 0px));"
>
  {#if !healthAck}
  <div class="w-full max-w-md mx-auto flex-1 flex flex-col">
    <BrandMark size={40} wordmark class="mt-6 mb-3" />
    <HealthAiAcknowledgement onAccept={acceptHealthAck} />
  </div>
  {:else}
  <form onsubmit={handleFormSubmit} novalidate class="w-full max-w-md mx-auto flex-1 flex flex-col">
    <BrandMark size={40} wordmark class="mt-6 mb-8" />

    <div class="grid grid-cols-4 gap-2" aria-hidden="true">
      {#each STEPS as s, i (s.label)}
        <div class="h-1 rounded-full {i <= step ? 'bg-blue' : 'bg-border'}"></div>
      {/each}
    </div>
    <p class="font-mono text-[12px] text-text2 mt-4">
      Step {step + 1} of {STEPS.length} · {current.label}
    </p>

    <h1 class="font-display text-[44px] leading-[1.05] text-text0 mt-5 mb-3">{current.title}</h1>
    <p class="text-[17px] text-text1 leading-relaxed mb-8">{current.subtitle}</p>

    {#if step === 0}
      <div class="flex flex-col gap-6">
        <div>
          <span id="units-label" class="block text-[14px] text-text2 mb-2">Measurement units</span>
          <div role="group" aria-labelledby="units-label" class="grid grid-cols-2 gap-1 p-1.5 bg-bg2 border border-border rounded-[18px]">
            <button type="button" aria-pressed={units === 'metric'} class={segBtn(units === 'metric')} onclick={() => setUnits('metric')}>Metric</button>
            <button type="button" aria-pressed={units === 'imperial'} class={segBtn(units === 'imperial')} onclick={() => setUnits('imperial')}>Imperial</button>
          </div>
        </div>
        <div>
          <span id="timeformat-label" class="block text-[14px] text-text2 mb-2">Time format</span>
          <div role="group" aria-labelledby="timeformat-label" class="grid grid-cols-2 gap-1 p-1.5 bg-bg2 border border-border rounded-[18px]">
            <button type="button" aria-pressed={timeFormat === '12h'} class={segBtn(timeFormat === '12h')} onclick={() => (timeFormat = '12h')}>12-hour</button>
            <button type="button" aria-pressed={timeFormat === '24h'} class={segBtn(timeFormat === '24h')} onclick={() => (timeFormat = '24h')}>24-hour</button>
          </div>
        </div>
      </div>
    {:else if step === 1}
      <div class="flex flex-col gap-6">
        {#if dobOnFile}
          <div>
            <span class="block text-[14px] text-text2 mb-2">Date of birth</span>
            <p class="m-0 text-[16px] text-text0">{formatDobForDisplay(dobOnFile)}</p>
            <p class="mt-1 mb-0 text-[13px] text-text2">From sign-up. You can change it later in Personal info.</p>
          </div>
        {:else}
          <div>
            <label for="dob" class="block text-[14px] text-text2 mb-2">Date of birth</label>
            <DatePicker id="dob" bind:value={dob} ariaLabel="Date of birth" max={localToday()} buttonClass="{fieldClass} {errors.dob ? 'border-red' : ''}" placeholder="YYYY-MM-DD" />
            {@render fieldError('dob')}
          </div>
        {/if}
        <div>
          <label for="gender" class="block text-[14px] text-text2 mb-2">Gender</label>
          <SelectMenu id="gender" bind:value={gender} options={genderOptions} ariaLabel="Gender" buttonClass={fieldClass} />
        </div>
      </div>
    {:else if step === 2}
      <div class="flex flex-col gap-6">
        <div>
          <span id="sport-label" class="block text-[14px] text-text2 mb-2">Main sport</span>
          <div role="group" aria-labelledby="sport-label" class="grid grid-cols-4 gap-1 p-1.5 bg-bg2 border border-border rounded-[18px]">
            {#each sportOptions as opt (opt.value)}
              <button type="button" aria-pressed={sport === opt.value} class="{segBtn(sport === opt.value)} text-[14px]" onclick={() => (sport = opt.value)}>
                {opt.label}
              </button>
            {/each}
          </div>
        </div>

        <div class="grid grid-cols-2 gap-4">
          <div>
            <label for="ftp" class="block text-[14px] text-text2 mb-2">Cycling FTP (W)</label>
            <input id="ftp" type="number" inputmode="numeric" bind:value={ftpRaw} placeholder="e.g. 280" aria-invalid={!!errors.ftp} class="{fieldClass} font-mono aria-[invalid=true]:border-red" />
            {@render fieldError('ftp')}
          </div>
          <div>
            <label for="maxhr" class="block text-[14px] text-text2 mb-2">Max HR (bpm)</label>
            <input id="maxhr" type="number" inputmode="numeric" bind:value={maxHrRaw} placeholder="e.g. 190" aria-invalid={!!errors.maxhr} class="{fieldClass} font-mono aria-[invalid=true]:border-red" />
            {@render fieldError('maxhr')}
          </div>
        </div>

        <div>
          <label for="pace" class="block text-[14px] text-text2 mb-2">
            Threshold pace <span class="text-text2/80">· optional</span>
          </label>
          <!-- Number pad (no colon key): digits are formatted as m:ss while typing. -->
          <input
            id="pace"
            type="text"
            inputmode="numeric"
            autocomplete="off"
            value={pace}
            oninput={(e) => {
              pace = formatPaceInput(e.currentTarget.value);
              e.currentTarget.value = pace;
            }}
            placeholder={`mm:ss ${units === 'metric' ? '/km' : '/mi'}`}
            aria-invalid={!!errors.pace}
            class="{fieldClass} font-mono max-w-[calc(50%-0.5rem)]"
          />
          {@render fieldError('pace')}
        </div>
      </div>
    {:else}
      <div class="grid grid-cols-2 gap-4">
        <div>
          {#if units === 'imperial'}
            <label for="weight-lb" class="block text-[14px] text-text2 mb-2">Weight (lb)</label>
            <input id="weight-lb" type="number" step="0.1" inputmode="decimal" bind:value={weightLb} aria-invalid={!!errors.weight} class="{fieldClass} font-mono aria-[invalid=true]:border-red" />
          {:else}
            <label for="weight-kg" class="block text-[14px] text-text2 mb-2">Weight (kg)</label>
            <input id="weight-kg" type="number" step="0.1" inputmode="decimal" bind:value={weightKg} aria-invalid={!!errors.weight} class="{fieldClass} font-mono aria-[invalid=true]:border-red" />
          {/if}
          {@render fieldError('weight')}
        </div>
        <div>
          {#if units === 'imperial'}
            <label for="height-ft" class="block text-[14px] text-text2 mb-2">Height</label>
            <div class="flex gap-2">
              <input id="height-ft" type="number" step="1" min="0" inputmode="numeric" bind:value={heightFt} placeholder="ft" aria-label="Height, feet" aria-invalid={!!errors.height} class="{fieldClass} font-mono px-4 aria-[invalid=true]:border-red" />
              <input id="height-in" type="number" step="1" min="0" max="11" inputmode="numeric" bind:value={heightIn} placeholder="in" aria-label="Height, inches" aria-invalid={!!errors.height} class="{fieldClass} font-mono px-4 aria-[invalid=true]:border-red" />
            </div>
          {:else}
            <label for="height-cm" class="block text-[14px] text-text2 mb-2">Height (cm)</label>
            <input id="height-cm" type="number" step="0.1" inputmode="decimal" bind:value={heightCm} aria-invalid={!!errors.height} class="{fieldClass} font-mono aria-[invalid=true]:border-red" />
          {/if}
          {@render fieldError('height')}
        </div>
      </div>
    {/if}

    {#if saveError}
      <FormAlert class="mt-6">{saveError}</FormAlert>
    {/if}

    <div class="mt-auto pt-10 flex gap-3">
      {#if step > 0}
        <Button variant="secondary" full={false} class="w-[120px] shrink-0" onclick={back} disabled={saving}>Back</Button>
      {/if}
      <Button type="submit" full={false} class="flex-1" disabled={!stepComplete}>
        {#if isLastStep}{saving ? 'Saving…' : 'Finish setup'}{:else}Continue{/if}
      </Button>
    </div>
  </form>
  {/if}
</div>
