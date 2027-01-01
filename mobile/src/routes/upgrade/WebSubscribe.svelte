<script lang="ts">
  /**
   * Subscribe on the web (Stripe Checkout). The auto-renewal terms sit right above the
   * button, and a separate, unticked checkbox records consent to them; the button stays
   * disabled until it is ticked (CA Bus. & Prof. Code 17602, NY GBL 527-a, ROSCA).
   * A second required box records who pays: an adult, or the parent or guardian of the
   * account holder (the only wording offered when the account holder is under 18).
   * The founding-member plan is listed only while the server says spots are left.
   */
  import Button from '$lib/components/ui/Button.svelte';
  import FormAlert from '$lib/components/ui/FormAlert.svelte';
  import { errorMessage } from '$lib/apiError';
  import { LEGAL_URLS } from '$lib/legalLinks';
  import { startCheckout, type BillingPlanId, type BillingStatus } from '$lib/api/billing';
  import { consentLabel, foundingNote, planLabel, renewalTerms, shortPrice } from '$lib/utils/billing';

  let {
    status,
    checkout = startCheckout,
    navigate = (url: string) => window.location.assign(url)
  }: {
    status: BillingStatus;
    checkout?: typeof startCheckout;
    navigate?: (url: string) => void;
  } = $props();

  let selected = $state<BillingPlanId | null>(null);
  let consent = $state(false);
  let payerAck = $state(false);
  let busy = $state(false);
  let error = $state('');

  const plan = $derived(status.plans.find((p) => p.plan === (selected ?? status.plans[0]?.plan)) ?? null);
  const terms = $derived(plan ? renewalTerms(plan, status.trial_days) : []);

  function choose(id: BillingPlanId) {
    if (id === plan?.plan) return;
    selected = id;
    consent = false; // consent is to one plan's price; a different plan needs it again
  }

  async function submit(e: Event) {
    e.preventDefault();
    if (!plan || !consent || !payerAck || busy) return;
    busy = true;
    error = '';
    try {
      navigate(await checkout(plan.plan, consent, status.terms_version, payerAck));
    } catch (err) {
      error = errorMessage(err, "Couldn't start checkout. Try again.");
      busy = false;
    }
  }
</script>

{#if plan}
  <form onsubmit={submit} class="flex flex-col gap-3" aria-label="Subscribe to Premium" data-testid="web-subscribe">
    {#if status.plans.length > 1}
      <fieldset class="m-0 p-0 border-0 flex flex-col gap-2">
        <legend class="px-1 mb-2 text-[14px] text-text2">Choose a plan</legend>
        {#each status.plans as p (p.plan)}
          <label
            class="flex items-center gap-3 px-4 py-3.5 rounded-[18px] bg-bg2 border cursor-pointer {p.plan === plan.plan ? 'border-blue' : 'border-border'}"
          >
            <input
              type="radio"
              name="plan"
              value={p.plan}
              checked={p.plan === plan.plan}
              onchange={() => choose(p.plan)}
              class="w-5 h-5 shrink-0 accent-[var(--blue)]"
            />
            <span class="flex-1 flex flex-col">
              <span class="text-[15px] text-text0">{planLabel(p)}</span>
              {#if foundingNote(p.plan, status.founding)}
                <span class="text-[13px] text-text2" data-testid="founding-note">{foundingNote(p.plan, status.founding)}</span>
              {/if}
            </span>
            <span class="text-[15px] font-medium text-text0">{shortPrice(p)}</span>
          </label>
        {/each}
      </fieldset>
    {/if}

    <section aria-label="Subscription terms" class="px-4 py-4 rounded-[18px] bg-bg2 border border-border flex flex-col gap-2" data-testid="renewal-terms">
      <p class="m-0 text-[16px] font-medium text-text0">{planLabel(plan)} · {shortPrice(plan)} plus tax</p>
      {#if foundingNote(plan.plan, status.founding)}
        <p class="m-0 text-[14px] leading-[1.5] text-text0">
          Founding price, locked in for as long as this subscription stays active. If it ends, the founding price can't be restarted.
        </p>
      {/if}
      {#each terms as line, i (i)}
        <p class="m-0 text-[14px] leading-[1.5] {i < 2 ? 'text-text0' : 'text-text1'}">{line}</p>
      {/each}
      <p class="m-0 text-[14px] leading-[1.5] text-text1">
        Read the full <a href={LEGAL_URLS.subscription} target="_blank" rel="noopener noreferrer" class="text-blue underline underline-offset-2">Subscription Terms</a>.
        Astraphe AI is for US residents only; checkout asks for a US billing address.
      </p>
    </section>

    <label class="flex items-start gap-3 px-4 py-4 rounded-[18px] bg-bg2 border border-border cursor-pointer">
      <input type="checkbox" bind:checked={consent} disabled={busy} class="mt-1 w-5 h-5 shrink-0 accent-[var(--blue)]" data-testid="renewal-consent" />
      <span class="text-[15px] leading-relaxed text-text0">
        {consentLabel(plan, status.trial_days)} I agree to the
        <a href={LEGAL_URLS.subscription} target="_blank" rel="noopener noreferrer" class="text-blue underline underline-offset-2">Subscription Terms</a>.
      </span>
    </label>

    <label class="flex items-start gap-3 px-4 py-4 rounded-[18px] bg-bg2 border border-border cursor-pointer">
      <input type="checkbox" bind:checked={payerAck} disabled={busy} class="mt-1 w-5 h-5 shrink-0 accent-[var(--blue)]" data-testid="payer-ack" />
      <span class="text-[15px] leading-relaxed text-text0">{status.payer_ack_text}</span>
    </label>

    {#if error}<FormAlert>{error}</FormAlert>{/if}
    <Button type="submit" disabled={!consent || !payerAck || busy}>
      {busy
        ? 'Opening checkout…'
        : status.trial_days > 0
          ? `Start ${status.trial_days}-day free trial`
          : `Subscribe · ${shortPrice(plan)}`}
    </Button>
    <p class="m-0 px-1 text-[12px] leading-[1.45] text-text2">
      Payment is handled securely by Stripe. Sales tax is calculated from your billing address and shown before you pay.
    </p>
  </form>
{/if}
