<script lang="ts">
  /**
   * Where email links land: sign-up confirmation (default) and email change
   * (?flow=email_change, set by Profile → Change email).
   *
   * Email change with double confirmation sends a link to each address. The first one opened
   * comes back with a message ("…proceed to confirm link sent to the other email") and no
   * session; the second completes the change and carries a code for a session.
   *
   * Links are PKCE: GoTrue confirms the address (or applies the email change) when the link
   * is opened, then redirects here with ?code=, which only the browser that asked for the
   * email can turn into a session. Opened anywhere else, the confirmation still happened, so
   * that case says so and offers sign-in instead of "Link expired".
   * Links in the token_hash form (?token_hash=…&type=…) and resent sign-up links (session in
   * the fragment) work on any device, so anyone could send one: they go through
   * lib/authLinkGuard, which asks before signing in to an account the reader may not own.
   */
  import { onMount } from 'svelte';
  import type { EmailOtpType, Session } from '@supabase/supabase-js';
  import { goto, replaceState } from '$app/navigation';
  import { supabase } from '$lib/supabase';
  import { authStore } from '$lib/stores/authStore.svelte';
  import { completeAuthSession } from '$lib/utils/completeAuthSession';
  import AuthShell from '$lib/components/ui/AuthShell.svelte';
  import Spinner from '$lib/components/ui/Spinner.svelte';
  import UiIcon from '$lib/components/ui/UiIcon.svelte';
  import AuthLinkConfirm from '$lib/components/ui/AuthLinkConfirm.svelte';
  import {
    applyLinkSession,
    clearAuthEmailRequested,
    decideLinkSession,
    discardLinkSession,
    verifyFragmentTokens,
    verifyTokenHashLink
  } from '$lib/authLinkGuard';

  type EmailChangeState = 'waiting' | 'partial' | 'done' | 'invalid';
  const OTP_TYPES: readonly EmailOtpType[] = ['signup', 'invite', 'magiclink', 'recovery', 'email_change', 'email'];

  let sessionOk = $state<boolean | null>(null);
  /** The link did its job on the server, but this browser can't finish it (another device). */
  let confirmedElsewhere = $state(false);
  let emailFlow = $state(false);
  let emailState = $state<EmailChangeState>('waiting');
  /** A link session waiting for the reader to say which account they want. */
  let pendingLink = $state<{ session: Session; mode: 'switch' | 'confirm'; currentEmail: string | null } | null>(null);
  let linkBusy = $state(false);
  /** The link carries its own credentials: handled here, never applied without a check. */
  let ownLink = false;

  function linkFailed() {
    sessionOk = false;
    if (emailFlow) emailState = 'invalid';
  }

  /** Apply the link's session now, or ask first (another account, or not expected here). */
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
    if (!ok) return linkFailed();
    clearAuthEmailRequested(session.user.email ?? '');
    await handleConfirmedSession(session);
  }

  async function declineLinkSession() {
    linkBusy = true;
    const stay = pendingLink?.mode === 'switch';
    await discardLinkSession();
    pendingLink = null;
    linkBusy = false;
    await goto(stay ? '/dashboard' : '/auth/signin', { replaceState: true });
  }

  async function handleConfirmedSession(session: Session) {
    // A session that arrives after the timeout still wins (slow token exchange).
    if (sessionOk === true) return;
    sessionOk = true;
    confirmedElsewhere = false;
    if (emailFlow) {
      authStore.applySession(session);
      await authStore.refreshUser();
      emailState = 'done';
      return;
    }
    await completeAuthSession(session);
  }

  /** ?token_hash=…&type=…: verify here (works on any device), then check whose it is. */
  async function verifyTokenHash(tokenHash: string, type: EmailOtpType) {
    const result = await verifyTokenHashLink(tokenHash, type);
    if (!result.ok) return linkFailed();
    if (result.session) {
      await routeLinkSession(result.session);
    } else if (emailFlow) {
      // First of the two email-change links: accepted, no session yet.
      emailState = 'partial';
    } else {
      confirmedElsewhere = true;
      sessionOk = false;
    }
  }

  onMount(() => {
    const query = new URLSearchParams(location.search);
    const hash = new URLSearchParams(location.hash.replace(/^#/, ''));
    const param = (k: string) => query.get(k) ?? hash.get(k);
    const type = param('type');
    emailFlow = query.get('flow') === 'email_change' || type === 'email_change';
    const code = query.get('code');
    const tokenHash = query.get('token_hash');
    const fragmentAccess = hash.get('access_token');
    const fragmentRefresh = hash.get('refresh_token');
    ownLink = !code && (!!tokenHash || !!(fragmentAccess && fragmentRefresh));

    // A recovery link that landed here belongs to the reset screen.
    if (type === 'recovery' && (tokenHash || code)) {
      void goto(`/auth/reset-password${location.search}`, { replaceState: true });
      return;
    }

    if (param('error') || param('error_code')) {
      sessionOk = false;
      if (emailFlow) emailState = 'invalid';
    } else if (emailFlow && param('message')) {
      // First of the two links.
      emailState = 'partial';
    }

    const {
      data: { subscription },
    } = supabase.auth.onAuthStateChange((event, session) => {
      // A link with its own credentials is applied by acceptLinkSession, which finishes the
      // flow itself; any other session here (the account already signed in) isn't the link's.
      if (ownLink) return;
      if ((event === 'SIGNED_IN' || (emailFlow && event === 'USER_UPDATED')) && session && sessionOk !== true) {
        if (emailFlow && emailState === 'partial') return;
        void handleConfirmedSession(session);
      }
    });

    void (async () => {
      if (sessionOk === false || (emailFlow && emailState !== 'waiting')) return;
      if (tokenHash && type && (OTP_TYPES as readonly string[]).includes(type)) {
        await verifyTokenHash(tokenHash, type as EmailOtpType);
        return;
      }
      // Resent sign-up emails aren't PKCE: GoTrue puts the session in the fragment, which
      // supabase-js ignores in PKCE mode. Those tokens work on any device, so check whose
      // they are before using them.
      if (ownLink && fragmentAccess && fragmentRefresh) {
        // Keep the tokens out of the address bar and history.
        replaceState(location.pathname + location.search, {});
        const result = await verifyFragmentTokens(fragmentAccess, fragmentRefresh);
        if (result.ok && result.session) await routeLinkSession(result.session);
        else if (sessionOk === null) linkFailed();
        return;
      }
      // getSession waits for supabase-js to finish with the URL (the PKCE exchange).
      const { data } = await supabase.auth.getSession();
      if (data.session) {
        if (sessionOk !== true) await handleConfirmedSession(data.session);
        return;
      }
      if (code && sessionOk === null) {
        // The code couldn't become a session here: no verifier in this browser (the link
        // was opened on another device or browser) or it was already used. Either way the
        // server confirmed the address when the link was opened.
        confirmedElsewhere = true;
        sessionOk = false;
      }
    })();

    const errorTimer = setTimeout(() => {
      if (sessionOk === null && emailState !== 'partial' && !pendingLink && !linkBusy) {
        sessionOk = false;
        if (emailFlow) emailState = 'invalid';
      }
    }, 10000);

    return () => {
      subscription.unsubscribe();
      clearTimeout(errorTimer);
    };
  });

  const signedIn = $derived(!!authStore.user);
  const primaryLink =
    'inline-flex items-center justify-center w-full h-14 rounded-[18px] bg-blue text-on-accent text-[16px] font-medium no-underline';
  const secondaryLink =
    'inline-flex items-center justify-center w-full h-14 rounded-[18px] border border-border text-text0 text-[16px] font-medium no-underline hover:border-text2/60 transition-colors';
</script>

<svelte:head><title>{emailFlow ? 'Email change' : 'Confirm account'} · Astraphe AI</title></svelte:head>

{#if pendingLink}
  {@const link = pendingLink}
  <AuthLinkConfirm
    mode={link.mode}
    email={link.session.user.email ?? ''}
    currentEmail={link.currentEmail}
    busy={linkBusy}
    onContinue={() => void acceptLinkSession(link.session)}
    onCancel={() => void declineLinkSession()}
  />
{:else}
<AuthShell centered>
  {#if emailFlow && emailState === 'done'}
    <div class="w-14 h-14 rounded-2xl bg-green-dim border border-green/20 text-green flex items-center justify-center mb-6">
      <UiIcon name="check" size={24} />
    </div>
    <h1 class="font-display text-[36px] leading-[1.1] text-text0 mb-2">Email updated</h1>
    <p class="text-[16px] text-text2 mb-8 max-w-[34ch]">
      You now sign in with <span class="text-text0" data-testid="updated-email">{authStore.user?.email}</span>.
    </p>
    <a href="/profile/personal-info" class={primaryLink}>Back to your profile</a>
  {:else if emailFlow && emailState === 'partial'}
    <div class="w-14 h-14 rounded-2xl bg-blue-dim border border-blue/20 text-blue flex items-center justify-center mb-6">
      <UiIcon name="mail" size={24} />
    </div>
    <h1 class="font-display text-[36px] leading-[1.1] text-text0 mb-2">One more link</h1>
    <p class="text-[16px] text-text2 mb-8 max-w-[34ch]">
      This address is confirmed. Open the link we sent to your other address to finish changing your email.
    </p>
    <a href={signedIn ? '/profile/personal-info' : '/auth/signin'} class={secondaryLink}>
      {signedIn ? 'Back to your profile' : 'Sign in'}
    </a>
  {:else if emailFlow && confirmedElsewhere}
    <div class="w-14 h-14 rounded-2xl bg-green-dim border border-green/20 text-green flex items-center justify-center mb-6">
      <UiIcon name="check" size={24} />
    </div>
    <h1 class="font-display text-[36px] leading-[1.1] text-text0 mb-2" data-testid="callback-heading">Email change confirmed</h1>
    <p class="text-[16px] text-text2 mb-8 max-w-[34ch]">
      Your new address is confirmed. This device isn't signed in, so sign in again with your new email.
    </p>
    <a href="/auth/signin" class={primaryLink}>Sign in</a>
  {:else if emailFlow && emailState === 'invalid'}
    <div class="w-14 h-14 rounded-2xl bg-red-dim border border-red/20 text-red flex items-center justify-center mb-6">
      <UiIcon name="link" size={24} />
    </div>
    <h1 class="font-display text-[36px] leading-[1.1] text-text0 mb-2">Link expired or invalid</h1>
    <p class="text-[16px] text-text2 mb-8 max-w-[34ch]">
      Email change links work once and expire after an hour. If you already opened both links, your email has changed: sign in with the new address. Otherwise start the change again.
    </p>
    <a href={signedIn ? '/profile/email' : '/auth/signin'} class={secondaryLink}>
      {signedIn ? 'Change email again' : 'Sign in'}
    </a>
  {:else if confirmedElsewhere}
    <div class="w-14 h-14 rounded-2xl bg-green-dim border border-green/20 text-green flex items-center justify-center mb-6">
      <UiIcon name="check" size={24} />
    </div>
    <h1 class="font-display text-[36px] leading-[1.1] text-text0 mb-2" data-testid="callback-heading">Your email is confirmed</h1>
    <p class="text-[16px] text-text2 mb-8 max-w-[34ch]">
      Your account is ready. Sign in with the email and password you chose to continue.
    </p>
    <a href="/auth/signin" class={primaryLink}>Sign in</a>
  {:else if sessionOk === false}
    <div class="w-14 h-14 rounded-2xl bg-red-dim border border-red/20 text-red flex items-center justify-center mb-6">
      <UiIcon name="link" size={24} />
    </div>
    <h1 class="font-display text-[36px] leading-[1.1] text-text0 mb-2">Link expired or invalid</h1>
    <p class="text-[16px] text-text2 mb-8 max-w-[32ch]">
      Confirmation links work once and expire after an hour. If you already confirmed, sign in. Otherwise sign in to get a new code.
    </p>
    <a href="/auth/signin" class={primaryLink}>Sign in</a>
    <a href="/auth/signup" class="mt-3 {secondaryLink}">Back to sign up</a>
  {:else}
    <Spinner label={emailFlow ? 'Confirming your new email' : 'Confirming your account'} />
    <h1 class="font-display text-[36px] leading-[1.1] text-text0 mt-8 mb-2">{emailFlow ? 'Confirming your email…' : 'Confirming your account…'}</h1>
  {/if}
</AuthShell>
{/if}
