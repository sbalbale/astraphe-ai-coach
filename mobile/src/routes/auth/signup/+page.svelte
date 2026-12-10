<script lang="ts">
  /**
   * Sign up, then "Check your email" (?step=verify) for the 6-digit code. The pending
   * address and when the last code went out are kept in sessionStorage, so a reload or the
   * phone dropping the tab comes back to the code step, and Back returns to the form.
   * Sign-in sends unconfirmed accounts here too ("Send a new code").
   */
  import { onMount } from 'svelte';
  import { MIN_PASSWORD_LENGTH } from '$lib/utils/passwordStrength';
  import { supabase } from '$lib/supabase';
  import { markAuthEmailRequested } from '$lib/authLinkGuard';
  import { authStore } from '$lib/stores/authStore.svelte';
  import { authRedirectUrl } from '$lib/utils/redirectUrl';
  import { completeAuthSession } from '$lib/utils/completeAuthSession';
  import {
    authErrorMessage,
    clearPendingSignup,
    isAlreadyRegistered,
    looksLikeEmail,
    newPasswordProblem,
    readPendingSignup,
    resendWaitSeconds,
    retryAfterSeconds,
    RESEND_COOLDOWN_S,
    savePendingSignup
  } from '$lib/utils/accountAuth';
  import { backTo } from '$lib/nav';
  import { goto } from '$app/navigation';
  import { page } from '$app/state';
  import OtpCodeInput from '$lib/components/OtpCodeInput.svelte';
  import AuthShell from '$lib/components/ui/AuthShell.svelte';
  import TextField from '$lib/components/ui/TextField.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import FormAlert from '$lib/components/ui/FormAlert.svelte';
  import UiIcon from '$lib/components/ui/UiIcon.svelte';
  import PasswordStrengthMeter from '$lib/components/ui/PasswordStrengthMeter.svelte';

  const VERIFY_HREF = '/auth/signup?step=verify';

  let name = $state('');
  let email = $state('');
  let password = $state('');
  let loading = $state(false);
  let errorMsg = $state('');
  /** The address already has an account: offer sign-in and reset instead of a bare error. */
  let duplicate = $state(false);
  let fieldErrors = $state<{ name?: string; email?: string; password?: string }>({});

  /** The address waiting for its code (from this tab's sessionStorage). */
  let pendingEmail = $state('');
  let sentAt = $state(0);
  let now = $state(Date.now());

  let code = $state('');
  let verifying = $state(false);
  let verifyError = $state('');
  let resendMsg = $state('');
  let resending = $state(false);

  const step = $derived(page.url.searchParams.get('step') === 'verify' && pendingEmail ? 'verify' : 'form');
  const wait = $derived(resendWaitSeconds(sentAt, now));

  onMount(() => {
    const pending = readPendingSignup();
    if (pending) {
      pendingEmail = pending.email;
      sentAt = pending.sentAt;
      if (!email) email = pending.email;
      if (!name && pending.name) name = pending.name;
    }
    const s = page.url.searchParams.get('step');
    // Only ?step=verify means anything, and only with an address waiting for a code.
    if (s != null && !(s === 'verify' && pending)) void goto('/auth/signup', { replaceState: true, keepFocus: true, noScroll: true });

    const tick = setInterval(() => (now = Date.now()), 1000);
    return () => clearInterval(tick);
  });

  function validate(): boolean {
    const found: typeof fieldErrors = {};
    if (!name.trim()) found.name = 'Enter your name';
    if (!looksLikeEmail(email)) found.email = "That email address doesn't look right";
    const pw = newPasswordProblem(password);
    if (pw) found.password = pw;
    fieldErrors = found;
    const first = Object.keys(found)[0];
    if (first) document.getElementById(first)?.focus();
    return !first;
  }

  async function handleSignUp(e: Event) {
    e.preventDefault();
    errorMsg = '';
    duplicate = false;
    if (!validate()) return;
    loading = true;

    const address = email.trim();
    markAuthEmailRequested(address);
    const { data, error } = await supabase.auth.signUp({
      email: address,
      password,
      options: {
        data: { full_name: name.trim() },
        emailRedirectTo: authRedirectUrl('callback'),
      }
    });

    if (error) {
      loading = false;
      if (isAlreadyRegistered(error)) duplicate = true;
      else errorMsg = authErrorMessage(error, "Couldn't create your account. Try again.");
      return;
    }

    // With confirmations on, GoTrue answers a sign-up for a confirmed address with a user
    // that has no identities (and sends nothing) instead of an error.
    if (data.user && Array.isArray(data.user.identities) && data.user.identities.length === 0) {
      loading = false;
      duplicate = true;
      return;
    }

    if (data.session) {
      clearPendingSignup();
      authStore.applySession(data.session);
      await goto('/onboarding', { replaceState: true });
      return;
    }

    // Email confirmation required: Supabase sent the code and the link.
    pendingEmail = address;
    sentAt = Date.now();
    savePendingSignup({ email: address, name: name.trim(), sentAt });
    code = '';
    verifyError = '';
    resendMsg = '';
    loading = false;
    await goto(VERIFY_HREF, { keepFocus: true, noScroll: true });
  }

  async function handleVerifyCode(e: Event) {
    e.preventDefault();
    if (code.length !== 6) return;
    verifying = true;
    verifyError = '';

    const { data, error } = await supabase.auth.verifyOtp({
      email: pendingEmail,
      token: code,
      type: 'signup',
    });

    if (error) {
      verifyError = authErrorMessage(error, "Couldn't check that code. Try again.");
      verifying = false;
      return;
    }

    if (data.session) {
      clearPendingSignup();
      await completeAuthSession(data.session);
    } else {
      verifying = false;
    }
  }

  async function handleResend() {
    if (wait > 0 || resending) return;
    resending = true;
    resendMsg = '';
    verifyError = '';

    markAuthEmailRequested(pendingEmail);
    const { error } = await supabase.auth.resend({
      type: 'signup',
      email: pendingEmail,
      options: { emailRedirectTo: authRedirectUrl('callback') }
    });

    resending = false;
    if (error) {
      const after = retryAfterSeconds(error);
      // The server's own cooldown: show it on the countdown rather than as an error.
      if (after != null) sentAt = Date.now() - (RESEND_COOLDOWN_S - after) * 1000;
      else verifyError = authErrorMessage(error, "Couldn't send a new code. Try again.");
    } else {
      sentAt = Date.now();
      resendMsg = `We sent a new code to ${pendingEmail}`;
    }
    savePendingSignup({ email: pendingEmail, name: name.trim(), sentAt });
  }

  function backToForm() {
    verifyError = '';
    resendMsg = '';
    backTo('/auth/signup');
  }
