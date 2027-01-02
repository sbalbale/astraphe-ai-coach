<script lang="ts">
  /**
   * Change password (Profile → Password). Same rule as sign-up and reset (newPasswordProblem).
   * The current password is checked first by signing in with it (this refreshes the
   * session, which is fine), then supabase.auth.updateUser({ password }).
   * Accounts that sign in only through another provider see "Set a password" without the
   * current-password field. Email accounts with no password (invite, magic link) can't be
   * told apart from the client, so the form offers a reset email for them.
   */
  import SubpageHeader from '$lib/components/SubpageHeader.svelte';
  import TextField from '$lib/components/ui/TextField.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import FormAlert from '$lib/components/ui/FormAlert.svelte';
  import PasswordStrengthMeter from '$lib/components/ui/PasswordStrengthMeter.svelte';
  import { supabase } from '$lib/supabase';
  import { authStore } from '$lib/stores/authStore.svelte';
  import { MIN_PASSWORD_LENGTH } from '$lib/utils/passwordStrength';
  import { hasPassword, isWrongPassword, newPasswordProblem, passwordChangeErrorMessage } from '$lib/utils/accountAuth';
  import { authRedirectUrl } from '$lib/utils/redirectUrl';
  import { useUnsavedChanges } from '$lib/unsavedChanges';

  const email = $derived(authStore.user?.email ?? '');
  const needsCurrent = $derived(hasPassword(authStore.user));

  let currentPw = $state('');
  let newPw = $state('');
  let confirmPw = $state('');
  let saving = $state(false);
  let done = $state(false);
  let errors = $state<{ current?: string; next?: string; confirm?: string; form?: string }>({});

  let resetSending = $state(false);
  let resetMsg = $state('');

  useUnsavedChanges(() => !done && !saving && !!(currentPw || newPw || confirmPw));

  async function submit(e: Event) {
    e.preventDefault();
    const found: typeof errors = {};
    if (needsCurrent && !currentPw) found.current = 'Enter your current password';
    const weak = newPasswordProblem(newPw);
    if (weak) found.next = weak;
    else if (needsCurrent && newPw === currentPw) found.next = 'Choose a password different from your current one';
    if (!found.next && confirmPw !== newPw) found.confirm = "Passwords don't match";
    errors = found;
    if (Object.keys(found).length) return;

    saving = true;
    try {
      if (needsCurrent) {
        const { error } = await supabase.auth.signInWithPassword({ email, password: currentPw });
        if (error) {
          errors = isWrongPassword(error)
            ? { current: "That isn't your current password" }
            : { form: passwordChangeErrorMessage(error) };
          return;
        }
      }
      const { error } = await supabase.auth.updateUser({ password: newPw });
      if (error) {
        const msg = passwordChangeErrorMessage(error);
        errors = /different/.test(msg) ? { next: msg } : { form: msg };
        return;
      }
      done = true;
      currentPw = newPw = confirmPw = '';
    } catch (err) {
      errors = { form: passwordChangeErrorMessage(err as { message?: string }) };
    } finally {
      saving = false;
    }
  }

  async function sendReset() {
    resetSending = true;
    resetMsg = '';
    const { error } = await supabase.auth.resetPasswordForEmail(email, { redirectTo: authRedirectUrl('reset-password') });
    resetSending = false;
    resetMsg = error
      ? passwordChangeErrorMessage(error)
      : `We sent a link to ${email}. Open it on this device to choose a new password.`;
  }
</script>

<svelte:head><title>{needsCurrent ? 'Change password' : 'Set a password'} · Astraphe AI</title></svelte:head>

<div class="flex flex-col gap-5 pb-6">
  <SubpageHeader title={needsCurrent ? 'Change password' : 'Set a password'} />

  {#if done}
    <FormAlert tone="success">Password changed. Use it the next time you sign in.</FormAlert>
  {/if}
  {#if errors.form}
    <FormAlert>{errors.form}</FormAlert>
  {/if}

  <form onsubmit={submit} novalidate class="flex flex-col gap-5">
    <!-- For password managers: the account this password belongs to. -->
    <input type="email" autocomplete="username" value={email} readonly hidden />
    {#if needsCurrent}
      <div class="flex flex-col gap-2">
        <TextField
          id="current-password"
          enterkeyhint="next"
          label="Current password"
          type="password"
          autocomplete="current-password"
          bind:value={currentPw}
          aria-invalid={!!errors.current}
          aria-describedby={errors.current ? 'current-error' : undefined}
        />
        {#if errors.current}<p id="current-error" role="alert" class="m-0 text-[13px] text-red">{errors.current}</p>{/if}
      </div>
    {/if}

    <div class="flex flex-col gap-2">
      <TextField
        id="new-password"
        enterkeyhint="next"
        label="New password"
        type="password"
        autocomplete="new-password"
        bind:value={newPw}
        aria-invalid={!!errors.next}
        aria-describedby="password-strength{errors.next ? ' next-error' : ''}"
        placeholder={`At least ${MIN_PASSWORD_LENGTH} characters`}
      />
      <PasswordStrengthMeter id="password-strength" password={newPw} minLength={MIN_PASSWORD_LENGTH} />
      {#if errors.next}<p id="next-error" role="alert" class="m-0 text-[13px] text-red">{errors.next}</p>{/if}
    </div>

    <div class="flex flex-col gap-2">
      <TextField
        id="confirm-password"
        enterkeyhint="go"
        label="Confirm new password"
        type="password"
        autocomplete="new-password"
        bind:value={confirmPw}
        aria-invalid={!!errors.confirm}
        aria-describedby={errors.confirm ? 'confirm-error' : undefined}
      />
      {#if errors.confirm}<p id="confirm-error" role="alert" class="m-0 text-[13px] text-red">{errors.confirm}</p>{/if}
    </div>

    <Button type="submit" disabled={saving}>
      {saving ? 'Saving…' : needsCurrent ? 'Change password' : 'Set password'}
    </Button>
  </form>

  <div class="flex flex-col gap-1.5 px-1">
    <p class="m-0 text-[13px] leading-[1.5] text-text2">
      {needsCurrent ? "Don't know your current password?" : 'Prefer to set it from an email?'}
      <button
        type="button"
        class="py-3 -my-3 px-0 border-0 bg-transparent text-blue text-[13px] font-medium cursor-pointer disabled:opacity-60"
        disabled={resetSending}
        onclick={sendReset}
      >{resetSending ? 'Sending…' : 'Email me a reset link'}</button>
    </p>
    {#if resetMsg}<p role="status" class="m-0 text-[13px] leading-[1.5] text-text1">{resetMsg}</p>{/if}
  </div>
</div>
