<script lang="ts">
  import SubpageHeader from '$lib/components/SubpageHeader.svelte';
  import ToggleSwitch from '$lib/components/ToggleSwitch.svelte';
  import { goto } from '$app/navigation';
  import { onMount } from 'svelte';
  import { confirm } from '$lib/confirm';
  import { errorMessage } from '$lib/apiError';

  import { athleteStore } from '$lib/stores/athleteStore.svelte';
  import { authStore } from '$lib/stores/authStore.svelte';

  const defaultSettings = {
    share_data: false,
    marketing: false
  };

  let settings = $state({ ...defaultSettings });
  let initialized = $state(false);
  
  let saving = $state(false);
  let saveError = $state<string | null>(null);
  let deleteError = $state<string | null>(null);

  onMount(async () => {
    try {
      await athleteStore.fetchAll();
    } catch {
      // ignore
    }

    if (initialized) return;
    const fromProfile = athleteStore.profile?.privacy_settings;
    settings = { ...defaultSettings, ...(fromProfile ?? {}) };
    initialized = true;
  });


  async function toggleSetting(key: keyof typeof settings) {
    const next = !settings[key];
    settings[key] = next;
    saving = true;
    saveError = null;
    try {
      await athleteStore.updateProfile({ privacy_settings: { ...settings } });
    } catch {
      settings[key] = !next; // revert: the change wasn't saved
      saveError = "Couldn't save that change. Check your connection and try again.";
    } finally {
      saving = false;
    }
  }

  async function handleDeleteAccount() {
    const ok = await confirm({
      title: 'Delete account?',
      message: 'Permanently delete your account and wipe all personal data from our servers? This cannot be undone.',
      confirmText: 'Delete Account',
      cancelText: 'Cancel',
      confirmTone: 'danger'
    });
    if (ok) {
      deleteError = null;
      try {
        await athleteStore.deleteAccount();
      } catch (err) {
        console.error('[Privacy] Account deletion failed:', err);
        deleteError = errorMessage(err, "Couldn't delete your account. Try again.");
        return;
      }
      await authStore.signOut();
      goto('/auth/signin');
    }
  }
</script>

<div class="flex flex-col gap-4 pb-6">
  <SubpageHeader title="Privacy" />
  {#if saveError}
    <p role="alert" class="m-0 px-4 py-3 rounded-[14px] bg-red-dim border border-red/30 text-[13px] text-red">{saveError}</p>
  {/if}

  <div class="flex flex-col gap-2">
    <span class="font-mono text-[11px] text-text2">Data sharing</span>
    <section aria-label="Data sharing" class="bg-bg2 border border-border rounded-[24px] px-5 py-1 flex flex-col">
      {#each [
        { key: 'share_data', title: 'Anonymous AI training', desc: 'Let Astraphe use anonymized performance data to improve coaching models.' },
        { key: 'marketing', title: 'Product updates', desc: 'Occasional emails about new features.' }
      ] as row, i (row.key)}
        <div class="flex items-center gap-4 py-3.5 {i ? 'border-t border-border' : ''}">
          <div class="flex-1 min-w-0 flex flex-col gap-0.5">
            <span class="text-base font-medium">{row.title}</span>
            <span class="text-[13px] leading-[1.4] text-text2">{row.desc}</span>
          </div>
          <ToggleSwitch
            label={row.title}
            checked={settings[row.key as keyof typeof settings]}
            disabled={saving}
            onchange={() => toggleSetting(row.key as keyof typeof settings)}
          />
        </div>
      {/each}
    </section>
  </div>

  <div class="flex flex-col gap-2">
    <span class="font-mono text-[11px] text-red">Danger zone</span>
    <section aria-label="Delete account" class="flex flex-col gap-3 p-5 rounded-[24px] bg-red-dim border border-red/30">
      <p class="m-0 text-sm leading-[1.45] text-text0">Deleting your account removes your workouts, biometrics and coach history. This can't be undone.</p>
      {#if deleteError}<p role="alert" class="m-0 text-[13px] text-red">{deleteError}</p>{/if}
      <button type="button" class="h-12 rounded-[14px] border border-red/70 bg-transparent text-red text-sm font-medium cursor-pointer" onclick={handleDeleteAccount}>Delete account</button>
    </section>
  </div>
</div>
