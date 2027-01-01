<!--
  The Garmin part of a header eyebrow: "Garmin [device]" when the view's data came from Garmin
  (`source`), else "Derived in part from Garmin data" when its numbers only build on Garmin data.
-->
<script lang="ts">
  import GarminAttribution from './GarminAttribution.svelte';
  import { GARMIN_DERIVED_LABEL } from '$lib/utils/garminConnect';

  let { source, device = undefined }: { source: boolean; device?: string | null } = $props();
</script>

{#if source}<GarminAttribution {device} />{:else}<span data-testid="garmin-derived-label">{GARMIN_DERIVED_LABEL}</span>{/if}
