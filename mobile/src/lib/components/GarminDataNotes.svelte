<!--
  Garmin attribution for a screen whose data came from Garmin (`source`; Garmin brand
  guidelines): "Garmin [device model]" beside the screen's title. Shows nothing otherwise, and
  nothing for numbers that only build on Garmin data (scores, load, trends).

  `placement="header"` (default): appends it to the layout's page-header eyebrow
  ("Fri 01 · Garmin Forerunner 965") for as long as this is mounted, and renders nothing here.
  Only for pages that have an eyebrow: the layout never adds an eyebrow line just for Garmin,
  so pages without one put it in their card titles (GarminSuffix).
  `placement="inline"`: renders it here, as a quiet line, for screens without that header.
-->
<script lang="ts">
  import GarminAttribution from './GarminAttribution.svelte';
  import { claimGarminHeader } from '$lib/stores/garminHeader.svelte';

  interface Props {
    source?: boolean;
    /** The device name; undefined = the connection's device model. */
    device?: string | null;
    placement?: 'header' | 'inline';
    class?: string;
  }

  let { source = false, device = undefined, placement = 'header', class: className = '' }: Props = $props();

  $effect(() => {
    if (placement !== 'header' || !source) return;
    return claimGarminHeader({ device });
  });
</script>

{#if placement === 'inline' && source}
  <p class="m-0 font-mono text-[11px] text-text2 {className}" data-testid="garmin-data-notes"><GarminAttribution {device} /></p>
{/if}
