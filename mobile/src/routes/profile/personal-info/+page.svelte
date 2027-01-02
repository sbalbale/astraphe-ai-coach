<script lang="ts">
  const SAVE_FALLBACK = "Couldn't save your changes. Try again.";
  import { errorMessage, readableDetail } from '$lib/apiError';
  import SubpageHeader from '$lib/components/SubpageHeader.svelte';
  import DatePicker from '$lib/components/DatePicker.svelte';
  import { format, isValid, parseISO } from 'date-fns';
  import SelectMenu from '$lib/components/SelectMenu.svelte';
  import { authStore } from '$lib/stores/authStore.svelte';
  import { athleteStore } from '$lib/stores/athleteStore.svelte';
  import { normalizeUnits, kgToLbRoundedHalf, cmToFtIn, type Units } from '$lib/utils/units';
  import { latestWeightKg } from '$lib/utils/biometrics';
  import { onMount } from 'svelte';
  import { navTo } from '$lib/nav';
  import { useUnsavedChanges } from '$lib/unsavedChanges';
  import {
    isGender,
    localToday,
    personalInfoPatch,
    validatePersonalInfo,
    type FieldErrors,
    type Gender,
    type PersonalInfoForm,
    type RequiredProfileFields
  } from '$lib/utils/profileValidation';

  let units = $derived<Units>(normalizeUnits((athleteStore.profile as any)?.measurement_units));

  let name = $state('');
  const email = $derived(authStore.user?.email || '');
  /** Set while an email change waits for its confirmation links. */
  const pendingEmail = $derived((authStore.user as { new_email?: string } | null)?.new_email || '');
  // Empty until set: a made-up birth date / gender used to be saved with any edit
  // (age and gender feed HR estimates and TRIMP).
  let dob = $state('');
  // Short form ("1 Jan 1990"): DatePicker's "Mon 1 Jan 1990" was cut off in the half-width field.
  const dobLabel = $derived.by(() => {
    const d = /^\d{4}-\d{2}-\d{2}$/.test(dob) ? parseISO(dob) : null;
    return d && isValid(d) ? format(d, 'd MMM yyyy') : '';
  });
  let gender = $state<'' | Gender>('');

  // canonical fields (what the backend expects); NaN = unknown, shown as an empty field
  let weightKg = $state(NaN);
  let heightCm = $state(NaN);

  // imperial display fields (only used when units === 'imperial')
  let weightLb = $state(NaN);
  let heightFt = $state(NaN);
  let heightIn = $state(NaN);

  // The same weight the Me page shows: newest reading, else the profile value.
  const currentWeightKg = $derived(
    latestWeightKg(
      athleteStore.biometrics?.series,
      athleteStore.profile?.weight_kg,
      (athleteStore.profile as { latest_weight_kg?: unknown } | null)?.latest_weight_kg
    )
  );
  const currentHeightCm = $derived(Number(athleteStore.profile?.height_cm) > 0 ? Number(athleteStore.profile?.height_cm) : NaN);

  let dirty = $state(false);
  let lastSyncedSig = $state('');
  let initialized = $state(false);
  let saving = $state(false);
  let saved = $state(false);
  let saveError = $state<string | null>(null);
  /** Field messages show after the first Save and then follow the edits. */
  let attempted = $state(false);
  /** The form as last loaded or saved: what a save compares against. */
  let baseline = $state<PersonalInfoForm | null>(null);
  function currentForm(): PersonalInfoForm {
    return { name, dob, gender, units, weightKg, heightCm, weightLb, heightFt, heightIn };
  }
  /** A field that has a value can't be emptied (there's no "unknown" to go back to). */
  const required = $derived<RequiredProfileFields>({
    dob: !!baseline?.dob,
    gender: !!baseline?.gender,
    height: units === 'imperial' ? Number.isFinite(Number(baseline?.heightFt)) : Number.isFinite(Number(baseline?.heightCm)),
    weight: units === 'imperial' ? Number.isFinite(Number(baseline?.weightLb)) : Number.isFinite(Number(baseline?.weightKg))
  });
  function validate(): FieldErrors {
    return validatePersonalInfo({ name, units, dob, gender, heightCm, heightFt, heightIn, weightKg, weightLb, required });
  }
  const errors = $derived<FieldErrors>(attempted ? validate() : {});
  /** Form values as last loaded or saved; anything else is an unsaved change. */
  let cleanSig = $state('');
  function formSig(): string {
    return JSON.stringify([name, dob, gender, units, weightKg, heightCm, weightLb, heightFt, heightIn].map((v) =>
      typeof v === 'number' && !Number.isFinite(v) ? null : v
    ));
  }
  const unsaved = $derived(initialized && formSig() !== cleanSig);
  useUnsavedChanges(() => unsaved);

  const genderOptions = $derived([
    ...(baseline?.gender ? [] : [{ value: '', label: 'Not set' }]),
    { value: 'male', label: 'Male' },
    { value: 'female', label: 'Female' },
    { value: 'unspecified', label: 'Prefer not to say' }
  ]);

  function syncDisplayFromCanonical() {
    if (units === 'imperial') {
      weightLb = Number.isFinite(weightKg) ? kgToLbRoundedHalf(weightKg) : NaN;
      if (Number.isFinite(heightCm)) {
        const { ft, inch } = cmToFtIn(heightCm);
        heightFt = ft;
        heightIn = inch;
      } else {
        heightFt = NaN;
        heightIn = NaN;
      }
      return;
    }

    // metric: keep canonical values as the single source of truth
    weightKg = Number(weightKg);
    heightCm = Number(heightCm);
  }

  onMount(async () => {
    try {
      await athleteStore.fetchAll();
      // The form starts from the database values, not a cached profile.
      await athleteStore.refreshProfile();
    } catch {
      // ignore
    }

    if (initialized) return;
    name = athleteStore.profile?.display_name || authStore.user?.user_metadata?.full_name || '';
    dob = athleteStore.profile?.date_of_birth || '';
    const g = athleteStore.profile?.gender;
    gender = isGender(g) ? g : '';

    weightKg = currentWeightKg ?? NaN;
    heightCm = currentHeightCm;
    syncDisplayFromCanonical();

    lastSyncedSig = `${units}-${currentWeightKg ?? ''}-${currentHeightCm}`;
    cleanSig = formSig();
    baseline = currentForm();
    initialized = true;
  });

  $effect(() => {
    const sig = `${units}-${currentWeightKg ?? ''}-${currentHeightCm}`;
    if (dirty || unsaved || sig === lastSyncedSig) return;

    weightKg = currentWeightKg ?? NaN;
    heightCm = currentHeightCm;
    syncDisplayFromCanonical();
    lastSyncedSig = sig;
    // A scale sync while the form is untouched isn't an edit.
    cleanSig = formSig();
    baseline = currentForm();
  });


  async function handleSave(e: Event) {
    e.preventDefault();
    saved = false;
    saveError = null;
    attempted = true;
    const found = validate();
    if (Object.keys(found).length) {
      const k = Object.keys(found)[0];
      (document.getElementById(`pi-${k}`) ?? document.getElementById(k))?.focus();
      return;
    }

    // Only what changed: weight and height used to go with every save, and each one
    // recorded a new weigh-in.
    const payload = baseline ? personalInfoPatch(baseline, currentForm()) : {};
    if (Object.keys(payload).length === 0) {
      dirty = false;
      cleanSig = formSig();
      saved = true;
      window.setTimeout(() => (saved = false), 2500);
      return;
    }
    saving = true;
    try {
      await athleteStore.updateProfile(payload);
    } catch (e) {
      saveError = readableDetail(errorMessage(e, SAVE_FALLBACK)) ?? SAVE_FALLBACK;
      return;
    } finally {
      saving = false;
    }
    dirty = false;
    cleanSig = formSig();
    baseline = currentForm();
    saved = true;
    // Auto-hide after a short moment so it doesn't stick forever.
    window.setTimeout(() => {
      saved = false;
    }, 2500);
  }

  const field =
    'w-full h-14 px-4 bg-bg2 border border-border rounded-[14px] text-base text-text0 outline-none focus:border-blue disabled:opacity-100 aria-[invalid=true]:border-red';
