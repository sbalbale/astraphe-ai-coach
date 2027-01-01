<!--
  Garmin attribution for a screen (Garmin brand guidelines), beside the screen's title:
  "Garmin [device model]" when the data shown came from Garmin (`source`), else "Derived in part
  from Garmin data" when its numbers (scores, load, trends) build on Garmin data (`derived`).
  Shows nothing when neither applies.

  `placement="header"` (default): puts it in the layout's page-header eyebrow
  ("Fri 01 · Garmin Forerunner 965") for as long as this is mounted, and renders nothing here.
  `placement="inline"`: renders it here, as a quiet line, for screens without that header.
-->
<script lang="ts">
  import GarminHeaderLabel from './GarminHeaderLabel.svelte';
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

  // Only views showing data straight from Garmin get the label; views whose numbers merely
  // build on Garmin data (scores, load, trends) show none (product decision, 2027-01-01).
  const show = $derived(source);

  $effect(() => {
    if (placement !== 'header' || !show) return;
    return claimGarminHeader({ device, derivedOnly: !source });
  });
</script>

{#if placement === 'inline' && show}
  <p class="m-0 font-mono text-[11px] text-text2 {className}" data-testid="garmin-data-notes"><GarminHeaderLabel {source} {device} /></p>
{/if}
