<script lang="ts">
  /**
   * The Apple Health explainer (App Store guideline 5.1.3), shown before iOS's own Health
   * permission sheet. Continue is enabled only once the box is ticked.
   */
  import { Browser } from '@capacitor/browser';
  import { Capacitor } from '@capacitor/core';
  import { LEGAL_URLS } from '$lib/legalLinks';
  import {
    HEALTHKIT_CONSENT_LABEL,
    HEALTHKIT_DATA_READ,
    HEALTHKIT_REVOKE_NOTE,
    HEALTHKIT_UNUSED_NOTE,
    HEALTHKIT_USE_STATEMENTS
  } from '$lib/utils/healthKitConsent';

  interface Props {
    busy?: boolean;
    onCancel: () => void;
    onContinue: () => void;
  }

  let { busy = false, onCancel, onContinue }: Props = $props();
  let checked = $state(false);

  function openLegal(event: MouseEvent, url: string) {
    if (!Capacitor.isNativePlatform()) return;
    event.preventDefault();
    void Browser.open({ url });
  }
</script>

<div class="flex flex-col gap-4" data-testid="healthkit-consent">
  <p class="m-0 text-[13px] text-text1 leading-relaxed">
    After you continue, iOS asks which Apple Health data Astraphe AI may read. You choose each type there.
  </p>
  <div class="flex flex-col gap-1.5">
    <span class="text-xs text-text2">What Astraphe AI reads (only what you allow)</span>
    <ul class="m-0 pl-5 text-[13px] text-text1 leading-relaxed">
      {#each HEALTHKIT_DATA_READ as item (item)}<li>{item}</li>{/each}
    </ul>
    <p class="m-0 text-[12px] text-text2 leading-relaxed">{HEALTHKIT_UNUSED_NOTE}</p>
  </div>
  <div class="flex flex-col gap-1.5">
    <span class="text-xs text-text2">How Astraphe AI uses it</span>
    <ul class="m-0 pl-5 text-[13px] text-text1 leading-relaxed">
      {#each HEALTHKIT_USE_STATEMENTS as item (item)}<li>{item}</li>{/each}
    </ul>
    <p class="m-0 text-[13px] text-text1 leading-relaxed">
      <a
        class="text-blue underline"
        href={LEGAL_URLS.healthData}
        target="_blank"
        rel="noopener noreferrer"
        onclick={(e) => openLegal(e, LEGAL_URLS.healthData)}
      >Consumer Health Data Privacy Policy</a>
    </p>
  </div>
  <p class="m-0 text-[12px] text-text2 leading-relaxed">{HEALTHKIT_REVOKE_NOTE}</p>
  <label class="flex items-start gap-2.5 text-[13px] text-text0 leading-relaxed cursor-pointer">
    <input type="checkbox" class="mt-1" bind:checked />
    <span>{HEALTHKIT_CONSENT_LABEL}</span>
  </label>
  <div class="flex gap-2">
    <button type="button" class="flex-1 h-12 rounded-[14px] border border-border bg-transparent text-sm text-text0 cursor-pointer" onclick={onCancel}>Cancel</button>
    <button
      type="button"
      data-testid="healthkit-continue"
      disabled={!checked || busy}
      class="flex-1 h-12 rounded-[14px] border-0 bg-blue text-[#0B1420] text-sm font-medium cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
      onclick={() => {
        if (checked && !busy) onContinue();
      }}
    >{busy ? 'Connecting…' : 'Continue'}</button>
  </div>
</div>
