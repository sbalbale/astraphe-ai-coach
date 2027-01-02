<script lang="ts">
  import { postSignInPath } from '$lib/utils/safeRedirect';
  import { supabase } from '$lib/supabase';
  import { markAuthEmailRequested } from '$lib/authLinkGuard';
  import { authStore } from '$lib/stores/authStore.svelte';
  import { athleteStore } from '$lib/stores/athleteStore.svelte';
  import { authRedirectUrl } from '$lib/utils/redirectUrl';
  import { authErrorMessage, isEmailNotConfirmed, retryAfterSeconds, RESEND_COOLDOWN_S, savePendingSignup } from '$lib/utils/accountAuth';
  import { goto } from '$app/navigation';
  import { page } from '$app/stores';
  import AuthShell from '$lib/components/ui/AuthShell.svelte';
  import TextField from '$lib/components/ui/TextField.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import FormAlert from '$lib/components/ui/FormAlert.svelte';

  let resetSuccess = $derived($page.url.searchParams.get('reset') === 'success');

  let email = $state('');
  let password = $state('');
  let loading = $state(false);
  let errorMsg = $state('');
  /** Signed up but never entered the code: offer a new one instead of a bare error. */
  let unconfirmed = $state(false);
  let sendingCode = $state(false);
  /** Set when this device was signed out because the account was deleted elsewhere. */
  const signedOutNotice = $derived(authStore.signedOutNotice);

  /**
   * Wait (up to 8s) for the profile to load, then go where the layout would send a
   * signed-in user: onboarding for an account that isn't set up, else the requested page.
   * Going straight to the page skipped onboarding for new accounts (the layout only
   * redirects to onboarding from auth screens).
   */
  async function routeAfterSignIn() {
    const started = Date.now();
    void athleteStore.fetchAll();
    while ((athleteStore.loading || !athleteStore.initialLoadDone) && Date.now() - started < 8000) {
      await new Promise((r) => setTimeout(r, 100));
    }
    // ?redirect= is set by the layout when a signed-out visitor opens a protected page, and by
    // the MCP OAuth consent screen (/oauth/consent). Only in-app paths are honoured.
    const target = postSignInPath(athleteStore.profile, $page.url.searchParams.get('redirect'), window.location.origin);
    if ($page.url.pathname !== '/auth/signin') return; // the layout already moved on
    try {
      await goto(target, { replaceState: true });
    } catch {
      await goto('/dashboard', { replaceState: true }).catch(() => {});
    }
  }

  async function handleSignIn(e: Event) {
    e.preventDefault();
    loading = true;
    errorMsg = '';
    unconfirmed = false;
    authStore.signedOutNotice = null;

    const { data, error } = await supabase.auth.signInWithPassword({
      email: email.trim(),
      password,
    });

    if (error) {
      if (isEmailNotConfirmed(error)) unconfirmed = true;
      else errorMsg = authErrorMessage(error, "Couldn't sign you in. Try again.");
      loading = false;
      return;
    }

    // Use the session returned by sign-in — Safari can return null from getSession()
    // for a moment after login, which caused a redirect loop back to this page.
    if (data.session) {
      authStore.applySession(data.session);
    } else {
      await authStore.refreshSession();
    }
    try {
      await routeAfterSignIn();
    } finally {
      loading = false;
    }
  }

  /** Unconfirmed account: send a fresh code and open the code screen. */
  async function sendNewCode() {
    const address = email.trim();
    sendingCode = true;
    errorMsg = '';
    markAuthEmailRequested(address);
    const { error } = await supabase.auth.resend({
      type: 'signup',
      email: address,
      options: { emailRedirectTo: authRedirectUrl('callback') }
    });
    sendingCode = false;
    const after = retryAfterSeconds(error);
    if (error && after == null) {
      errorMsg = authErrorMessage(error, "Couldn't send a new code. Try again.");
      return;
    }
    // A cooldown means a code went out moments ago: the code screen shows the countdown.
    const sentAt = after == null ? Date.now() : Date.now() - (RESEND_COOLDOWN_S - after) * 1000;
    savePendingSignup({ email: address, sentAt });
    await goto('/auth/signup?step=verify');
  }
</script>

<svelte:head><title>Sign in · Astraphe AI</title></svelte:head>

<AuthShell brand title="Sign in" subtitle="Use the email you signed up with.">
  {#if resetSuccess}
    <FormAlert tone="success" class="mb-6">Password updated. Sign in with your new password.</FormAlert>
  {/if}

  {#if signedOutNotice === 'account_gone'}
    <FormAlert class="mb-6">This account no longer exists, so you've been signed out of this device.</FormAlert>
  {:else if signedOutNotice === 'session_ended'}
    <FormAlert class="mb-6">You were signed out. Sign in again to continue.</FormAlert>
  {/if}

  {#if unconfirmed}
    <FormAlert class="mb-6">
      <span class="block">Confirm your email first. Enter the code we sent you, or get a new one.</span>
      <button
        type="button"
        onclick={sendNewCode}
        disabled={sendingCode}
        class="mt-2 p-0 border-0 bg-transparent text-text0 font-medium underline cursor-pointer disabled:opacity-60"
      >{sendingCode ? 'Sending…' : 'Send a new code'}</button>
    </FormAlert>
  {:else if errorMsg}
    <FormAlert class="mb-6">{errorMsg}</FormAlert>
  {/if}

  <form onsubmit={handleSignIn} class="flex flex-col gap-6">
    <TextField
      id="email"
      enterkeyhint="next"
      label="Email"
      type="email"
      autocomplete="username"
      bind:value={email}
      required
      placeholder="athlete@example.com"
    />

    <TextField
      id="password"
      enterkeyhint="go"
      label="Password"
      type="password"
      autocomplete="current-password"
      bind:value={password}
      required
      placeholder="••••••••"
    >
      {#snippet labelAside()}
        <a href="/auth/forgot-password" class="inline-block py-3 -my-3 pl-3 text-[14px] text-blue no-underline hover:underline">Forgot?</a>
      {/snippet}
    </TextField>

    <Button type="submit" disabled={loading} class="mt-2">
      {loading ? 'Signing in…' : 'Sign in'}
    </Button>
  </form>

  {#snippet footer()}
    <p class="text-[16px] text-text2">
      New to Astraphe AI? <a href="/auth/signup" class="inline-block py-3 -my-3 text-text0 font-medium no-underline hover:text-blue">Create an account</a>
    </p>
  {/snippet}
</AuthShell>
