<script lang="ts">
  /**
   * Download my data (Profile → Privacy → Download my data). GET /v1/account/export needs
   * a session that signed in within the last few minutes, like account deletion. A recent
   * session downloads at once; otherwise the person confirms with their password or an
   * emailed code (which signs in again) and the download is retried. Two a day.
   */
  import { onMount } from 'svelte';
  import SubpageHeader from '$lib/components/SubpageHeader.svelte';
  import TextField from '$lib/components/ui/TextField.svelte';
  import FormAlert from '$lib/components/ui/FormAlert.svelte';
  import Spinner from '$lib/components/ui/Spinner.svelte';
  import OtpCodeInput from '$lib/components/OtpCodeInput.svelte';
  import { supabase } from '$lib/supabase';
  import { authStore } from '$lib/stores/authStore.svelte';
  import { errorMessage } from '$lib/apiError';
  import { authRedirectUrl } from '$lib/utils/redirectUrl';
  import { authErrorMessage, hasPassword, isWrongPassword, resendWaitSeconds, retryAfterSeconds, RESEND_COOLDOWN_S } from '$lib/utils/accountAuth';
  import { downloadAccountExport, saveExport } from '$lib/api/accountData';
  import { LEGAL_URLS } from '$lib/legalLinks';
  import { initialProof, isReauthRequired } from '../../delete-account/reauth';

  const email = $derived(authStore.user?.email ?? '');
  const proofKind = $derived(initialProof(hasPassword(authStore.user), email));
  let useCode = $state(false);
  const proof = $derived(proofKind === 'password' && !useCode ? 'password' : proofKind === 'none' ? 'none' : 'code');

  /** The server asked for a fresh sign-in: show the password / code form. */
  let needsProof = $state(false);
  let password = $state('');
  let code = $state('');
  let busy = $state(false);
  let error = $state('');
  let done = $state('');
  /** The last zip, kept so saving it again (after closing the share sheet) doesn't use up a download. */
  let ready: { blob: Blob; filename: string } | null = null;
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

  const proved = $derived(!needsProof || proof === 'none' || (proof === 'password' ? password.length > 0 : code.length === 6));

  const WHAT_IS_IN_IT = [
    'Your profile, settings and the consents you gave',
    'Workouts, laps, routes and heart-rate streams',
    'Sleep, recovery, strain, weight and heart-rate history',
    'Your training plan',
    'Coach chats, photos you sent, and what the coach remembers',
    'Which apps are connected (not their passwords or keys)',
    'A list of the companies that receive or send your data'
  ];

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
    if (busy || (!ready && !proved)) return;
    error = '';
    done = '';
    passwordError = '';
    codeError = '';
    busy = true;
    try {
      if (needsProof && proof === 'password') {
        const { error: err } = await supabase.auth.signInWithPassword({ email, password });
        if (err) {
          if (isWrongPassword(err)) passwordError = "That isn't your current password";
          else error = authErrorMessage(err, "Couldn't check your password. Try again.");
          return;
        }
      } else if (needsProof && proof === 'code') {
        const { error: err } = await supabase.auth.verifyOtp({ email, token: code, type: 'email' });
        if (err) {
          codeError = authErrorMessage(err, "Couldn't check that code. Try again.");
          return;
        }
      }
      ready ??= await downloadAccountExport();
      const { blob, filename } = ready;
      const how = await saveExport(blob, filename);
      needsProof = false;
      password = '';
      code = '';
      done =
        how === 'cancelled'
          ? 'Your data is ready. Tap Download my data to save it.'
          : how === 'shared'
            ? `Your data is ready: ${filename}.`
            : `Downloading ${filename}.`;
    } catch (err) {
      if (isReauthRequired(err)) {
        const wasAsked = needsProof;
        needsProof = true;
        password = '';
        code = '';
        error =
          proof === 'none'
            ? 'For your security, sign out and sign in again, then download your data.'
            : wasAsked
              ? "Confirm it's you again with your password or a new code."
              : "For your security, confirm it's you first.";
        return;
      }
      error = errorMessage(err, "Couldn't prepare your data. Try again later.");
    } finally {
      busy = false;
    }
  }

  const linkButton =
    'p-0 border-0 bg-transparent text-blue text-[13px] font-medium cursor-pointer disabled:text-text2 disabled:cursor-not-allowed';
