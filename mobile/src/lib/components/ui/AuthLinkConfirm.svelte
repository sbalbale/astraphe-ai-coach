<script lang="ts">
  /**
   * Shown before an email link that carries its own credentials signs this device in
   * (see lib/authLinkGuard): names the account, so nobody is moved into an account
   * that isn't theirs without seeing it.
   */
  import AuthShell from '$lib/components/ui/AuthShell.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import UiIcon from '$lib/components/ui/UiIcon.svelte';

  let {
    mode,
    email,
    currentEmail = null,
    purpose = 'signin',
    busy = false,
    onContinue,
    onCancel,
  }: {
    /** switch: signed in as another account. confirm: signed out. */
    mode: 'switch' | 'confirm';
    email: string;
    currentEmail?: string | null;
    purpose?: 'signin' | 'reset';
    busy?: boolean;
    onContinue: () => void;
    onCancel: () => void;
  } = $props();
</script>

<AuthShell centered>
  <div class="w-14 h-14 rounded-2xl bg-blue-dim border border-blue/20 text-blue flex items-center justify-center mb-6">
    <UiIcon name="mail" size={24} />
  </div>
  {#if mode === 'switch'}
    <h1 class="font-display text-[36px] leading-[1.1] text-text0 mb-2" data-testid="auth-link-heading">Switch accounts?</h1>
    <p class="text-[16px] text-text2 mb-8 max-w-[34ch]">
      This link is for <span class="text-text0 break-all" data-testid="auth-link-email">{email}</span>.
      {#if currentEmail}You're signed in as <span class="text-text0 break-all">{currentEmail}</span>.{/if}
    </p>
    <Button disabled={busy} onclick={onContinue}>Switch</Button>
    <Button variant="secondary" class="mt-3" disabled={busy} onclick={onCancel}>Stay</Button>
  {:else}
    <h1 class="font-display text-[36px] leading-[1.1] text-text0 mb-2" data-testid="auth-link-heading">
      {purpose === 'reset' ? 'Reset this password?' : 'Continue to this account?'}
    </h1>
    <p class="text-[16px] text-text2 mb-8 max-w-[34ch]">
      {purpose === 'reset' ? 'This link resets the password for' : 'This link signs you in as'}
      <span class="text-text0 break-all" data-testid="auth-link-email">{email}</span>. Only continue if this is your account.
    </p>
    <Button disabled={busy} onclick={onContinue}>Continue</Button>
    <Button variant="secondary" class="mt-3" disabled={busy} onclick={onCancel}>Cancel</Button>
  {/if}
</AuthShell>
