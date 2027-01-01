<script lang="ts">
  /**
   * Subscribe with Apple in-app purchase (StoreKit 2), iOS only. The renewal terms, price
   * and period sit right above the button with links to the Terms of Use and Privacy Policy
   * (App Review Guideline 3.1.2), and a separate unticked box records consent to automatic
   * renewal (CA Bus. & Prof. Code 17602). Restore Purchases is always here (3.1.1). On the
   * US storefront only, and only if the server allows it, a link to subscribe on the web
   * (3.1.1(a)/3.1.3, US storefront). Stripe Checkout never opens in the app. App Store
   * prices are higher than the web's (they cover Apple's fee), so the link says it's cheaper
   * there, with the web's monthly price (`webFromPrice`, from Stripe) when known.
   */
  import { onMount } from 'svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import FormAlert from '$lib/components/ui/FormAlert.svelte';
  import { errorMessage } from '$lib/apiError';
  import { LEGAL_URLS } from '$lib/legalLinks';
  import type { BillingPlanId } from '$lib/api/billing';
  import { syncAppleTransactions, type AppleStatus, type AppleSyncResult } from '$lib/api/billingApple';
  import * as iap from '$lib/iap/appleIap';
  import { appleConsentLabel, applePlanName, appleRenewalTerms, applePeriod } from '$lib/utils/appleBilling';
  import { foundingNote } from '$lib/utils/billing';

  let {
    status,
    store = iap,
    sync = syncAppleTransactions,
    onsynced,
    webFromPrice = null
  }: {
    status: AppleStatus;
    store?: Pick<typeof iap, 'loadProducts' | 'purchase' | 'restore' | 'isUSStorefront'>;
    sync?: typeof syncAppleTransactions;
    onsynced?: (r: AppleSyncResult) => void;
    /** The web's monthly price ("$9.99/month") from /v1/billing/status, when available. */
    webFromPrice?: string | null;
  } = $props();

  type Offer = { plan: BillingPlanId; productId: string; price: string };

  let offers = $state<Offer[]>([]);
  let loading = $state(true);
  let usStorefront = $state(false);
  let selected = $state<BillingPlanId | null>(null);
  let consent = $state(false);
  let busy = $state<'' | 'buy' | 'restore'>('');
  let error = $state('');
  let notice = $state('');

  const offer = $derived(offers.find((o) => o.plan === (selected ?? offers[0]?.plan)) ?? null);
  const terms = $derived(offer ? appleRenewalTerms(offer.plan, offer.price) : []);

  onMount(async () => {
    try {
      const ids = status.products.map((p) => p.product_id);
      const [products, us] = await Promise.all([store.loadProducts(ids), store.isUSStorefront()]);
      usStorefront = us;
      offers = status.products
        .map((p) => {
          const sp = products.find((x) => x.identifier === p.product_id);
          return sp ? { plan: p.plan, productId: p.product_id, price: sp.priceString } : null;
        })
        .filter((o): o is Offer => o !== null);
    } catch {
      error = "Couldn't reach the App Store. Check your connection and try again.";
    } finally {
      loading = false;
    }
  });

  function choose(plan: BillingPlanId) {
    if (plan === offer?.plan) return;
    selected = plan;
    consent = false; // consent is to one plan's price
  }

  async function buy(e: Event) {
    e.preventDefault();
    if (!offer || !consent || busy) return;
    busy = 'buy';
    error = '';
    notice = '';
    try {
      const jws = await store.purchase(offer.productId, status.app_account_token);
      onsynced?.(await sync([jws], status.terms_version || undefined));
    } catch (err) {
      if (!(err instanceof iap.PurchaseCancelled)) error = errorMessage(err, "The purchase didn't go through. Try again.");
    } finally {
      busy = '';
    }
  }

  async function restore() {
    if (busy) return;
    busy = 'restore';
    error = '';
    notice = '';
    try {
      const list = await store.restore();
      if (!list.length) {
        notice = 'No App Store subscription was found for this Apple ID.';
      } else {
        const r = await sync(list);
        notice = r.linked ? 'Purchases restored.' : 'No Astraphe AI subscription was found for this Apple ID.';
        onsynced?.(r);
      }
    } catch (err) {
      error = errorMessage(err, "Couldn't restore purchases. Try again.");
    } finally {
      busy = '';
    }
  }
</script>

