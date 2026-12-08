<script lang="ts">
  /**
   * Where email links land: sign-up confirmation (default) and email change
   * (?flow=email_change, set by Profile → Change email).
   *
   * Email change with double confirmation sends a link to each address. The first one opened
   * comes back with a message ("…proceed to confirm link sent to the other email") and no
   * session; the second completes the change and carries a code for a session.
   */
  import { onMount } from 'svelte';
  import type { Session } from '@supabase/supabase-js';
  import { supabase } from '$lib/supabase';
  import { authStore } from '$lib/stores/authStore.svelte';
  import { completeAuthSession } from '$lib/utils/completeAuthSession';
  import AuthShell from '$lib/components/ui/AuthShell.svelte';
  import Spinner from '$lib/components/ui/Spinner.svelte';
  import UiIcon from '$lib/components/ui/UiIcon.svelte';

  type EmailChangeState = 'waiting' | 'partial' | 'done' | 'invalid';

  let sessionOk = $state<boolean | null>(null);
  let emailFlow = $state(false);
  let emailState = $state<EmailChangeState>('waiting');

  async function handleConfirmedSession(session: Session) {
    // A session that arrives after the timeout still wins (slow token exchange).
    if (sessionOk === true) return;
    sessionOk = true;
    if (emailFlow) {
      authStore.applySession(session);
      await authStore.refreshUser();
      emailState = 'done';
      return;
    }
    await completeAuthSession(session);
  }

  onMount(() => {
    const query = new URLSearchParams(location.search);
    const hash = new URLSearchParams(location.hash.replace(/^#/, ''));
    const param = (k: string) => query.get(k) ?? hash.get(k);
    emailFlow = query.get('flow') === 'email_change' || param('type') === 'email_change';

    if (emailFlow) {
      if (param('error') || param('error_code')) {
        emailState = 'invalid';
        sessionOk = false;
      } else if (param('message')) {
        // First of the two links.
        emailState = 'partial';
      }
    }

    const {
      data: { subscription },
    } = supabase.auth.onAuthStateChange((event, session) => {
      if ((event === 'SIGNED_IN' || (emailFlow && event === 'USER_UPDATED')) && session && sessionOk !== true) {
        if (emailFlow && emailState === 'partial') return;
        void handleConfirmedSession(session);
      }
    });

    void (async () => {
      if (emailFlow && emailState !== 'waiting') return;
      const { data } = await supabase.auth.getSession();
      if (data.session && sessionOk !== true) {
        await handleConfirmedSession(data.session);
      }
    })();

    const errorTimer = setTimeout(() => {
      if (sessionOk === null && emailState !== 'partial') {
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
</script>

<svelte:head><title>{emailFlow ? 'Email change' : 'Confirm account'} · Astraphe</title></svelte:head>

<AuthShell centered>
  {#if emailFlow && emailState === 'done'}
    <div class="w-14 h-14 rounded-2xl bg-green-dim border border-green/20 text-green flex items-center justify-center mb-6">
      <UiIcon name="check" size={24} />
    </div>
    <h1 class="font-display text-[36px] leading-[1.1] text-text0 mb-2">Email updated</h1>
    <p class="text-[16px] text-text2 mb-8 max-w-[34ch]">
      You now sign in with <span class="text-text0" data-testid="updated-email">{authStore.user?.email}</span>.
    </p>
    <a href="/profile/personal-info" class="inline-flex items-center justify-center w-full h-14 rounded-[18px] bg-blue text-on-accent text-[16px] font-medium no-underline">Back to your profile</a>
  {:else if emailFlow && emailState === 'partial'}
    <div class="w-14 h-14 rounded-2xl bg-blue-dim border border-blue/20 text-blue flex items-center justify-center mb-6">
      <UiIcon name="mail" size={24} />
    </div>
    <h1 class="font-display text-[36px] leading-[1.1] text-text0 mb-2">One more link</h1>
    <p class="text-[16px] text-text2 mb-8 max-w-[34ch]">
      This address is confirmed. Open the link we sent to your other address to finish changing your email.
    </p>
    <a href={signedIn ? '/profile/personal-info' : '/auth/signin'} class="inline-flex items-center justify-center w-full h-14 rounded-[18px] border border-border text-text0 text-[16px] font-medium no-underline hover:border-text2/60 transition-colors">
      {signedIn ? 'Back to your profile' : 'Sign in'}
    </a>
  {:else if emailFlow && emailState === 'invalid'}
    <div class="w-14 h-14 rounded-2xl bg-red-dim border border-red/20 text-red flex items-center justify-center mb-6">
      <UiIcon name="link" size={24} />
    </div>
    <h1 class="font-display text-[36px] leading-[1.1] text-text0 mb-2">Link expired or invalid</h1>
    <p class="text-[16px] text-text2 mb-8 max-w-[34ch]">
      Email change links work once and expire after an hour. If you already opened both links, your email has changed: sign in with the new address. Otherwise start the change again.
    </p>
    <a href={signedIn ? '/profile/email' : '/auth/signin'} class="inline-flex items-center justify-center w-full h-14 rounded-[18px] border border-border text-text0 text-[16px] font-medium no-underline hover:border-text2/60 transition-colors">
      {signedIn ? 'Change email again' : 'Sign in'}
    </a>
  {:else if sessionOk === false}
    <div class="w-14 h-14 rounded-2xl bg-red-dim border border-red/20 text-red flex items-center justify-center mb-6">
      <UiIcon name="link" size={24} />
    </div>
    <h1 class="font-display text-[36px] leading-[1.1] text-text0 mb-2">Link expired or invalid</h1>
    <p class="text-[16px] text-text2 mb-8 max-w-[32ch]">
      Confirmation links work once, on the device that requested them. Request a new one to continue.
    </p>
    <a
      href="/auth/signup"
      class="inline-flex items-center justify-center w-full h-14 rounded-[18px] border border-border text-text0 text-[16px] font-medium no-underline hover:border-text2/60 transition-colors"
    >
      Back to sign up
    </a>
  {:else}
    <Spinner label={emailFlow ? 'Confirming your new email' : 'Confirming your account'} />
    <h1 class="font-display text-[36px] leading-[1.1] text-text0 mt-8 mb-2">{emailFlow ? 'Confirming your email…' : 'Confirming your account…'}</h1>
  {/if}
</AuthShell>
