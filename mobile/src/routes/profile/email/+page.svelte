<script lang="ts">
  /**
   * Change email (Profile → Personal info → Change email). Supabase sends a confirmation
   * link to the current address and to the new one (double_confirm_changes); the change
   * applies once both are opened. /auth/callback?flow=email_change handles the links.
   */
  import SubpageHeader from '$lib/components/SubpageHeader.svelte';
  import TextField from '$lib/components/ui/TextField.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import FormAlert from '$lib/components/ui/FormAlert.svelte';
  import UiIcon from '$lib/components/ui/UiIcon.svelte';
  import { supabase } from '$lib/supabase';
  import { authStore } from '$lib/stores/authStore.svelte';
  import { authRedirectUrl } from '$lib/utils/redirectUrl';
  import { emailChangeErrorMessage, looksLikeEmail, sameEmail } from '$lib/utils/accountAuth';
  import { useUnsavedChanges } from '$lib/unsavedChanges';

  const current = $derived(authStore.user?.email ?? '');
  const pending = $derived((authStore.user as { new_email?: string } | null)?.new_email ?? '');

  let next = $state('');
  let sending = $state(false);
  let error = $state('');
  let sentTo = $state('');

  useUnsavedChanges(() => !sentTo && !!next.trim() && !sending);

  async function submit(e: Event) {
    e.preventDefault();
    error = '';
    const addr = next.trim();
    if (!looksLikeEmail(addr)) {
      error = "That email address doesn't look right. Check it and try again.";
      return;
    }
    if (sameEmail(addr, current)) {
      error = 'That is already your email.';
      return;
    }
    sending = true;
    try {
      const { error: err } = await supabase.auth.updateUser(
        { email: addr },
        { emailRedirectTo: `${authRedirectUrl('callback')}?flow=email_change` }
      );
      if (err) {
        error = emailChangeErrorMessage(err);
        return;
      }
      sentTo = addr;
      void authStore.refreshUser();
    } catch (err) {
      error = emailChangeErrorMessage(err as { message?: string });
    } finally {
      sending = false;
    }
  }
</script>

<svelte:head><title>Change email · Astraphe AI</title></svelte:head>

<div class="flex flex-col gap-5 pb-6">
  <SubpageHeader title="Change email" backLabel="Personal info" backHref="/profile/personal-info" />

  {#if sentTo}
    <section class="flex flex-col gap-3 p-5 rounded-[24px] bg-bg2 border border-border" aria-live="polite">
      <span class="w-11 h-11 rounded-xl bg-blue-dim border border-blue/20 text-blue flex items-center justify-center" aria-hidden="true">
        <UiIcon name="mail" size={20} />
      </span>
      <h2 class="m-0 font-display font-normal text-[24px] leading-tight">Check both inboxes</h2>
      <p class="m-0 text-[15px] leading-[1.5] text-text1">
        We sent a confirmation link to <span class="text-text0">{current}</span> and to
        <span class="text-text0">{sentTo}</span>. Open both links to finish the change.
      </p>
      <p class="m-0 text-[13px] leading-[1.5] text-text2">
        Until then, keep signing in with {current}. The links expire in an hour; if they do, start again here.
      </p>
    </section>
    <Button variant="secondary" onclick={() => { sentTo = ''; next = ''; }}>Use a different address</Button>
  {:else}
    <p class="m-0 text-[15px] leading-[1.5] text-text1">
      Your email is <span class="text-text0" data-testid="current-email">{current}</span>. It's how you sign in and where we send account emails.
    </p>
    {#if pending}
      <FormAlert tone="info">
        A change to {pending} is waiting for confirmation. Open the links sent to both addresses, or enter a new address to start again.
      </FormAlert>
    {/if}

    <form onsubmit={submit} novalidate class="flex flex-col gap-5">
      <TextField
        id="new-email"
        enterkeyhint="send"
        label="New email"
        type="email"
        autocomplete="email"
        inputmode="email"
        bind:value={next}
        required
        aria-invalid={!!error}
        aria-describedby={error ? 'email-error' : undefined}
        placeholder="you@example.com"
      />
      {#if error}
        <p id="email-error" role="alert" class="m-0 -mt-2 text-[13px] text-red">{error}</p>
      {/if}
      <p class="m-0 text-[13px] leading-[1.5] text-text2">
        We'll send a confirmation link to both your current and your new address.
      </p>
      <Button type="submit" disabled={sending || !next.trim()}>{sending ? 'Sending links…' : 'Send confirmation links'}</Button>
    </form>
  {/if}
</div>
