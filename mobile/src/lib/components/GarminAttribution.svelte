<!--
  Attribution for data that came from Garmin (Garmin Connect Developer Program brand
  guidelines). `source` (default): "Garmin [device model]" when the device is known, else
  "Garmin". Pass `device` for a workout (its `device_name`); leave it out on health screens
  to use the connection's device model (GET /v1/sync/garmin/connection). `derived`: the note
  for scores and coach views built partly from Garmin data.
-->
<script lang="ts">
  import { garminConnection } from '$lib/stores/garminConnection.svelte';
  import { GARMIN_DERIVED_NOTE, garminAttributionLabel } from '$lib/utils/garminConnect';

  interface Props {
    /** The device name; undefined = the connection's device model. */
    device?: string | null;
    variant?: 'source' | 'derived';
    class?: string;
  }

  let { device = undefined, variant = 'source', class: className = '' }: Props = $props();

  const useConnection = $derived(variant === 'source' && device === undefined);
  $effect(() => {
    if (useConnection) void garminConnection.load();
  });
  const label = $derived(
    variant === 'derived'
      ? GARMIN_DERIVED_NOTE
      : garminAttributionLabel(useConnection ? garminConnection.deviceModel : device)
  );
</script>

<span class="inline-flex items-center gap-1 text-[12px] text-text2 {className}" data-testid={variant === 'derived' ? 'garmin-derived-note' : 'garmin-attribution'}>
  <span aria-hidden="true" class="w-1.5 h-1.5 shrink-0 rounded-full bg-[#007AC3]"></span>{label}
</span>
