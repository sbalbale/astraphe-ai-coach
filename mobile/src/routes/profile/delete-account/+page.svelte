<script lang="ts">
  /**
   * Delete account (Profile → Privacy → Delete account). Typing DELETE enables the button;
   * password accounts also confirm their current password. DELETE /v1/athlete removes the
   * auth user, every table row (cascade), uploaded files and caches. On success the app
   * goes to /auth/account-deleted, which signs this device out. On failure the account
   * stays signed in and the error shows here.
   */
  import { goto } from '$app/navigation';
  import SubpageHeader from '$lib/components/SubpageHeader.svelte';
  import TextField from '$lib/components/ui/TextField.svelte';
  import FormAlert from '$lib/components/ui/FormAlert.svelte';
  import Spinner from '$lib/components/ui/Spinner.svelte';
  import { supabase } from '$lib/supabase';
  import { authStore } from '$lib/stores/authStore.svelte';
  import { athleteStore } from '$lib/stores/athleteStore.svelte';
  import { errorMessage } from '$lib/apiError';
  import { hasPassword, isWrongPassword } from '$lib/utils/accountAuth';

  const CONFIRM_WORD = 'DELETE';

  const email = $derived(authStore.user?.email ?? '');
  const needsPassword = $derived(hasPassword(authStore.user));

  let typed = $state('');
  let password = $state('');
  let deleting = $state(false);
  let error = $state('');
  let passwordError = $state('');

  const ready = $derived(typed.trim() === CONFIRM_WORD && (!needsPassword || password.length > 0) && !deleting);

  const WHAT_GOES = [
    'Workouts, laps, routes and heart-rate streams',
    'Your training plan and goals',
    'Sleep, recovery, strain, weight and heart-rate history',
    'Coach chats and notes, and files you uploaded to the coach',
    'Connected apps: Garmin, Strava and WHOOP access is revoked',
    'Your profile, settings and notification devices'
  ];

  async function submit(e: Event) {
    e.preventDefault();
    if (!ready) return;
    error = '';
    passwordError = '';
    deleting = true;
    try {
      if (needsPassword) {
        const { error: err } = await supabase.auth.signInWithPassword({ email, password });
        if (err) {
          if (isWrongPassword(err)) passwordError = "That isn't your current password";
          else error = err.message || "Couldn't check your password. Try again.";
          return;
        }
      }
      await athleteStore.deleteAccount();
    } catch (err) {
      error = errorMessage(err, "Couldn't delete your account. Nothing was removed. Try again.");
      return;
    } finally {
      deleting = false;
    }
    await goto('/auth/account-deleted', { replaceState: true });
  }
</script>

<svelte:head><title>Delete account · Astraphe</title></svelte:head>

<form onsubmit={submit} novalidate class="flex flex-col gap-5 pb-6">
  <SubpageHeader title="Delete account" backLabel="Privacy" backHref="/profile/privacy" />

  <section aria-labelledby="what-goes" class="flex flex-col gap-3 p-5 rounded-[24px] bg-red-dim border border-red/30">
    <h2 id="what-goes" class="m-0 text-[15px] font-medium text-text0">This permanently deletes {email || 'your account'} and everything in it</h2>
    <ul class="m-0 pl-5 flex flex-col gap-1.5 text-[14px] leading-[1.45] text-text1">
      {#each WHAT_GOES as item (item)}<li>{item}</li>{/each}
    </ul>
    <p class="m-0 text-[13px] leading-[1.45] text-text2">
      It can't be undone, and we can't restore it for you. Data already on Garmin, Strava or WHOOP stays there.
    </p>
  </section>

  <div class="flex flex-col gap-2">
    <TextField
      id="confirm-word"
      label="Type {CONFIRM_WORD} to confirm"
      autocomplete="off"
      autocapitalize="characters"
      spellcheck={false}
      mono
      bind:value={typed}
      disabled={deleting}
    />
  </div>

  {#if needsPassword}
    <div class="flex flex-col gap-2">
      <TextField
        id="delete-password"
        label="Current password"
        type="password"
        autocomplete="current-password"
        bind:value={password}
        disabled={deleting}
        aria-invalid={!!passwordError}
        aria-describedby={passwordError ? 'delete-password-error' : undefined}
      />
      {#if passwordError}<p id="delete-password-error" role="alert" class="m-0 text-[13px] text-red">{passwordError}</p>{/if}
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
