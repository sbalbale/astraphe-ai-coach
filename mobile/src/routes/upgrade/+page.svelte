<script lang="ts">
  /**
   * Upgrade to Premium. Every premium note and the Profile tier badge link here.
   * A free account that never had a trial can start the 14-day trial (no card). With web
   * billing configured on the server (Stripe), the web app also offers a subscription with
   * its auto-renewal terms and consent (WebSubscribe) and, once subscribed, "Manage
   * subscription" (Stripe Customer Portal: update card, switch plan, cancel). Without it, or
   * in the native app, a used trial leads to "Request Premium" (an admin approves it).
   * In the iOS app with Apple in-app purchase configured (APPLE_IAP_*), AppleSubscribe sells
   * Premium through StoreKit instead, with Restore Purchases; the app also re-sends the
   * Apple ID's current subscriptions on open, so the server stays in step.
   */
  import { Capacitor } from '@capacitor/core';
  import { onMount } from 'svelte';
  import { goto } from '$app/navigation';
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
  import { BILLING_OFF, getBillingStatus, openBillingPortal, type BillingStatus } from '$lib/api/billing';
  import { formatMoney, longDate, perPeriod, planName, shortPrice } from '$lib/utils/billing';
  import WebSubscribe from './WebSubscribe.svelte';
  import AppleSubscribe from './AppleSubscribe.svelte';
  import { APPLE_OFF, getAppleStatus, syncAppleTransactions, type AppleStatus, type AppleSyncResult } from '$lib/api/billingApple';
  import { currentEntitlements, manageSubscriptions } from '$lib/iap/appleIap';
  import { APPLE_CANCEL_PATH } from '$lib/utils/appleBilling';

  let status = $state<UpgradeStatus | null>(null);
  let loading = $state(true);
  let loadError = $state('');

  let busy = $state(false);
  let actionError = $state('');
  let trialStarted = $state(false);
  let note = $state('');

  let billing = $state<BillingStatus>(BILLING_OFF);
  let checkoutDone = $state(false);
  let portalBusy = $state(false);
  let portalError = $state('');
  // Stripe Checkout is web-only; the iOS app gets Apple in-app purchase.
  const native = Capacitor.isNativePlatform();
  let apple = $state<AppleStatus>(APPLE_OFF);
  let manageError = $state('');

  /** Apple status everywhere (the web shows an App Store subscription too); StoreKit only in the app. */
  async function loadApple() {
    try {
      apple = await getAppleStatus();
    } catch {
      apple = APPLE_OFF;
      return;
    }
    if (native && apple.enabled) void syncCurrent();
  }

  /** Re-send this Apple ID's current subscriptions (renewals the server may have missed). */
  async function syncCurrent() {
    try {
      const list = await currentEntitlements();
      if (list.length) onAppleSynced(await syncAppleTransactions(list));
    } catch {
      // Quiet: a subscription for another account (409) or no network changes nothing here.
    }
  }

  function onAppleSynced(r: AppleSyncResult) {
    if (r.subscription) apple = { ...apple, subscription: r.subscription };
    if (r.linked) {
      void authStore.refreshUser({ token: true }).catch(() => {});
      void getUpgradeStatus().then((s) => (status = s)).catch(() => {});
    }
  }

  async function onManageApple() {
    manageError = '';
    try {
      await manageSubscriptions();
    } catch {
      manageError = `Open ${APPLE_CANCEL_PATH} on your iPhone to manage it.`;
    }
  }

  async function loadBilling() {
    try {
      billing = await getBillingStatus();
    } catch {
      billing = BILLING_OFF; // the page works without it, as on servers with no billing
    }
  }

  async function load() {
    loading = true;
    loadError = '';
    try {
      [status] = await Promise.all([getUpgradeStatus(), loadBilling(), loadApple()]);
    } catch (e) {
      loadError = errorMessage(e, "Couldn't load your plan details. Try again.");
    } finally {
      loading = false;
    }
  }

  onMount(() => {
    const params = new URLSearchParams(window.location.search);
    if (params.get('checkout') === 'success') {
      checkoutDone = true;
      void goto(window.location.pathname, { replaceState: true, noScroll: true, keepFocus: true }).catch(() => {});
      // The webhook sets the tier; refresh the session so the JWT carries it.
      void authStore.refreshUser({ token: true }).catch(() => {});
    }
    void load();
  });

  async function onManage() {
    portalBusy = true;
    portalError = '';
    try {
      window.location.assign(await openBillingPortal());
    } catch (e) {
      portalError = errorMessage(e, "Couldn't open subscription management. Try again.");
      portalBusy = false;
    }
  }


  // The server's tier wins; until it answers, the session's.
  const tier = $derived(status?.tier ?? authStore.tier);
  const endsAtMs = $derived(
    status?.trial_ends_at ? Date.parse(status.trial_ends_at) : tier === 'trial' ? authStore.trialEndsAt : null
  );
  const label = $derived(tierDisplayLabel(tier, endsAtMs));
  const action = $derived(status ? upgradeAction(status) : null);
  const request = $derived(status?.premium_request ?? null);
  const isActive = (s: { status: string } | null | undefined) => !!s && ['active', 'trialing', 'past_due'].includes(s.status);
  // The subscription to show: an active one first (web or App Store), else the latest.
  const sub = $derived(
    isActive(billing.subscription) ? billing.subscription : isActive(apple.subscription) ? apple.subscription : (billing.subscription ?? apple.subscription)
  );
  const subActive = $derived(isActive(sub));
  const canSubscribe = $derived(
    billing.enabled && !native && billing.plans.length > 0 && tier !== 'premium' && !subActive
  );
  // Apple's billing retry (no grace period): Premium is paused, but buying again can't fix
  // it; the payment method in the Apple ID can.
  // iOS prices are higher than the web's (they cover Apple's fee): the US web link says so,
  // with the web monthly price from Stripe when the server reported it.
  const webMonthly = $derived(billing.plans.find((p) => p.plan === 'monthly') ?? null);
  const webFromPrice = $derived(webMonthly ? shortPrice(webMonthly) : null);
  const appleRetry = $derived(apple.subscription?.status === 'billing_retry');
  const canBuyApple = $derived(
    native && apple.enabled && apple.products.length > 0 && tier !== 'premium' && !subActive && !appleRetry
  );
  const canOffer = $derived(canSubscribe || canBuyApple);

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

