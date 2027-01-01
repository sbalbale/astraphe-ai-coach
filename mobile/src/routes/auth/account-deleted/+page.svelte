<script lang="ts">
  /**
   * Shown after DELETE /v1/athlete succeeded. Needs no account: it signs this device out
   * (the server session is already gone with the user) and offers sign in / sign up.
   * The layout lets a still-signed-in visitor stay here (it's an auth flow route).
   */
  import { onMount } from 'svelte';
  import { supabase } from '$lib/supabase';
  import { authStore } from '$lib/stores/authStore.svelte';
  import AuthShell from '$lib/components/ui/AuthShell.svelte';
  import UiIcon from '$lib/components/ui/UiIcon.svelte';

  onMount(() => {
    void (async () => {
      if (authStore.session) await authStore.signOut({ timeoutMs: 3000 });
      // The user no longer exists, so the server may refuse the sign-out: make sure the
      // tokens on this device are gone either way.
      await supabase.auth.signOut({ scope: 'local' }).catch(() => {});
      try {
        sessionStorage.clear();
      } catch {
        // ignore
      }
    })();
  });
</script>

<svelte:head><title>Account deleted · Astraphe AI</title></svelte:head>

<AuthShell centered>
  <div class="w-14 h-14 rounded-2xl bg-bg2 border border-border text-text1 flex items-center justify-center mb-6">
    <UiIcon name="check" size={24} />
  </div>
  <h1 class="font-display text-[36px] leading-[1.1] text-text0 mb-2">Your account has been deleted</h1>
  <p class="text-[16px] text-text2 mb-8 max-w-[34ch]">
    Your data has been removed and this device is signed out. Thanks for training with Astraphe AI.
  </p>
  <div class="w-full flex flex-col gap-3">
    <a
      href="/auth/signup"
      class="inline-flex items-center justify-center w-full h-14 rounded-[18px] bg-blue text-on-accent text-[16px] font-medium no-underline"
    >Create a new account</a>
    <a
      href="/auth/signin"
      class="inline-flex items-center justify-center w-full h-14 rounded-[18px] border border-border text-text0 text-[16px] font-medium no-underline hover:border-text2/60 transition-colors"
    >Sign in</a>
  </div>
</AuthShell>
