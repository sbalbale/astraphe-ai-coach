<script lang="ts">
  /**
   * The consent checkboxes (signup and the consent screen). Every box starts unticked and
   * each is a separate choice. `show` lists which to draw (all on signup; only the missing
   * ones when asking again).
   */
  import { CONSENT_TEXT, type ConsentChecks, type ConsentFormErrors } from '$lib/consent';
  import { LEGAL_URLS } from '$lib/legalLinks';

  let {
    checks = $bindable(),
    errors = {},
    show = { termsPrivacy: true, healthData: true, aiProcessing: true, usResident: true, parental: false },
    disabled = false
  }: {
    checks: ConsentChecks;
    errors?: ConsentFormErrors;
    show?: Partial<Record<keyof ConsentChecks, boolean>>;
    disabled?: boolean;
  } = $props();

  const boxClass = 'mt-0.5 w-5 h-5 shrink-0 accent-blue';
  const rowClass = 'flex items-start gap-3 text-[15px] leading-[1.45] text-text0 cursor-pointer';
  const errClass = 'm-0 mt-1 ml-8 text-[13px] text-red';
  const linkClass = 'text-text0 font-medium underline';
</script>

<fieldset class="flex flex-col gap-4 border-none p-0 m-0">
  <legend class="sr-only">Agreements</legend>

  {#if show.termsPrivacy}
    <div>
      <label class={rowClass}>
        <input id="consent-terms" type="checkbox" class={boxClass} bind:checked={checks.termsPrivacy} {disabled}
          aria-invalid={!!errors.termsPrivacy} aria-describedby={errors.termsPrivacy ? 'consent-terms-error' : undefined} />
        <span>
          I agree to the
          <a href={LEGAL_URLS.terms} target="_blank" rel="noopener noreferrer" class={linkClass}>Terms of Service</a>
          and
          <a href={LEGAL_URLS.privacy} target="_blank" rel="noopener noreferrer" class={linkClass}>Privacy Policy</a>
        </span>
      </label>
      {#if errors.termsPrivacy}<p id="consent-terms-error" role="alert" class={errClass}>{errors.termsPrivacy}</p>{/if}
    </div>
  {/if}

  {#if show.healthData}
    <div>
      <label class={rowClass}>
        <input id="consent-health" type="checkbox" class={boxClass} bind:checked={checks.healthData} {disabled}
          aria-invalid={!!errors.healthData} aria-describedby={errors.healthData ? 'consent-health-error' : undefined} />
        <span>
          {CONSENT_TEXT.healthData}
          (<a href={LEGAL_URLS.healthData} target="_blank" rel="noopener noreferrer" class={linkClass}>Consumer Health Data Privacy Policy</a>)
        </span>
      </label>
      {#if errors.healthData}<p id="consent-health-error" role="alert" class={errClass}>{errors.healthData}</p>{/if}
    </div>
  {/if}

  {#if show.aiProcessing}
    <div>
      <label class={rowClass}>
        <input id="consent-ai" type="checkbox" class={boxClass} bind:checked={checks.aiProcessing} {disabled}
          aria-invalid={!!errors.aiProcessing} aria-describedby={errors.aiProcessing ? 'consent-ai-error' : undefined} />
        <span>
          {CONSENT_TEXT.aiProcessing}
          (<a href={LEGAL_URLS.aiTransparency} target="_blank" rel="noopener noreferrer" class={linkClass}>how the AI works</a>)
        </span>
      </label>
      {#if errors.aiProcessing}<p id="consent-ai-error" role="alert" class={errClass}>{errors.aiProcessing}</p>{/if}
    </div>
  {/if}

  {#if show.usResident}
    <div>
      <label class={rowClass}>
        <input id="consent-us" type="checkbox" class={boxClass} bind:checked={checks.usResident} {disabled}
          aria-invalid={!!errors.usResident} aria-describedby={errors.usResident ? 'consent-us-error' : undefined} />
        <span>{CONSENT_TEXT.usResident}</span>
      </label>
      {#if errors.usResident}<p id="consent-us-error" role="alert" class={errClass}>{errors.usResident}</p>{/if}
    </div>
  {/if}

  {#if show.parental}
    <div>
      <label class={rowClass}>
        <input id="consent-parental" type="checkbox" class={boxClass} bind:checked={checks.parental} {disabled}
          aria-invalid={!!errors.parental} aria-describedby={errors.parental ? 'consent-parental-error' : undefined} />
        <span>{CONSENT_TEXT.parental}</span>
      </label>
      {#if errors.parental}<p id="consent-parental-error" role="alert" class={errClass}>{errors.parental}</p>{/if}
    </div>
  {/if}
</fieldset>
