<!--
  "Garmin [device model]" (or "Garmin" when the model isn't known), for data that came from
  Garmin (Garmin Connect Developer Program brand guidelines). Plain text that takes the font
  and colour of where it sits (a header eyebrow, an activity's meta line). Pass `device` for a
  workout (its `device_name`); leave it out on health screens to use the connection's device
  model (GET /v1/sync/garmin/connection).
-->
<script lang="ts">
  import { garminConnection } from '$lib/stores/garminConnection.svelte';
  import { garminAttributionLabel } from '$lib/utils/garminConnect';

  interface Props {
    /** The device name; undefined = the connection's device model. */
    device?: string | null;
    class?: string;
  }

  let { device = undefined, class: className = '' }: Props = $props();

  const useConnection = $derived(device === undefined);
  $effect(() => {
    if (useConnection) void garminConnection.load();
  });
  const label = $derived(garminAttributionLabel(useConnection ? garminConnection.deviceModel : device));
</script>

<span class={className} data-testid="garmin-attribution">{label}</span>