<section class="flex flex-col gap-3" aria-label="Subscribe with the App Store" data-testid="apple-subscribe">
  {#if loading}
    <p class="m-0 px-1 text-[13px] text-text2" role="status">Loading App Store prices…</p>
  {:else if offer}
    <form onsubmit={buy} class="flex flex-col gap-3">
      {#if offers.length > 1}
        <fieldset class="m-0 p-0 border-0 flex flex-col gap-2">
          <legend class="px-1 mb-2 text-[14px] text-text2">Choose a plan</legend>
          {#each offers as o (o.plan)}
            <label class="flex items-center gap-3 px-4 py-3.5 rounded-[18px] bg-bg2 border cursor-pointer {o.plan === offer.plan ? 'border-blue' : 'border-border'}">
              <input
                type="radio"
                name="apple-plan"
                value={o.plan}
                checked={o.plan === offer.plan}
                onchange={() => choose(o.plan)}
                class="w-5 h-5 shrink-0 accent-[var(--blue)]"
              />
              <span class="flex-1 flex flex-col">
                <span class="text-[15px] text-text0">{applePlanName(o.plan)}</span>
                {#if foundingNote(o.plan, status.founding)}
                  <span class="text-[13px] text-text2" data-testid="apple-founding-note">{foundingNote(o.plan, status.founding)}</span>
                {/if}
              </span>
              <span class="text-[15px] font-medium text-text0">{o.price}/{applePeriod(o.plan)}</span>
            </label>
          {/each}
        </fieldset>
      {/if}

      <section aria-label="Subscription terms" class="px-4 py-4 rounded-[18px] bg-bg2 border border-border flex flex-col gap-2" data-testid="apple-renewal-terms">
        <p class="m-0 text-[16px] font-medium text-text0">{applePlanName(offer.plan)} · {offer.price}/{applePeriod(offer.plan)} · auto-renews</p>
        {#each terms as line, i (i)}
          <p class="m-0 text-[14px] leading-[1.5] {i < 2 ? 'text-text0' : 'text-text1'}">{line}</p>
        {/each}
        <p class="m-0 text-[14px] leading-[1.5] text-text1">
          <a href={LEGAL_URLS.terms} target="_blank" rel="noopener noreferrer" class="text-blue underline underline-offset-2">Terms of Use</a> ·
          <a href={LEGAL_URLS.privacy} target="_blank" rel="noopener noreferrer" class="text-blue underline underline-offset-2">Privacy Policy</a> ·
          <a href={LEGAL_URLS.subscription} target="_blank" rel="noopener noreferrer" class="text-blue underline underline-offset-2">Subscription Terms</a>
        </p>
      </section>

      <label class="flex items-start gap-3 px-4 py-4 rounded-[18px] bg-bg2 border border-border cursor-pointer">
        <input type="checkbox" bind:checked={consent} disabled={!!busy} class="mt-1 w-5 h-5 shrink-0 accent-[var(--blue)]" data-testid="apple-renewal-consent" />
        <span class="text-[15px] leading-relaxed text-text0">{appleConsentLabel(offer.plan, offer.price)}</span>
      </label>

      <Button type="submit" disabled={!consent || !!busy}>
        {busy === 'buy' ? 'Waiting for the App Store…' : `Subscribe · ${offer.price}/${applePeriod(offer.plan)}`}
      </Button>
    </form>
  {:else if !error}
    <p class="m-0 px-1 text-[13px] text-text2">Subscriptions aren't available in the App Store right now.</p>
  {/if}

  {#if error}<FormAlert>{error}</FormAlert>{/if}
  {#if notice}<FormAlert tone="success">{notice}</FormAlert>{/if}

  <Button variant="secondary" onclick={restore} disabled={!!busy}>
    {busy === 'restore' ? 'Restoring…' : 'Restore Purchases'}
  </Button>

  {#if usStorefront && status.web_subscribe_url}
    <p class="m-0 px-1 text-[13px] leading-[1.45] text-text2" data-testid="apple-web-link">
      <a href={status.web_subscribe_url} target="_blank" rel="noopener noreferrer" class="text-blue underline underline-offset-2">{webFromPrice
          ? `Save on the web — from ${webFromPrice}`
          : 'Subscribe on the web for a lower price'}</a>
      at astrapheai.com. That purchase is made with Astraphe AI, not Apple, on a website outside the app.
    </p>
  {/if}
</section>