<svelte:head><title>Premium · Astraphe AI</title></svelte:head>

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

  {#if checkoutDone}
    <FormAlert tone="success">
      Thanks for subscribing. We've emailed you a confirmation with your plan, price and how to cancel. Premium
      turns on as soon as the payment is confirmed; if it isn't on yet, reopen this page in a moment.
    </FormAlert>
  {/if}

  {#if sub}
    <section aria-label="Subscription" class="flex flex-col gap-3 p-5 rounded-[24px] bg-bg2 border border-border" data-testid="subscription-card">
      <span class="text-[13px] text-text2">Subscription</span>
      <span class="text-[16px] font-medium text-text0">
        {sub.plan === 'founding' ? 'Founding member' : planName(sub.interval)}{sub.amount_cents != null ? ` · ${formatMoney(sub.amount_cents, sub.currency ?? 'usd')}/${perPeriod(sub.interval)} plus tax` : ''}
      </span>
      <span class="text-[13px] leading-[1.45] text-text2">
        {#if sub.provider === 'apple' && sub.status === 'billing_retry'}
          Apple couldn't renew it, so Premium is paused. Update your payment method in Settings › [your name] › Payment & Shipping and Apple will try again.
        {:else if !subActive}
          Ended. You can subscribe again below.
        {:else if sub.cancel_at_period_end}
          Cancelled. You keep Premium until {longDate(sub.current_period_end)} and won't be charged again.
        {:else if sub.status === 'trialing'}
          Free trial until {longDate(sub.trial_end)}. Unless you cancel before then, you'll be charged {formatMoney(sub.amount_cents, sub.currency ?? 'usd')} plus tax on that date. Renews automatically every {perPeriod(sub.interval)} until you cancel.
        {:else if sub.status === 'past_due' && sub.provider === 'apple'}
          Apple couldn't renew it. Update your payment method in your Apple ID settings to keep Premium.
        {:else if sub.status === 'past_due'}
          Your last payment didn't go through. Update your card to keep Premium.
        {:else}
          Renews automatically on {longDate(sub.current_period_end)} until you cancel.
        {/if}
      </span>
      {#if subActive && sub.provider === 'stripe'}
        {#if native}
          <span class="text-[13px] leading-[1.45] text-text2">To change or cancel, sign in at app.astrapheai.com and open Profile → Subscription → Manage subscription.</span>
        {:else}
          {#if portalError}<FormAlert>{portalError}</FormAlert>{/if}
          <Button variant="secondary" onclick={onManage} disabled={portalBusy}>{portalBusy ? 'Opening…' : 'Manage subscription'}</Button>
          <span class="text-[12px] leading-[1.45] text-text2">Update your card, switch plans or cancel online. Cancelling stops future charges.</span>
        {/if}
      {/if}
      {#if (subActive || appleRetry) && sub.provider === 'apple'}
        {#if native}
          {#if manageError}<FormAlert>{manageError}</FormAlert>{/if}
          <Button variant="secondary" onclick={onManageApple}>Manage in the App Store</Button>
        {/if}
        <span class="text-[12px] leading-[1.45] text-text2" data-testid="apple-manage-note">
          Billed by Apple. Change or cancel in {APPLE_CANCEL_PATH} on your iPhone, or at
          <a href={apple.subscription?.manage_url ?? apple.manage_url} target="_blank" rel="noopener noreferrer" class="text-blue underline underline-offset-2">apps.apple.com/account/subscriptions</a>.
          Cancelling stops future charges.
        </span>
      {/if}
    </section>
  {/if}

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
  {:else if action === 'start-trial' && !canOffer}
    <section aria-label="Start a free trial" class="flex flex-col gap-3">
      <p class="m-0 px-1 text-[14px] leading-[1.5] text-text1">
        Try everything free for {TRIAL_DAYS} days. No payment details needed; at the end the account goes back to Free.
      </p>
      {#if actionError}<FormAlert>{actionError}</FormAlert>{/if}
      <Button onclick={onStartTrial} disabled={busy}>{busy ? 'Starting trial…' : `Start ${TRIAL_DAYS}-day free trial`}</Button>
    </section>
  {:else if canOffer}
    {#if action === 'start-trial'}
      <section aria-label="Start a free trial" class="flex flex-col gap-3">
        <p class="m-0 px-1 text-[14px] leading-[1.5] text-text1">
          Try everything free for {TRIAL_DAYS} days. No payment details needed; at the end the account goes back to Free.
        </p>
        {#if actionError}<FormAlert>{actionError}</FormAlert>{/if}
        <Button variant="secondary" onclick={onStartTrial} disabled={busy}>{busy ? 'Starting trial…' : `Start ${TRIAL_DAYS}-day free trial`}</Button>
      </section>
      <p class="m-0 px-1 text-[13px] text-text2">Or subscribe now:</p>
    {/if}
    {#if canSubscribe}
      <WebSubscribe status={billing} />
    {:else}
      <AppleSubscribe status={apple} onsynced={onAppleSynced} webFromPrice={webFromPrice} />
    {/if}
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
