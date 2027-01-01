<script lang="ts">
  /**
   * Delete account (Profile → Privacy → Delete account). Typing DELETE enables the button;
   * the account also proves it's them right before deleting, with the current password or,
   * for accounts with no password (invite, magic link, other providers) or a forgotten one,
   * a 6-digit code emailed to them. Either one signs in again, so the delete request
   * carries a fresh session: DELETE /v1/athlete refuses sessions that signed in more than
   * a few minutes ago or were signed out (401, see ./reauth.ts).
   * (The client can't tell whether an email account has a password: see hasPassword.)
   * DELETE /v1/athlete removes the auth user, every table row (cascade), uploaded files,
   * caches and the marketing-list contact, and tells the providers to drop our access where
   * they support it (WHOOP, Strava, and any provider the backend's deregistration hooks cover). Whatever a third party
   * can't do right then is retried later, so the wording below says "disconnect", not
   * "revoked". On success the app goes to /auth/account-deleted, which signs this device out.
   * On failure the account stays signed in and the error shows here.
   */
  import { onMount } from 'svelte';
  import { goto } from '$app/navigation';
  import SubpageHeader from '$lib/components/SubpageHeader.svelte';
  import TextField from '$lib/components/ui/TextField.svelte';
  import FormAlert from '$lib/components/ui/FormAlert.svelte';
  import Spinner from '$lib/components/ui/Spinner.svelte';
  import OtpCodeInput from '$lib/components/OtpCodeInput.svelte';
  import { supabase } from '$lib/supabase';
  import { authStore } from '$lib/stores/authStore.svelte';
  import { athleteStore } from '$lib/stores/athleteStore.svelte';
  import { errorMessage } from '$lib/apiError';
  import { authRedirectUrl } from '$lib/utils/redirectUrl';
  import { authErrorMessage, hasPassword, isWrongPassword, resendWaitSeconds, retryAfterSeconds, RESEND_COOLDOWN_S } from '$lib/utils/accountAuth';
  import { initialProof, isReauthRequired } from './reauth';
  import { WHAT_GOES } from './whatGoes';
  import { APPLE_CANCEL_PATH, APPLE_MANAGE_URL } from '$lib/utils/appleBilling';

  const CONFIRM_WORD = 'DELETE';

  const email = $derived(authStore.user?.email ?? '');
  /** How this account can confirm: 'password' (or a code instead), 'code' only, or 'none' (no email). */
  const proofKind = $derived(initialProof(hasPassword(authStore.user), email));
  /** A password account chose "Email me a code instead". */
  let useCode = $state(false);
  const proof = $derived(proofKind === 'password' && !useCode ? 'password' : proofKind === 'none' ? 'none' : 'code');

  let typed = $state('');
  let password = $state('');
  let code = $state('');
  let deleting = $state(false);
  let error = $state('');
  let passwordError = $state('');
  let codeError = $state('');
  let codeMsg = $state('');
  let sendingCode = $state(false);
  let codeSentAt = $state(0);
  let now = $state(Date.now());
  const wait = $derived(resendWaitSeconds(codeSentAt, now));

  onMount(() => {
    const tick = setInterval(() => (now = Date.now()), 1000);
    return () => clearInterval(tick);
  });

  const proved = $derived(proof === 'none' || (proof === 'password' ? password.length > 0 : code.length === 6));
  const ready = $derived(typed.trim() === CONFIRM_WORD && proved && !deleting);


  async function sendCode() {
    if (sendingCode || wait > 0) return;
    sendingCode = true;
    codeError = '';
    codeMsg = '';
    const { error: err } = await supabase.auth.signInWithOtp({
      email,
      options: { shouldCreateUser: false, emailRedirectTo: authRedirectUrl('callback') }
    });
    sendingCode = false;
    const after = retryAfterSeconds(err);
    if (err && after == null) {
      codeError = authErrorMessage(err, "Couldn't send a code. Try again.");
      return;
    }
    codeSentAt = after == null ? Date.now() : Date.now() - (RESEND_COOLDOWN_S - after) * 1000;
    useCode = true;
    if (!err) codeMsg = `We sent a 6-digit code to ${email}.`;
  }

  async function submit(e: Event) {
    e.preventDefault();
    if (!ready) return;
    error = '';
    passwordError = '';
    codeError = '';
    deleting = true;
    try {
      // Sign in again right before deleting: the delete needs a fresh session.
      if (proof === 'password') {
        const { error: err } = await supabase.auth.signInWithPassword({ email, password });
        if (err) {
          if (isWrongPassword(err)) passwordError = "That isn't your current password";
          else error = authErrorMessage(err, "Couldn't check your password. Try again.");
          return;
        }
      } else if (proof === 'code') {
        const { error: err } = await supabase.auth.verifyOtp({ email, token: code, type: 'email' });
        if (err) {
          codeError = authErrorMessage(err, "Couldn't check that code. Try again.");
          return;
        }
      }
      await athleteStore.deleteAccount();
    } catch (err) {
      if (isReauthRequired(err)) {
        password = '';
        code = '';
        error =
          proof === 'none'
            ? 'For your security, sign out and sign in again, then delete your account. Nothing was removed.'
            : "Confirm it's you again with your password or a new code. Nothing was removed.";
        return;
      }
      error = errorMessage(err, "Couldn't delete your account. Nothing was removed. Try again.");
      return;
    } finally {
      deleting = false;
    }
    await goto('/auth/account-deleted', { replaceState: true });
  }

  const linkButton =
    'p-0 border-0 bg-transparent text-blue text-[13px] font-medium cursor-pointer disabled:text-text2 disabled:cursor-not-allowed';
