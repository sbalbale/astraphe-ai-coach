<script lang="ts">
  import type { Snippet } from 'svelte';
  import type { HTMLInputAttributes } from 'svelte/elements';
  import { keyboardDefaults } from '$lib/keyboard';
  import { MIN_PASSWORD_LENGTH } from '$lib/utils/passwordStrength';

  /** Labelled input in the auth / settings style: label above, 56px field, sky focus border. */
  let {
    id,
    label,
    value = $bindable(''),
    hint,
    labelAside,
    mono = false,
    class: className = '',
    ...rest
  }: {
    id: string;
    label: string;
    value?: string | number | null;
    hint?: string;
    labelAside?: Snippet;
    mono?: boolean;
    class?: string;
  } & Omit<HTMLInputAttributes, 'value' | 'id' | 'class'> = $props();

  // The right keyboard and autofill for the field's type (email keyboard, no capitals or
  // autocorrect in emails and passwords; iCloud Keychain's suggested password meets our
  // minimum). Anything the caller passes wins.
  const defaults = $derived({
    ...keyboardDefaults(rest.type, rest.autocomplete),
    ...(String(rest.autocomplete ?? '').includes('new-password')
      ? { passwordrules: `minlength: ${MIN_PASSWORD_LENGTH};` }
      : {})
  });
</script>

<div class={className}>
  <div class="flex items-baseline justify-between mb-2">
    <label for={id} class="text-[14px] text-text2">
      {label}
      {#if hint}<span class="block text-text2/80 text-[13px] mt-0.5">{hint}</span>{/if}
    </label>
    {#if labelAside}{@render labelAside()}{/if}
  </div>
  <input
    {id}
    bind:value
    {...defaults}
    {...rest}
    class="w-full h-14 px-5 bg-bg2 border border-border rounded-[18px] text-text0 text-[16px] outline-none transition-colors placeholder:text-text2/70 focus:border-blue {mono ? 'font-mono' : ''}"
  />
</div>
