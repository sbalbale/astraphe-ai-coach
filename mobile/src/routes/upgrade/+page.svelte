<script lang="ts">
  /**
   * Upgrade to Premium. Every premium note and the Profile tier badge link here.
   * No payment provider yet: a free account that never had a trial can start the 14-day
   * trial; otherwise it asks for Premium (an admin approves it). When payments arrive, only
   * the action section below changes (see `upgradeAction` in lib/utils/tier).
   */
  import { onMount } from 'svelte';
  import { format } from 'date-fns';
  import SubpageHeader from '$lib/components/SubpageHeader.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import FormAlert from '$lib/components/ui/FormAlert.svelte';
  import UiIcon, { type UiIconName } from '$lib/components/ui/UiIcon.svelte';
  import LoadErrorCard from '$lib/components/dashboard/LoadErrorCard.svelte';
  import { authStore } from '$lib/stores/authStore.svelte';
  import { errorMessage } from '$lib/apiError';
  import {
    getUpgradeStatus,
    requestPremium,
    startTrial,
    PREMIUM_NOTE_MAX,
    type UpgradeStatus
  } from '$lib/api/account';
  import { TRIAL_DAYS, tierDisplayLabel, upgradeAction } from '$lib/utils/tier';

  let status = $state<UpgradeStatus | null>(null);
  let loading = $state(true);
  let loadError = $state('');

  let busy = $state(false);
  let actionError = $state('');
  let trialStarted = $state(false);
  let note = $state('');

  async function load() {
    loading = true;
    loadError = '';
    try {
      status = await getUpgradeStatus();
    } catch (e) {
      loadError = errorMessage(e, "Couldn't load your plan details. Try again.");
    } finally {
      loading = false;
    }
  }

  onMount(load);

  // The server's tier wins; until it answers, the session's.
  const tier = $derived(status?.tier ?? authStore.tier);
  const endsAtMs = $derived(
    status?.trial_ends_at ? Date.parse(status.trial_ends_at) : tier === 'trial' ? authStore.trialEndsAt : null
  );
  const label = $derived(tierDisplayLabel(tier, endsAtMs));
  const action = $derived(status ? upgradeAction(status) : null);
  const request = $derived(status?.premium_request ?? null);

  function day(iso: string | number | null | undefined): string {
    if (iso == null) return '';
    const d = new Date(iso);
    return Number.isNaN(d.getTime()) ? '' : format(d, 'd MMM yyyy');
  }

  async function onStartTrial() {
    busy = true;
    actionError = '';
    try {
      const r = await startTrial();
      // The JWT carries the tier: refresh it so plan and coach open straight away.
      await authStore.refreshUser({ token: true });
      trialStarted = true;
      status = status
        ? { ...status, tier: r.tier, trial_ends_at: r.trial_ends_at, trial_eligible: false }
        : status;
      void load();
    } catch (e) {
      actionError = errorMessage(e, "Couldn't start the trial. Try again.");
      // A 409 means the server knows better (trial used, already premium): show its view.
      void load();
    } finally {
      busy = false;
    }
  }

  async function onRequest(e: Event) {
    e.preventDefault();
    busy = true;
    actionError = '';
    try {
      const r = await requestPremium(note);
      if (status) status = { ...status, premium_request: r.request };
      note = '';
    } catch (err) {
      actionError = errorMessage(err, "Couldn't send the request. Try again.");
    } finally {
      busy = false;
    }
  }

  const FEATURES: { icon: UiIconName; title: string; body: string }[] = [
    {
      icon: 'calendar-plus',
      title: 'A training plan that adapts',
      body: 'Your coach builds a week-by-week plan around your goal and adjusts it as workouts and recovery come in.'
    },
    {
      icon: 'chat',
      title: 'Coach chat',
      body: 'Ask about any workout, night of sleep or trend, and get answers drawn from your own data.'
    },
    {
      icon: 'mail',
      title: 'Coach notes',
      body: 'A short debrief after each synced workout, and a summary of your week.'
    },
    {
      icon: 'gauge',
      title: 'Written analysis',
      body: 'Plain-language readouts of your workouts, sleep, recovery and time in zones.'
    }
  ];
</script>

<svelte:head><title>Premium · Astraphe</title></svelte:head>