</script>

<svelte:head><title>Delete account · Astraphe AI</title></svelte:head>

<form onsubmit={submit} novalidate class="flex flex-col gap-5 pb-6">
  <SubpageHeader title="Delete account" backLabel="Privacy" backHref="/profile/privacy" />

  <section aria-labelledby="what-goes" class="flex flex-col gap-3 p-5 rounded-[24px] bg-red-dim border border-red/30">
    <h2 id="what-goes" class="m-0 text-[15px] font-medium text-text0">This permanently deletes {email || 'your account'} and everything in it</h2>
    <ul class="m-0 pl-5 flex flex-col gap-1.5 text-[14px] leading-[1.45] text-text1">
      {#each WHAT_GOES as item (item)}<li>{item}</li>{/each}
    </ul>
    <p class="m-0 text-[13px] leading-[1.45] text-text2">
      It can't be undone, and we can't restore it for you. Data already on Garmin, WHOOP, Strava or Intervals.icu stays there.
    </p>
  </section>

  <section aria-labelledby="subscriptions-note" class="flex flex-col gap-2 p-5 rounded-[24px] bg-bg2 border border-border" data-testid="apple-subscription-note">
    <h2 id="subscriptions-note" class="m-0 text-[15px] font-medium text-text0">Paid subscriptions</h2>
    <p class="m-0 text-[14px] leading-[1.45] text-text1">
      <strong class="font-medium text-text0">Deleting your account doesn't cancel an App Store subscription.</strong>
      If you subscribed in the iPhone app, Apple keeps billing you until you cancel it in {APPLE_CANCEL_PATH}, or
      <a href={APPLE_MANAGE_URL} target="_blank" rel="noopener noreferrer" class="text-blue underline underline-offset-2">manage your App Store subscriptions</a>.
      Cancel it before or after deleting.
    </p>
    <p class="m-0 text-[13px] leading-[1.45] text-text2">A subscription you bought on astrapheai.com (Stripe) is cancelled for you when the account is deleted.</p>
  </section>

  <div class="flex flex-col gap-2">
    <TextField
      id="confirm-word"
      autocorrect="off"
      enterkeyhint="next"
      label="Type {CONFIRM_WORD} to confirm"
      autocomplete="off"
      autocapitalize="characters"
      spellcheck={false}
      mono
      bind:value={typed}
      disabled={deleting}
    />
  </div>

  {#if proof === 'password'}
    <div class="flex flex-col gap-2">
      <TextField
        id="delete-password"
        enterkeyhint="done"
        label="Current password"
        type="password"
        autocomplete="current-password"
        bind:value={password}
        disabled={deleting}
        aria-invalid={!!passwordError}
        aria-describedby={passwordError ? 'delete-password-error' : undefined}
      />
      {#if passwordError}<p id="delete-password-error" role="alert" class="m-0 text-[13px] text-red">{passwordError}</p>{/if}
      <p class="m-0 text-[13px] leading-[1.5] text-text2">
        No password, or forgot it?
        <button type="button" class={linkButton} disabled={sendingCode || deleting} onclick={sendCode}>
          {sendingCode ? 'Sending…' : 'Email me a code instead'}
        </button>
      </p>
      {#if codeError}<p role="alert" class="m-0 text-[13px] text-red">{codeError}</p>{/if}
    </div>
  {:else if proof === 'code'}
    <div class="flex flex-col gap-2">
      {#if proofKind === 'code' && !codeSentAt}
        <p class="m-0 text-[13px] leading-[1.5] text-text2">To confirm it's you, we'll email a 6-digit code to {email}.</p>
      {/if}
      <label for="delete-code" class="text-[14px] text-text2">Code from your email</label>
      <OtpCodeInput id="delete-code" bind:value={code} disabled={deleting} />
      {#if codeMsg}<p role="status" class="m-0 text-[13px] leading-[1.5] text-text1">{codeMsg}</p>{/if}
      {#if codeError}<p role="alert" class="m-0 text-[13px] text-red">{codeError}</p>{/if}
      <p class="m-0 text-[13px] leading-[1.5] text-text2 flex flex-wrap gap-x-4 gap-y-1">
        <button type="button" class={linkButton} disabled={sendingCode || wait > 0 || deleting} onclick={sendCode}>
          {sendingCode ? 'Sending…' : wait > 0 ? `Send a new code in ${wait}s` : codeSentAt ? 'Send a new code' : 'Email me a code'}
        </button>
        {#if proofKind === 'password'}
          <button type="button" class={linkButton} disabled={deleting} onclick={() => { useCode = false; codeError = ''; }}>
            Use my password instead
          </button>
        {/if}
      </p>
    </div>
  {/if}

  {#if error}
    <FormAlert>{error}</FormAlert>
  {/if}

  <button
    type="submit"
    disabled={!ready}
    class="h-14 rounded-[16px] border-0 bg-red text-bg0 text-base font-medium cursor-pointer inline-flex items-center justify-center gap-2 disabled:opacity-40 disabled:cursor-not-allowed"
  >
    {#if deleting}<Spinner size={18} label="Deleting" />Deleting your account…{:else}Delete account{/if}
  </button>
</form>