</script>

{#snippet fieldError(key: string)}
  {#if errors[key]}<p id="pi-{key}-error" class="m-0 text-[13px] text-red">{errors[key]}</p>{/if}
{/snippet}

<svelte:head><title>Personal info · Astraphe AI</title></svelte:head>

<form onsubmit={handleSave} novalidate class="flex flex-col gap-4 pb-6">
  <SubpageHeader title="Personal info" />

  <div class="flex flex-col gap-1.5">
    <label for="pi-name" class="text-[13px] text-text2">Full name</label>
    <input id="pi-name" type="text" autocomplete="name" autocapitalize="words" enterkeyhint="next" maxlength="80" bind:value={name} aria-invalid={!!errors.name} aria-describedby={errors.name ? 'pi-name-error' : undefined} class={field} />
    {@render fieldError('name')}
  </div>
  <div class="flex flex-col gap-1.5">
    <span class="text-[13px] text-text2">Email</span>
    <div class="min-h-14 px-4 py-2 bg-bg2 border border-border rounded-[14px] flex items-center gap-3">
      <span class="flex-1 min-w-0 truncate text-base text-text1" data-testid="account-email">{email}</span>
      <button type="button" class="shrink-0 h-10 border-0 bg-transparent p-0 text-[14px] font-medium text-blue cursor-pointer" onclick={() => navTo('/profile/email')}>Change email</button>
    </div>
    {#if pendingEmail}
      <p class="m-0 text-[13px] leading-[1.45] text-text2">Waiting for confirmation of {pendingEmail}. Open the links sent to both addresses to finish.</p>
    {/if}
  </div>
  <div class="grid grid-cols-2 gap-3">
    <div class="flex flex-col gap-1.5">
      <label for="dob" class="text-[13px] text-text2">Date of birth</label>
      <DatePicker
        id="dob"
        bind:value={dob}
        ariaLabel="Date of birth"
        label={dobLabel}
        max={localToday()}
        placeholder="YYYY-MM-DD"
        buttonClass="w-full h-14 px-4 pr-3 bg-bg2 border {errors.dob ? 'border-red' : 'border-border'} rounded-[14px] text-base text-text0 outline-none focus:border-blue"
      />
      {@render fieldError('dob')}
    </div>
    <div class="flex flex-col gap-1.5">
      <label for="gender" class="text-[13px] text-text2">Gender</label>
      <SelectMenu
        id="gender"
        bind:value={gender}
        options={genderOptions}
        ariaLabel="Gender"
        buttonClass="w-full h-14 px-4 pr-3 bg-bg2 border {errors.gender ? 'border-red' : 'border-border'} rounded-[14px] text-base text-text0 outline-none focus:border-blue"
      />
      {@render fieldError('gender')}
    </div>
  </div>

  <span class="mt-1 font-mono text-[11px] text-text2">Biometrics</span>
  <div class="grid grid-cols-2 gap-3">
    <div class="flex flex-col gap-1.5">
      {#if units === 'imperial'}
        <label for="pi-height" class="text-[13px] text-text2">Height (ft / in)</label>
        <div class="grid grid-cols-2 gap-2">
          <input id="pi-height" type="number" inputmode="numeric" step="1" min="3" max="8" aria-invalid={!!errors.height} placeholder="ft" bind:value={heightFt} oninput={() => (dirty = true)} class="{field} font-mono" />
          <input id="height-in" type="number" inputmode="numeric" step="1" min="0" max="11" aria-invalid={!!errors.height} placeholder="in" aria-label="Height inches" bind:value={heightIn} oninput={() => (dirty = true)} class="{field} font-mono" />
        </div>
      {:else}
        <label for="pi-height" class="text-[13px] text-text2">Height (cm)</label>
        <input id="pi-height" type="number" inputmode="decimal" step="0.1" min="100" max="250" aria-invalid={!!errors.height} bind:value={heightCm} oninput={() => (dirty = true)} class="{field} font-mono" />
      {/if}
      {@render fieldError('height')}
    </div>
    <div class="flex flex-col gap-1.5">
      {#if units === 'imperial'}
        <label for="pi-weight" class="text-[13px] text-text2">Weight (lb)</label>
        <input id="pi-weight" type="number" inputmode="decimal" step="0.1" min="66" max="660" aria-invalid={!!errors.weight} bind:value={weightLb} oninput={() => (dirty = true)} class="{field} font-mono" />
      {:else}
        <label for="pi-weight" class="text-[13px] text-text2">Weight (kg)</label>
        <input id="pi-weight" type="number" inputmode="decimal" step="0.1" min="30" max="300" aria-invalid={!!errors.weight} bind:value={weightKg} oninput={() => (dirty = true)} class="{field} font-mono" />
      {/if}
      {@render fieldError('weight')}
    </div>
  </div>
  <p class="m-0 text-xs leading-[1.45] text-text2">Weight updates automatically when a connected scale syncs.</p>

  {#if saved}
    <p class="m-0 px-4 py-3 rounded-[14px] bg-teal-dim border border-teal/30 text-[13px] text-teal">Saved</p>
  {/if}
  {#if saveError}
    <p class="m-0 px-4 py-3 rounded-[14px] bg-red-dim border border-red/30 text-[13px] text-red">{saveError}</p>
  {/if}

  <button type="submit" disabled={saving} class="mt-4 h-14 rounded-[16px] border-0 bg-blue text-[#0B1420] text-base font-medium cursor-pointer disabled:opacity-50">
    {saving ? 'Saving…' : 'Save'}
  </button>
</form>
