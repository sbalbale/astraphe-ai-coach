<script lang="ts">
  /**
   * The blocking consent screen. The layout sends a signed-in user here while
   * consentStore.status.blocking isn't empty: a new account finishing signup (the answers
   * given on the signup form are sent from here automatically), or an existing account
   * that hasn't agreed to the current Terms / permissions yet. A date of birth is asked
   * when the profile has none.
   */
  import { onMount } from 'svelte';
  import { goto } from '$app/navigation';
  import { page } from '$app/state';
  import { ApiError, errorMessage } from '$lib/apiError';
  import { grantConsents, type ConsentSource } from '$lib/api/consents';
  import {
    CONSENT_FIELD_IDS,
    CONSENT_TEXT,
    EMPTY_CHECKS,
    clearPendingConsent,
    consentFormProblems,
    kindsFromChecks,
    readPendingConsent,
    type ConsentChecks,
    type ConsentFormErrors,
    type ConsentKind
  } from '$lib/consent';
  import { consentStore } from '$lib/stores/consentStore.svelte';
  import { authStore } from '$lib/stores/authStore.svelte';
  import { athleteStore } from '$lib/stores/athleteStore.svelte';
  import { isProfileComplete } from '$lib/utils/profile';
  import { ageBand, latestToday, localToday } from '$lib/utils/profileValidation';
  import { safeRedirectPath } from '$lib/utils/safeRedirect';
  import AuthShell from '$lib/components/ui/AuthShell.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import FormAlert from '$lib/components/ui/FormAlert.svelte';
  import DatePicker from '$lib/components/DatePicker.svelte';
  import ConsentFields from '$lib/components/ConsentFields.svelte';
  import { navTo } from '$lib/nav';

  let dob = $state('');
  let checks = $state<ConsentChecks>({ ...EMPTY_CHECKS });
  let errors = $state<ConsentFormErrors>({});
  let saving = $state(false);
  let autoSubmitting = $state(false);
  let errorMsg = $state('');

  const status = $derived(consentStore.status);
  const blocking = $derived(status?.blocking ?? status?.missing ?? []);
  const askDob = $derived(blocking.includes('date_of_birth'));
  const band = $derived(askDob ? (dob ? ageBand(dob, latestToday()) : null) : (status?.age_band ?? null));
  /** Agreed before, to an older version: say what changed rather than "welcome". */
  const updated = $derived(!!status?.granted?.some((g) => !g.current));
  const show = $derived({
    termsPrivacy: blocking.includes('terms') || blocking.includes('privacy'),
    healthData: blocking.includes('health_data'),
    aiProcessing: blocking.includes('ai_processing'),
    usResident: blocking.includes('us_resident'),
    parental: band === 'minor' && (blocking.includes('parental_consent') || askDob)
  });

  function nextPath(): string {
    const fallback = isProfileComplete(athleteStore.profile) ? '/dashboard' : '/onboarding';
    const next = safeRedirectPath(page.url.searchParams.get('next'), page.url.origin, fallback);
    return next.startsWith('/consent') ? fallback : next;
  }

  async function submit(kinds: ConsentKind[], source: ConsentSource, dateOfBirth?: string) {
    saving = true;
    errorMsg = '';
    try {
      const res = await grantConsents({ kinds, source, dateOfBirth });
      consentStore.set(res);
      clearPendingConsent();
      if (!(res.blocking ?? res.missing).length) {
        await goto(nextPath(), { replaceState: true });
        return true;
      }
    } catch (e) {
      if (e instanceof ApiError && e.code === 'not_eligible') {
        // fetchWithRetry has already told the layout, which signs out and shows the
        // not-eligible screen.
        clearPendingConsent();
        return false;
      }
      errorMsg = errorMessage(e, "Couldn't save. Try again.");
    } finally {
      saving = false;
    }
    return false;
  }

  onMount(async () => {
    await consentStore.refresh(authStore.user?.id ?? null);
    const s = consentStore.status;
    if (s && !(s.blocking ?? s.missing).length) {
      await goto(nextPath(), { replaceState: true });
      return;
    }
    // Answers from the signup form on this device: send them without asking twice.
    const pending = readPendingConsent(authStore.user?.email);
    if (pending) {
      autoSubmitting = true;
      const ok = await submit(pending.kinds, 'signup', pending.dob);
      autoSubmitting = false;
      if (!ok) {
        dob = pending.dob;
        clearPendingConsent();
      }
    }
  });

  async function onSubmit(e: Event) {
    e.preventDefault();
    const found = consentFormProblems({ dob, checks, needed: blocking, askDob });
    if (found.ineligible) {
      // Send it: the server deletes the account; the generic screen follows.
      await submit(['terms'], 'reconsent', dob);
      return;
    }
    errors = found.errors;
    const first = Object.keys(found.errors)[0];
    if (first) {
      document.getElementById(CONSENT_FIELD_IDS[first as keyof ConsentFormErrors])?.focus();
      return;
    }
    const kinds = kindsFromChecks(checks, found.band ?? band);
    await submit(kinds, updated ? 'reconsent' : 'signup', askDob ? dob : undefined);
  }

  async function signOut() {
    await authStore.signOut();
    await goto('/auth/signin', { replaceState: true });
  }

  const fieldClass =
    'w-full h-14 px-5 bg-bg2 border border-border rounded-[18px] text-[16px] text-text0 outline-none focus:border-blue transition-colors placeholder:text-text2/70';
