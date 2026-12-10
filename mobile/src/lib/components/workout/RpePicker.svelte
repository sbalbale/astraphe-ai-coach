<script lang="ts">
  import { formatRpe, rpeLabel, RPE_VALUES } from '$lib/utils/rpe';

  /**
   * Session RPE, 1–10 (CR10): native radios styled as a 5 x 2 grid, so arrow keys, Tab and
   * screen readers treat it as one radio group. A fractional stored value (6.5 from a
   * device) checks nothing but still shows in the caption.
   */
  let {
    value = $bindable(null),
    legend = 'How hard was it?',
    optional = false,
    clearable = false,
    disabled = false,
    compact = false,
    legendHidden = false
  }: {
    value?: number | null;
    legend?: string;
    /** Adds "(optional)" to the legend, as in the activity form. */
    optional?: boolean;
    /** Shows a Clear link while a value is picked. */
    clearable?: boolean;
    disabled?: boolean;
    /** Shorter cells, one row of ten from the sm breakpoint: for inline prompts. */
    compact?: boolean;
    /** Keeps the legend for screen readers only, when the question is already on screen. */
    legendHidden?: boolean;
  } = $props();

  const uid = $props.id();
  const name = `rpe-${uid}`;
</script>

<fieldset class="m-0 p-0 border-0 min-w-0" {disabled}>
  <legend class={legendHidden ? 'sr-only' : 'block p-0 text-[11px] text-text2 mb-1'}>
    {legend}{#if optional}{' '}<span class="opacity-60">(optional)</span>{/if}
  </legend>
  <div class="grid gap-2 {compact ? 'grid-cols-5 sm:grid-cols-10' : 'grid-cols-5'}">
    {#each RPE_VALUES as v (v)}
      {@const on = value === v}
      <label
        class="{compact ? 'h-10' : 'h-11'} flex items-center justify-center rounded-[10px] border font-mono text-[15px] tabular-nums transition-colors has-[:focus-visible]:outline has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-offset-1 has-[:focus-visible]:outline-blue {on
          ? 'bg-blue border-blue text-on-accent'
          : 'bg-bg3 border-border text-text1 hover:border-popover-border hover:text-text0'} {disabled ? 'opacity-50 cursor-not-allowed' : 'cursor-pointer'}"
      >
        <input
          type="radio"
          class="sr-only"
          {name}
          value={v}
          checked={on}
          aria-label="{v}, {rpeLabel(v).toLowerCase()}"
          onchange={() => (value = v)}
        />
        {v}
      </label>
    {/each}
  </div>
  <div class="mt-2 flex justify-between items-baseline gap-3 min-h-5">
    <span class="text-[12px] tabular-nums {value != null ? 'text-text1' : 'text-text2'}" aria-live="polite">
      {value != null ? `${formatRpe(value)} · ${rpeLabel(value)}` : '1 Very easy · 10 Max'}
    </span>
    {#if clearable && value != null}
      <button
        type="button"
        class="p-0 border-0 bg-transparent text-[12px] text-text2 cursor-pointer hover:text-text0 focus-visible:outline focus-visible:outline-2 focus-visible:outline-blue rounded"
        onclick={() => (value = null)}
      >Clear</button>
    {/if}
  </div>
</fieldset>