<div class="w-full max-w-[720px] mx-auto flex flex-col gap-5 pb-6">
  <SubpageHeader title="Premium" backLabel="Back" backHref="/profile" anyPrevious />

  <section aria-label="Your plan" class="flex items-center gap-4 p-5 rounded-[24px] bg-bg2 border border-border">
    <div class="flex-1 min-w-0 flex flex-col gap-1">
      <span class="text-[13px] text-text2">Your plan</span>
      <span class="text-[20px] font-medium text-text0" data-testid="tier-label">{label}</span>
      <span class="text-[13px] leading-[1.45] text-text2">
        {#if tier === 'premium'}
          Everything below is included.
        {:else if tier === 'trial'}
          Premium features are on{endsAtMs ? ` until ${day(endsAtMs)}` : ''}. After that the account goes back to Free.
        {:else}
          Syncing, charts, scores and your full history. Premium adds the coach.
        {/if}
      </span>
    </div>
    {#if tier !== 'free'}
      <span class="w-11 h-11 shrink-0 rounded-xl bg-blue-dim border border-blue/20 text-blue flex items-center justify-center" aria-hidden="true">
        <UiIcon name="check" size={20} />
      </span>
    {/if}
  </section>

  {#if trialStarted}
    <FormAlert tone="success">
      Your {TRIAL_DAYS}-day trial has started{endsAtMs ? ` and runs until ${day(endsAtMs)}` : ''}. The training plan and coach are open now.
    </FormAlert>
  {/if}

  {#if loading && !status}
    <p class="m-0 px-1 text-[13px] text-text2" role="status">Checking your account…</p>
  {:else if loadError && !status}
    <LoadErrorCard
      title="Couldn't load your plan details"
      message={loadError.startsWith("Couldn't load") ? undefined : loadError}
      onretry={load}
      retrying={loading}
    />
  {:else if action === 'start-trial'}
    <section aria-label="Start a free trial" class="flex flex-col gap-3">
      <p class="m-0 px-1 text-[14px] leading-[1.5] text-text1">
        Try everything free for {TRIAL_DAYS} days. No payment details needed; at the end the account goes back to Free.
      </p>
      {#if actionError}<FormAlert>{actionError}</FormAlert>{/if}
      <Button onclick={onStartTrial} disabled={busy}>{busy ? 'Starting trial…' : `Start ${TRIAL_DAYS}-day free trial`}</Button>
    </section>
  {:else if action === 'request'}
    <form onsubmit={onRequest} class="flex flex-col gap-3" aria-label="Request Premium">
      <p class="m-0 px-1 text-[14px] leading-[1.5] text-text1">
        {#if request?.status === 'declined'}
          Your last request wasn't approved. You can ask again.
        {:else}
          Your free trial has been used. Ask for Premium and we'll review your request.
        {/if}
      </p>
      <div class="flex flex-col gap-2">
        <label for="premium-note" class="text-[14px] text-text2">Anything we should know? <span class="text-text3">Optional</span></label>
        <textarea
          id="premium-note"
          rows="3"
          maxlength={PREMIUM_NOTE_MAX}
          bind:value={note}
          disabled={busy}
          placeholder="What you're training for, or how you'd use the coach"
          class="w-full px-4 py-3 bg-bg2 border border-border rounded-[18px] text-[16px] leading-[1.45] text-text0 outline-none resize-y focus:border-blue placeholder:text-text2/70"
        ></textarea>
        <span class="self-end font-mono text-[11px] text-text3" aria-live="polite">{note.length}/{PREMIUM_NOTE_MAX}</span>
      </div>
      {#if actionError}<FormAlert>{actionError}</FormAlert>{/if}
      <Button type="submit" disabled={busy}>{busy ? 'Sending request…' : 'Request Premium'}</Button>
    </form>
  {:else if action === 'requested' && request}
    <section aria-label="Premium request" class="flex items-start gap-3.5 p-5 rounded-[24px] bg-bg2 border border-border" role="status">
      <span class="w-9 h-9 shrink-0 rounded-[10px] bg-blue-dim text-blue flex items-center justify-center" aria-hidden="true">
        <UiIcon name="check" size={18} />
      </span>
      <span class="flex-1 min-w-0 flex flex-col gap-0.5">
        <span class="text-[15px] font-medium text-text0">Requested · we'll let you know</span>
        <span class="text-[13px] leading-[1.45] text-text2">
          Sent {day(request.created_at)}. Once it's approved, Premium turns on the next time you open the app.
        </span>
      </span>
    </section>
  {/if}

  <section aria-labelledby="premium-includes" class="flex flex-col gap-2">
    <h2 id="premium-includes" class="m-0 px-1 font-mono text-[11px] font-normal text-text2">What Premium includes</h2>
    <ul class="m-0 p-0 list-none bg-bg2 border border-border rounded-[24px] px-5 py-1 flex flex-col">
      {#each FEATURES as f, i (f.title)}
        <li class="flex items-start gap-3.5 py-4 {i ? 'border-t border-border' : ''}">
          <span class="w-9 h-9 shrink-0 rounded-[10px] bg-bg3 text-text1 flex items-center justify-center" aria-hidden="true">
            <UiIcon name={f.icon} size={18} />
          </span>
          <span class="flex-1 min-w-0 flex flex-col gap-0.5">
            <span class="text-[15px] font-medium text-text0">{f.title}</span>
            <span class="text-[13px] leading-[1.45] text-text2">{f.body}</span>
          </span>
        </li>
      {/each}
    </ul>
  </section>
</div>
