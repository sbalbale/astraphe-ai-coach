<!--
  " · Garmin [device model]" on the end of a card's title or label, for a card whose data came
  from Garmin (Garmin brand guidelines: the attribution sits with the data view's heading).
  Quiet small mono text in text2, on the title's line; renders nothing when `show` is false.
  Pass `device` for a workout (its `device_name`); leave it out for health data to use the
  connection's device model.
-->
<script lang="ts">
  import GarminAttribution from './GarminAttribution.svelte';

  interface Props {
    show: boolean;
    /** The device name; undefined = the connection's device model. */
    device?: string | null;
    class?: string;
  }

  let { show, device = undefined, class: className = '' }: Props = $props();
</script>

<!-- The space before the dot (in the suffix's small size) is where a long title wraps; the dot and name stay together. -->
{#if show}<span class="font-mono font-normal text-[11px] leading-none tracking-normal text-text2 {className}" data-testid="garmin-suffix">{' '}<span class="whitespace-nowrap">·&nbsp;<GarminAttribution {device} /></span></span>{/if}
