<script lang="ts">
  import { Capacitor } from '@capacitor/core';
  /** One notification type: switch, description, where it opens, timing and channels. */
  import ToggleSwitch from '$lib/components/ToggleSwitch.svelte';
  import { NOTIFICATION_OPTIONS, type NotificationTypePrefs } from '$lib/notificationSettings';
  import { showEmailComingSoon, type TypeMeta } from '$lib/utils/notificationUi';

  let {
    meta,
    prefs,
    first = false,
    disabled = false,
    ontoggle,
    onoption,
    onchannel
  }: {
    meta: TypeMeta;
    prefs: NotificationTypePrefs;
    first?: boolean;
    disabled?: boolean;
    ontoggle: () => void;
    onoption: (value: string) => void;
    onchannel: (channel: 'push' | 'email') => void;
  } = $props();

  const opts = $derived(NOTIFICATION_OPTIONS[meta.id]);
  // No "coming soon" chip in the iOS app (App Store guideline 2.1); the web keeps it.
  const showEmailSoon = $derived(showEmailComingSoon(meta.id, Capacitor.isNativePlatform()));

  const chip = (on: boolean, dis = false) =>
    `min-h-9 px-3 rounded-[10px] text-[12px] font-medium ${
      dis
        ? 'bg-transparent border border-dashed border-popover-border text-text3 cursor-default'
        : on
          ? 'bg-accent-surface border border-blue text-text0 cursor-pointer'
          : 'bg-transparent border border-popover-border text-text2 cursor-pointer'
    }`;
</script>

<div class="flex flex-col py-3.5 {first ? '' : 'border-t border-rail-border'}">
  <div class="flex items-start gap-3.5">
    <span class="flex-1 flex flex-col gap-1 min-w-0">
      <span id="np-{meta.id}" class="text-[15px] font-medium">{meta.name}</span>
      <span class="text-[12px] leading-[1.45] text-text2">{meta.desc}</span>
      <span class="font-mono text-[11px] text-text3">Opens → {meta.opens}</span>
    </span>
    <ToggleSwitch label={meta.name} checked={prefs.on} {disabled} onchange={ontoggle} />
  </div>
  {#if prefs.on}
    <div class="flex flex-col gap-2 pt-2.5">
      {#if opts}
        <div class="flex items-center gap-2.5">
          <span class="w-14 shrink-0 text-[12px] text-text2">{opts.label}</span>
          <div role="radiogroup" aria-label="{meta.name}: {opts.label}" class="flex-1 flex gap-1 flex-wrap">
            {#each opts.values as [value, label] (value)}
              <button type="button" role="radio" aria-checked={prefs.opt === value} {disabled} class={chip(prefs.opt === value)} onclick={() => onoption(value)}>{label}</button>
            {/each}
          </div>
        </div>
      {/if}
      <div class="flex items-center gap-2.5">
        <span class="w-14 shrink-0 text-[12px] text-text2">Send by</span>
        <div role="group" aria-label="{meta.name}: channels" class="flex-1 flex gap-1 flex-wrap">
          <!-- Push is the channel that delivers: turning it off turns this notification off. -->
          <button type="button" aria-pressed={prefs.push} {disabled} class={chip(prefs.push)} title={prefs.push ? 'Turning push off turns this notification off' : undefined} onclick={() => onchannel('push')}>Push</button>
          <!-- Email isn't sent yet; only types that will support it show the chip. -->
          {#if showEmailSoon}<span class="inline-flex items-center {chip(false, true)}">Email · coming soon</span>{/if}
        </div>
      </div>
    </div>
  {/if}
</div>
