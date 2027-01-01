<script lang="ts">
  import SubpageHeader from '$lib/components/SubpageHeader.svelte';
  import ToggleSwitch from '$lib/components/ToggleSwitch.svelte';
  import { onMount } from 'svelte';
  import { navTo } from '$lib/nav';

  import { athleteStore } from '$lib/stores/athleteStore.svelte';
  import { authStore } from '$lib/stores/authStore.svelte';
  import { consentStore } from '$lib/stores/consentStore.svelte';
  import { grantConsents, withdrawConsent } from '$lib/api/consents';
  import { errorMessage } from '$lib/apiError';
  import { confirm } from '$lib/confirm';
  import { LEGAL_URLS } from '$lib/legalLinks';
  import { WITHDRAW_CONSEQUENCES, type WithdrawableKind } from '$lib/consent';
  import {
    COACH_MEMORY_ROWS,
    EMAIL_ROWS,
    MEMORIES_HREF,
    NOTIFICATION_PRIVACY_ROWS,
    mergePrivacySettings,
    type PrivacyKey,
    type PrivacyRow
  } from '$lib/privacySettings';

  // Consents (athlete_consents): health data and AI processing can be withdrawn here.
  let consentBusy = $state<WithdrawableKind | null>(null);
  let consentError = $state<string | null>(null);
  const consentStatus = $derived(consentStore.status);
  const grantedAt = (kind: string) => consentStatus?.granted.find((g) => g.kind === kind && g.current)?.granted_at ?? null;
  const consentRows: { kind: WithdrawableKind; title: string }[] = [
    { kind: 'health_data', title: 'Health and fitness data' },
    { kind: 'ai_processing', title: 'AI coach processing' }
  ];

  async function withdraw(kind: WithdrawableKind) {
    const c = WITHDRAW_CONSEQUENCES[kind];
    const ok = await confirm({ title: c.title, message: c.message, confirmText: 'Withdraw', confirmTone: 'danger' });
    if (!ok) return;
    consentBusy = kind;
    consentError = null;
    try {
      consentStore.set(await withdrawConsent(kind));
    } catch (e) {
      consentError = errorMessage(e, "Couldn't save that change. Try again.");
    } finally {
      consentBusy = null;
    }
  }

  async function giveAgain(kind: WithdrawableKind) {
    consentBusy = kind;
    consentError = null;
    try {
      consentStore.set(await grantConsents({ kinds: [kind], source: 'settings' }));
    } catch (e) {
      consentError = errorMessage(e, "Couldn't save that change. Try again.");
    } finally {
      consentBusy = null;
    }
  }

  let settings = $state(mergePrivacySettings(null));
  let initialized = $state(false);
  
  let saving = $state(false);
  let saveError = $state<string | null>(null);

  onMount(async () => {
    void consentStore.refresh(authStore.user?.id ?? null);
    try {
      await athleteStore.fetchAll();
    } catch {
      // ignore
    }

    if (initialized) return;
    settings = mergePrivacySettings(athleteStore.profile?.privacy_settings);
    initialized = true;
  });


  async function toggleSetting(key: PrivacyKey) {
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

</script>

<svelte:head><title>Privacy · Astraphe AI</title></svelte:head>

<div class="flex flex-col gap-4 pb-6">
  <SubpageHeader title="Privacy" />
  {#if saveError}
    <p role="alert" class="m-0 px-4 py-3 rounded-[14px] bg-red-dim border border-red/30 text-[13px] text-red">{saveError}</p>
  {/if}

  {#snippet toggleRows(rows: PrivacyRow[])}
    {#each rows as row, i (row.key)}
      <div class="flex items-center gap-4 py-3.5 {i ? 'border-t border-border' : ''}">
        <div class="flex-1 min-w-0 flex flex-col gap-0.5">
          <span class="text-base font-medium">{row.title}</span>
          <span class="text-[13px] leading-[1.4] text-text2">{row.desc}</span>
        </div>
        <ToggleSwitch
          label={row.title}
          checked={settings[row.key]}
          disabled={saving}
          onchange={() => toggleSetting(row.key)}
        />
      </div>
    {/each}
  {/snippet}

  <div class="flex flex-col gap-2">
    <span class="font-mono text-[11px] text-text2">Lock screen</span>
    <section aria-label="Lock screen" class="bg-bg2 border border-border rounded-[24px] px-5 py-1 flex flex-col">
      {@render toggleRows(NOTIFICATION_PRIVACY_ROWS)}
    </section>
  </div>

  <div class="flex flex-col gap-2">
    <span class="font-mono text-[11px] text-text2">Coach memory</span>
    <section aria-label="Coach memory" class="bg-bg2 border border-border rounded-[24px] px-5 py-1 flex flex-col">
      {@render toggleRows(COACH_MEMORY_ROWS)}
      <p class="m-0 py-3.5 border-t border-border text-[13px] leading-[1.45] text-text2">
        The coach keeps these notes (“memories”) on Astraphe AI’s servers and uses them to personalise replies.
        To see or delete what it remembers, open <a href={MEMORIES_HREF} class="text-text0 underline">Coach memories</a>.
        Deleting your account deletes all of them.
      </p>
    </section>
  </div>

  <div class="flex flex-col gap-2">
    <span class="font-mono text-[11px] text-text2">Email</span>
    <section aria-label="Email" class="bg-bg2 border border-border rounded-[24px] px-5 py-1 flex flex-col">
      {@render toggleRows(EMAIL_ROWS)}
    </section>
  </div>

  <div class="flex flex-col gap-2">
    <span class="font-mono text-[11px] text-text2">Your consents</span>
    {#if consentError}
      <p role="alert" class="m-0 px-4 py-3 rounded-[14px] bg-red-dim border border-red/30 text-[13px] text-red">{consentError}</p>
    {/if}
    <section aria-label="Your consents" class="bg-bg2 border border-border rounded-[24px] px-5 py-1 flex flex-col">
      {#each consentRows as row, i (row.kind)}
        {@const on = !!grantedAt(row.kind)}
        <div class="flex items-center gap-4 py-3.5 {i ? 'border-t border-border' : ''}">
          <div class="flex-1 min-w-0 flex flex-col gap-0.5">
            <span class="text-base font-medium">{row.title}</span>
            <span class="text-[13px] leading-[1.4] text-text2">
              {#if !consentStatus}Loading…{:else if on}Given {new Date(grantedAt(row.kind) ?? '').toLocaleDateString()}{:else}Withdrawn: {WITHDRAW_CONSEQUENCES[row.kind].off}{/if}
            </span>
          </div>
          {#if consentStatus}
            <button
              type="button"
              class="h-10 px-4 rounded-[12px] border text-sm font-medium cursor-pointer bg-transparent {on ? 'border-red/70 text-red' : 'border-border text-text0'}"
              disabled={consentBusy !== null}
              onclick={() => (on ? withdraw(row.kind) : giveAgain(row.kind))}
            >
              {consentBusy === row.kind ? 'Saving…' : on ? 'Withdraw' : 'Give consent'}
            </button>
          {/if}
        </div>
      {/each}
      <p class="m-0 py-3.5 border-t border-border text-[13px] leading-[1.45] text-text2">
        You agreed to the <a href={LEGAL_URLS.terms} target="_blank" rel="noopener noreferrer" class="text-text0 underline">Terms of Service</a>
        and <a href={LEGAL_URLS.privacy} target="_blank" rel="noopener noreferrer" class="text-text0 underline">Privacy Policy</a>{#if grantedAt('terms')} on {new Date(grantedAt('terms') ?? '').toLocaleDateString()}{/if}.
        See the <a href={LEGAL_URLS.healthData} target="_blank" rel="noopener noreferrer" class="text-text0 underline">Consumer Health Data Privacy Policy</a>.
        To withdraw from these, delete your account below.
      </p>
    </section>
  </div>

  <div class="flex flex-col gap-2">
    <span class="font-mono text-[11px] text-text2">Your data</span>
    <section aria-label="Your data" class="bg-bg2 border border-border rounded-[24px] px-5 py-1 flex flex-col">
      {#each [
        { href: '/profile/privacy/export', title: 'Download my data', desc: "We'll email you a link to a copy of everything we hold about you, including the companies we share it with." },
        { href: '/profile/privacy/chats', title: 'Coach chats', desc: 'Read and delete your past conversations with the coach.' },
        { href: '/profile/privacy/memories', title: 'Coach memories', desc: 'See and delete what the AI coach remembers about you.' }
      ] as row, i (row.href)}
        <button
          type="button"
          class="flex items-center gap-4 py-3.5 text-left bg-transparent border-0 p-0 cursor-pointer text-text0 {i ? 'border-t border-border' : ''}"
          onclick={() => navTo(row.href)}
        >
          <span class="flex-1 min-w-0 flex flex-col gap-0.5">
            <span class="text-base font-medium">{row.title}</span>
            <span class="text-[13px] leading-[1.4] text-text2">{row.desc}</span>
          </span>
          <span aria-hidden="true" class="text-text2">›</span>
        </button>
      {/each}
      <p class="m-0 py-3.5 border-t border-border text-[13px] leading-[1.45] text-text2">
        You can always read, download and delete your coach chats and memories, even without Premium or after
        withdrawing a consent. To correct your details, edit your profile.
      </p>
    </section>
  </div>

  <div class="flex flex-col gap-2">
    <span class="font-mono text-[11px] text-red">Danger zone</span>
    <section aria-label="Delete account" class="flex flex-col gap-3 p-5 rounded-[24px] bg-red-dim border border-red/30">
      <p class="m-0 text-sm leading-[1.45] text-text0">Deleting your account removes your workouts, plan, biometrics and coach history. This can't be undone.</p>
      <button type="button" class="h-12 rounded-[14px] border border-red/70 bg-transparent text-red text-sm font-medium cursor-pointer" onclick={() => navTo('/profile/delete-account')}>Delete account</button>
    </section>
  </div>
</div>