</script>

<svelte:head><title>{step === 'verify' ? 'Check your email' : 'Create account'} · Astraphe</title></svelte:head>

{#if step === 'form'}
  <AuthShell brand title="Create your account" subtitle="Astraphe builds your training plan and a daily readiness score from your heart rate and sleep.">
    {#if duplicate}
      <FormAlert class="mb-6">
        An account with this email already exists.
        <a href="/auth/signin" class="text-text0 font-medium underline">Sign in</a> or
        <a href="/auth/forgot-password" class="text-text0 font-medium underline">reset your password</a>.
      </FormAlert>
    {:else if errorMsg}
      <FormAlert class="mb-6">{errorMsg}</FormAlert>
    {/if}

    <form onsubmit={handleSignUp} novalidate class="flex flex-col gap-6">
      <div class="flex flex-col gap-2">
        <TextField
          id="name"
          label="Full name"
          type="text"
          autocomplete="name"
          bind:value={name}
          maxlength={80}
          aria-invalid={!!fieldErrors.name}
          aria-describedby={fieldErrors.name ? 'name-error' : undefined}
          placeholder="Your name"
        />
        {#if fieldErrors.name}<p id="name-error" role="alert" class="m-0 text-[13px] text-red">{fieldErrors.name}</p>{/if}
      </div>

      <div class="flex flex-col gap-2">
        <TextField
          id="email"
          label="Email"
          type="email"
          autocomplete="email"
          bind:value={email}
          aria-invalid={!!fieldErrors.email}
          aria-describedby={fieldErrors.email ? 'email-error' : undefined}
          placeholder="athlete@example.com"
        />
        {#if fieldErrors.email}<p id="email-error" role="alert" class="m-0 text-[13px] text-red">{fieldErrors.email}</p>{/if}
      </div>

      <div class="flex flex-col gap-2">
        <TextField
          id="password"
          label="Password"
          type="password"
          autocomplete="new-password"
          bind:value={password}
          aria-invalid={!!fieldErrors.password}
          aria-describedby="password-strength{fieldErrors.password ? ' password-error' : ''}"
          placeholder={`At least ${MIN_PASSWORD_LENGTH} characters`}
        />
        <PasswordStrengthMeter id="password-strength" {password} minLength={MIN_PASSWORD_LENGTH} />
        {#if fieldErrors.password}<p id="password-error" role="alert" class="m-0 text-[13px] text-red">{fieldErrors.password}</p>{/if}
      </div>

      <Button type="submit" disabled={loading} class="mt-2">
        {loading ? 'Creating account…' : 'Create account'}
      </Button>
    </form>

    {#snippet footer()}
      <p class="text-[16px] text-text2">
        Already training with us? <a href="/auth/signin" class="text-text0 font-medium no-underline hover:text-blue">Sign in</a>
      </p>
    {/snippet}
  </AuthShell>
{:else}
  <AuthShell onBack={backToForm} backLabel="Back">
    <div class="w-14 h-14 rounded-2xl bg-blue-dim border border-blue/20 text-blue flex items-center justify-center mb-8">
      <UiIcon name="mail" size={24} />
    </div>
    <h1 class="font-display text-[44px] leading-[1.05] text-text0 mb-3">Check your email</h1>
    <p class="text-[17px] text-text1 leading-relaxed mb-8">
      We sent a 6-digit code and a confirmation link to <span class="text-text0" data-testid="pending-email">{pendingEmail}</span>. Enter the code below to verify your account.
    </p>

    {#if verifyError}
      <FormAlert class="mb-6">{verifyError}</FormAlert>
    {/if}

    {#if resendMsg}
      <FormAlert tone="success" class="mb-6">{resendMsg}</FormAlert>
    {/if}

    <form onsubmit={handleVerifyCode} class="flex flex-col gap-6">
      <div>
        <label for="otp-code" class="sr-only">Verification code</label>
        <OtpCodeInput bind:value={code} disabled={verifying} />
      </div>

      <Button type="submit" disabled={verifying || code.length !== 6}>
        {verifying ? 'Verifying…' : 'Verify'}
      </Button>
    </form>

    <p class="text-center text-[16px] text-text2 mt-8">
      Didn't get it?
      <button
        type="button"
        onclick={handleResend}
        disabled={resending || wait > 0}
        class="ml-1 bg-transparent border-none p-0 text-text0 font-medium cursor-pointer hover:text-blue disabled:text-text2 disabled:cursor-not-allowed"
      >
        {resending ? 'Sending…' : wait > 0 ? `Send a new code in ${wait}s` : 'Send a new code'}
      </button>
    </p>
  </AuthShell>
{/if}
