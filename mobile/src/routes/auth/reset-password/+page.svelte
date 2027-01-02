<script lang="ts">
  /**
   * Set a new password from a reset link. The form only shows when a recovery link was
   * turned into a session during this page load (authStore.passwordRecovery: a PKCE code,
   * a ?token_hash=…&type=recovery link, or a native deep link). Being signed in isn't
   * enough: an expired or used link on a signed-in device used to let anyone at that
   * device set a new password without the current one.
   * A token_hash or fragment link works in any browser, so it goes through lib/authLinkGuard:
   * the reader sees which account it is for before it signs this device in.
   */
  import type { Session } from '@supabase/supabase-js';
  import AuthLinkConfirm from '$lib/components/ui/AuthLinkConfirm.svelte';
  import {
    applyLinkSession,
    clearAuthEmailRequested,
    decideLinkSession,
    discardLinkSession,
    verifyFragmentTokens,
    verifyTokenHashLink
  } from '$lib/authLinkGuard';
  import { MIN_PASSWORD_LENGTH } from '$lib/utils/passwordStrength';
  import { newPasswordProblem, passwordChangeErrorMessage } from '$lib/utils/accountAuth';
  import { onMount } from 'svelte';
  import { supabase } from '$lib/supabase';
  import { clearStoredAuthSession } from '$lib/authStorage';
  import { authStore } from '$lib/stores/authStore.svelte';
  import { goto, replaceState } from '$app/navigation';
  import AuthShell from '$lib/components/ui/AuthShell.svelte';
  import TextField from '$lib/components/ui/TextField.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import FormAlert from '$lib/components/ui/FormAlert.svelte';
  import UiIcon from '$lib/components/ui/UiIcon.svelte';
  import Spinner from '$lib/components/ui/Spinner.svelte';
  import PasswordStrengthMeter from '$lib/components/ui/PasswordStrengthMeter.svelte';

  let password = $state('');
  let confirmPassword = $state('');
  let loading = $state(false);
  const sessionReady = $derived(authStore.passwordRecovery && !!authStore.session);
  /** No recovery session came from the link (missing, used, expired or another device). */
  let linkInvalid = $state(false);
  /** The link carried a code this browser can't use: it was asked for somewhere else. */
  let otherDevice = $state(false);
  let done = $state(false);
  let errorMsg = $state('');
  /** A recovery session waiting for the reader to confirm the account. */
  let pendingLink = $state<{ session: Session; mode: 'switch' | 'confirm'; currentEmail: string | null } | null>(null);
  let linkBusy = $state(false);

  async function routeLinkSession(session: Session) {
    const { data } = await supabase.auth.getSession();
    const current = data.session?.user ?? null;
    const decision = decideLinkSession(session.user, current?.id);
    if (decision === 'apply') await acceptLinkSession(session);
    else pendingLink = { session, mode: decision, currentEmail: current?.email ?? null };
  }

  async function acceptLinkSession(session: Session) {
    linkBusy = true;
    const ok = await applyLinkSession(session);
    linkBusy = false;
    pendingLink = null;
    if (!ok) {
      linkInvalid = true;
      return;
    }
    clearAuthEmailRequested(session.user.email ?? '');
    authStore.applySession(session);
    authStore.passwordRecovery = true;
  }

  async function declineLinkSession() {
    linkBusy = true;
    const stay = pendingLink?.mode === 'switch';
    await discardLinkSession();
    pendingLink = null;
    linkBusy = false;
    await goto(stay ? '/dashboard' : '/auth/signin', { replaceState: true });
  }

  let awaitingUserUpdated = $state(false);
  let finishFallbackTimer: ReturnType<typeof setTimeout> | null = null;

  const signedInWithoutLink = $derived(!sessionReady && linkInvalid && !!authStore.user);

  /** Clear local session without supabase.auth.signOut() — avoids NavigatorLock contention. */
  async function clearLocalAuthSession() {
    authStore.session = null;
    authStore.user = null;
    // localStorage on web; the Keychain (and any leftover localStorage copy) on native.
    try {
      await clearStoredAuthSession();
    } catch {
      // best-effort
    }
  }

  async function completeReset() {
    if (done) return;
    done = true;
    loading = false;
    awaitingUserUpdated = false;
    authStore.endPasswordRecovery();

    if (finishFallbackTimer) {
      clearTimeout(finishFallbackTimer);
      finishFallbackTimer = null;
    }

    // Finish clearing (async on native) before leaving the page.
    await clearLocalAuthSession();
    goto('/auth/signin?reset=success', { replaceState: true });
  }

  onMount(() => {
    const {
      data: { subscription },
    } = supabase.auth.onAuthStateChange((event) => {
      if (event === 'USER_UPDATED' && awaitingUserUpdated) {
        void completeReset();
      }
    });

    // Supabase puts a failed link's reason in the URL (?error=…&error_code=otp_expired or the hash).
    const hash = new URLSearchParams(location.hash.replace(/^#/, ''));
    const query = new URLSearchParams(location.search);
    const failed = !!(query.get('error') || query.get('error_code') || hash.get('error') || hash.get('error_code'));
    const code = query.get('code');
    const tokenHash = query.get('token_hash');
    const hasToken = !!code || !!tokenHash || hash.has('access_token');

    let invalidTimer: ReturnType<typeof setTimeout> | null = null;
    if (failed) {
      linkInvalid = true;
    } else {
      void (async () => {
        if (tokenHash && (query.get('type') ?? 'recovery') === 'recovery') {
          // Works on any device: verified on a side client, applied once it's clear whose it is.
          const result = await verifyTokenHashLink(tokenHash, 'recovery');
          if (result.ok && result.session) await routeLinkSession(result.session);
          else linkInvalid = true;
          return;
        }
        const access_token = hash.get('access_token');
        const refresh_token = hash.get('refresh_token');
        if (!code && access_token && refresh_token && hash.get('type') === 'recovery') {
          // A non-PKCE recovery link (session in the fragment), which supabase-js ignores in
          // PKCE mode: check its tokens, then ask as above.
          replaceState(location.pathname, {});
          const result = await verifyFragmentTokens(access_token, refresh_token);
          if (result.ok && result.session) await routeLinkSession(result.session);
          else linkInvalid = true;
          return;
        }
        // getSession waits for supabase-js to finish with the URL (the PKCE exchange).
        await supabase.auth.getSession();
        if (authStore.passwordRecovery) return;
        if (code) {
          // GoTrue accepted the link and sent a code, but this browser has no verifier for
          // it: the reset was asked for on another device or browser.
          otherDevice = true;
          linkInvalid = true;
        }
      })();
      // A link with nothing to exchange can't sign in; one with a token gets a fair wait
      // (a native deep link exchanges it in the layout, after this screen opens).
      invalidTimer = setTimeout(() => {
        if (!sessionReady && !pendingLink && !linkBusy) linkInvalid = true;
      }, hasToken ? 10000 : 1500);
    }

    return () => {
      subscription.unsubscribe();
      if (invalidTimer) clearTimeout(invalidTimer);
      if (finishFallbackTimer) clearTimeout(finishFallbackTimer);
    };
  });

  function handleUpdate(e: Event) {
    e.preventDefault();
    errorMsg = '';
    if (!sessionReady) return;

    const problem = newPasswordProblem(password);
    if (problem) {
      errorMsg = problem;
      return;
    }
    if (password !== confirmPassword) {
      errorMsg = "Passwords don't match";
      return;
    }

    loading = true;
    awaitingUserUpdated = true;

    // Fire-and-forget: awaiting USER_UPDATED (or fallback). Do not await — avoids lock deadlock
    // when authStore's global listener runs getUser() concurrently.
    void supabase.auth.updateUser({ password }).then(({ error }) => {
      if (!awaitingUserUpdated) return;
      if (finishFallbackTimer) {
        clearTimeout(finishFallbackTimer);
        finishFallbackTimer = null;
      }
      if (error) {
        awaitingUserUpdated = false;
        loading = false;
        errorMsg = passwordChangeErrorMessage(error);
      } else {
        // The server confirmed the new password.
        void completeReset();
      }
    });

    // Never report success without confirmation: on a slow network or a rejected
    // password the old flow said "Password updated" after 2.5s and signed the user
    // out with their old password still the valid one.
    finishFallbackTimer = setTimeout(() => {
      if (awaitingUserUpdated) {
        awaitingUserUpdated = false;
        loading = false;
        errorMsg =
          "We couldn't confirm the change. Try signing in with your new password; if that doesn't work, request a new reset link.";
      }
    }, 20000);
  }

  const primaryLink =
    'inline-flex items-center justify-center w-full h-14 rounded-[18px] bg-blue text-on-accent text-[16px] font-medium no-underline';
  const secondaryLink =
    'mt-3 inline-flex items-center justify-center w-full h-14 rounded-[18px] border border-border text-text0 text-[16px] font-medium no-underline hover:border-text2/60 transition-colors';
</script>

<svelte:head><title>Reset password · Astraphe AI</title></svelte:head>

{#if pendingLink}
  {@const link = pendingLink}
  <AuthLinkConfirm
    mode={link.mode}
    purpose="reset"
    email={link.session.user.email ?? ''}
    currentEmail={link.currentEmail}
    busy={linkBusy}
    onContinue={() => void acceptLinkSession(link.session)}
    onCancel={() => void declineLinkSession()}
  />
{:else if done}
  <AuthShell centered>
    <div class="w-14 h-14 rounded-2xl bg-green-dim border border-green/20 text-green flex items-center justify-center mb-6">
      <UiIcon name="check" size={24} />
    </div>
    <h1 class="font-display text-[36px] leading-[1.1] text-text0 mb-2">Password updated</h1>
    <p class="text-[16px] text-text2">Redirecting you to sign in…</p>
  </AuthShell>
{:else if !sessionReady && linkInvalid}
  <AuthShell centered>
    <div class="w-14 h-14 rounded-2xl bg-red-dim border border-red/20 text-red flex items-center justify-center mb-6">
      <UiIcon name="link" size={24} />
    </div>
    {#if otherDevice}
      <h1 class="font-display text-[36px] leading-[1.1] text-text0 mb-2">Open the link where you asked for it</h1>
      <p class="text-[16px] text-text2 mb-8 max-w-[32ch]">
        This reset link was requested on another device or browser, and only works there. You can also ask for a new link here.
      </p>
    {:else}
      <h1 class="font-display text-[36px] leading-[1.1] text-text0 mb-2">Link expired or invalid</h1>
      <p class="text-[16px] text-text2 mb-8 max-w-[32ch]">
        {#if signedInWithoutLink}
          This page needs a reset link from your email. To change your password while signed in, use your profile.
        {:else}
          Reset links work once, within an hour, on the device that asked for them. Request a new one to continue.
        {/if}
      </p>
    {/if}
    {#if signedInWithoutLink}
      <a href="/profile/password" class={primaryLink}>Change password</a>
      <a href="/dashboard" class={secondaryLink}>Back to Today</a>
    {:else}
      <a href="/auth/forgot-password" class={primaryLink}>Send a new link</a>
      <a href="/auth/signin" class={secondaryLink}>Back to sign in</a>
    {/if}
  </AuthShell>
{:else if !sessionReady}
  <AuthShell centered>
    <Spinner label="Verifying link" />
    <h1 class="font-display text-[36px] leading-[1.1] text-text0 mt-8 mb-2">Verifying your link…</h1>
  </AuthShell>
{:else}
  <AuthShell title="Set a new password" subtitle="Choose a strong password for your Astraphe AI account.">
    {#if errorMsg}
      <FormAlert class="mb-6">{errorMsg}</FormAlert>
    {/if}

    <form onsubmit={handleUpdate} novalidate class="flex flex-col gap-6">
      <!-- For password managers: the account the new password is saved under. -->
      <input type="email" autocomplete="username" value={authStore.user?.email ?? ''} readonly hidden />
      <div>
        <TextField
          id="password"
          enterkeyhint="next"
          label="New password"
          type="password"
          autocomplete="new-password"
          bind:value={password}
          required
          aria-describedby="password-strength"
          placeholder={`At least ${MIN_PASSWORD_LENGTH} characters`}
        />
        <PasswordStrengthMeter id="password-strength" {password} minLength={MIN_PASSWORD_LENGTH} />
      </div>

      <TextField
        id="confirmPassword"
        enterkeyhint="go"
        label="Confirm password"
        type="password"
        autocomplete="new-password"
        bind:value={confirmPassword}
        required
        placeholder="••••••••"
      />

      <Button type="submit" disabled={loading} class="mt-2">
        {loading ? 'Updating…' : 'Update password'}
      </Button>
    </form>
  </AuthShell>
{/if}