</script>

<svelte:head><title>Download my data · Astraphe</title></svelte:head>

<form onsubmit={submit} novalidate class="flex flex-col gap-5 pb-6">
  <SubpageHeader title="Download my data" backLabel="Privacy" backHref="/profile/privacy" />

  <section aria-labelledby="whats-in-it" class="flex flex-col gap-3 p-5 rounded-[24px] bg-bg2 border border-border">
    <h2 id="whats-in-it" class="m-0 text-[15px] font-medium text-text0">A copy of everything we hold about {email || 'your account'}</h2>
    <ul class="m-0 pl-5 flex flex-col gap-1.5 text-[14px] leading-[1.45] text-text1">
      {#each WHAT_IS_IN_IT as item (item)}<li>{item}</li>{/each}
    </ul>
    <p class="m-0 text-[13px] leading-[1.45] text-text2">
      It's a .zip of JSON files you can open in any text editor or import elsewhere. It holds health data, so keep
      it somewhere safe. You can download it twice a day. See the
      <a href={LEGAL_URLS.privacy} target="_blank" rel="noopener noreferrer" class="text-text0 underline">Privacy Policy</a>.
    </p>
  </section>

  {#if needsProof && proof === 'password'}
    <div class="flex flex-col gap-2">
      <TextField
        id="export-password"
        label="Current password"
        type="password"
        autocomplete="current-password"
        bind:value={password}
        disabled={busy}
        aria-invalid={!!passwordError}
        aria-describedby={passwordError ? 'export-password-error' : undefined}
      />
      {#if passwordError}<p id="export-password-error" role="alert" class="m-0 text-[13px] text-red">{passwordError}</p>{/if}
      <p class="m-0 text-[13px] leading-[1.5] text-text2">
        No password, or forgot it?
        <button type="button" class={linkButton} disabled={sendingCode || busy} onclick={sendCode}>
          {sendingCode ? 'Sending…' : 'Email me a code instead'}
        </button>
      </p>
      {#if codeError}<p role="alert" class="m-0 text-[13px] text-red">{codeError}</p>{/if}
    </div>
  {:else if needsProof && proof === 'code'}
    <div class="flex flex-col gap-2">
      {#if proofKind === 'code' && !codeSentAt}
        <p class="m-0 text-[13px] leading-[1.5] text-text2">To confirm it's you, we'll email a 6-digit code to {email}.</p>
      {/if}
      <label for="export-code" class="text-[14px] text-text2">Code from your email</label>
      <OtpCodeInput id="export-code" bind:value={code} disabled={busy} />
      {#if codeMsg}<p role="status" class="m-0 text-[13px] leading-[1.5] text-text1">{codeMsg}</p>{/if}
      {#if codeError}<p role="alert" class="m-0 text-[13px] text-red">{codeError}</p>{/if}
      <p class="m-0 text-[13px] leading-[1.5] text-text2 flex flex-wrap gap-x-4 gap-y-1">
        <button type="button" class={linkButton} disabled={sendingCode || wait > 0 || busy} onclick={sendCode}>
          {sendingCode ? 'Sending…' : wait > 0 ? `Send a new code in ${wait}s` : codeSentAt ? 'Send a new code' : 'Email me a code'}
        </button>
        {#if proofKind === 'password'}
          <button type="button" class={linkButton} disabled={busy} onclick={() => { useCode = false; codeError = ''; }}>
            Use my password instead
          </button>
        {/if}
      </p>
    </div>
  {/if}

  {#if error}
    <FormAlert>{error}</FormAlert>
  {/if}
  {#if done}
    <p role="status" class="m-0 px-4 py-3 rounded-[14px] bg-bg2 border border-border text-[13px] text-text1">{done}</p>
  {/if}

  <button
    type="submit"
    disabled={busy || !proved || (needsProof && proof === 'none')}
    class="h-14 rounded-[16px] border-0 bg-text0 text-bg0 text-base font-medium cursor-pointer inline-flex items-center justify-center gap-2 disabled:opacity-40 disabled:cursor-not-allowed"
  >
    {#if busy}<Spinner size={18} label="Preparing" />Preparing your data…{:else}Download my data{/if}
  </button>
</form>
