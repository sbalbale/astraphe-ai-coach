<!--
  Garmin attribution for a screen (Garmin brand guidelines): "Garmin [device model]" beside the
  screen's title when the data shown came from Garmin (`source`) or is derived partly from it
  (`derived`: scores, load, AI insights). Shows nothing when neither applies.

  `placement="header"` (default): puts it in the layout's page-header eyebrow
  ("Fri 01 · Garmin Forerunner 965") for as long as this is mounted, and renders nothing here.
  `placement="inline"`: renders it here, as a quiet line, for screens without that header.
-->
<script lang="ts">
  import GarminAttribution from './GarminAttribution.svelte';
  import { claimGarminHeader } from '$lib/stores/garminHeader.svelte';

  interface Props {
    source?: boolean;
    derived?: boolean;
    /** The device name; undefined = the connection's device model. */
    device?: string | null;
    placement?: 'header' | 'inline';
    class?: string;
  }

  let { source = false, derived: isDerived = false, device = undefined, placement = 'header', class: className = '' }: Props = $props();

  const show = $derived(source || isDerived);

  $effect(() => {
    if (placement !== 'header' || !show) return;
    return claimGarminHeader(device);
  });
</script>

{#if placement === 'inline' && show}
  <p class="m-0 font-mono text-[11px] text-text2 {className}" data-testid="garmin-data-notes"><GarminAttribution {device} /></p>
{/if}