</script>

<svelte:head><title>Before you start · Astraphe AI</title></svelte:head>

<AuthShell
  brand
  title={updated ? "We've updated our terms" : 'Before you start'}
  subtitle={updated
    ? 'Please review and agree to continue using Astraphe AI.'
    : 'A few things we need you to agree to before Astraphe AI can coach you.'}
>
  {#if !status && !consentStore.failed}
    <p class="text-text2 text-[15px]">Loading…</p>
  {:else if autoSubmitting}
    <p class="text-text2 text-[15px]">Saving your choices…</p>
  {:else}
    {#if errorMsg}<FormAlert class="mb-6">{errorMsg}</FormAlert>{/if}
    {#if consentStore.failed && !status}
      <FormAlert class="mb-6">Couldn't load your settings. Check your connection and try again.</FormAlert>
    {/if}

    <form onsubmit={onSubmit} novalidate class="flex flex-col gap-6">
      {#if askDob}
        <div>
          <label for="dob" class="block text-[14px] text-text2 mb-2">Date of birth</label>
          <DatePicker id="dob" bind:value={dob} ariaLabel="Date of birth" max={localToday()} buttonClass="{fieldClass} {errors.dob ? 'border-red' : ''}" placeholder="YYYY-MM-DD" />
          {#if errors.dob}<p id="dob-error" role="alert" class="mt-2 mb-0 text-[13px] text-red">{errors.dob}</p>{/if}
        </div>
      {/if}

      <ConsentFields bind:checks {errors} {show} disabled={saving} />

      <p class="m-0 text-[13px] leading-[1.5] text-text2">{CONSENT_TEXT.medicalDisclaimer}</p>

      <Button type="submit" disabled={saving}>{saving ? 'Saving…' : 'Agree and continue'}</Button>
    </form>
  {/if}

  {#snippet footer()}
    <p class="text-[15px] text-text2 flex flex-wrap gap-x-4 gap-y-2">
      <button type="button" class="bg-transparent border-none min-h-11 p-0 text-text0 font-medium cursor-pointer" onclick={signOut}>Sign out</button>
      <button type="button" class="bg-transparent border-none min-h-11 p-0 text-red font-medium cursor-pointer" onclick={() => navTo('/profile/delete-account')}>Delete my account</button>
    </p>
  {/snippet}
</AuthShell>
