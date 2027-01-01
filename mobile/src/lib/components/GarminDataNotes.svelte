<!--
  The Garmin attribution line a screen shows under Garmin data (Garmin brand guidelines):
  "Garmin [device model]" when the data shown came from Garmin (`source`), and "Insights
  derived in part from Garmin device-sourced data" on derived scores and coach views
  (`derived`). Renders nothing when neither applies.
-->
<script lang="ts">
  import GarminAttribution from './GarminAttribution.svelte';

  interface Props {
    source?: boolean;
    derived?: boolean;
    /** The device name; undefined = the connection's device model. */
    device?: string | null;
    class?: string;
  }

  let { source = false, derived = false, device = undefined, class: className = '' }: Props = $props();
</script>

{#if source || derived}
  <p class="m-0 px-1 flex flex-wrap items-center gap-x-3 gap-y-1 {className}" data-testid="garmin-data-notes">
    {#if source}<GarminAttribution {device} />{/if}
    {#if derived}<GarminAttribution variant="derived" />{/if}
  </p>
{/if}
