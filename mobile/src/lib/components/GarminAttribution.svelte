<!--
  Attribution for data that came from Garmin (Garmin Connect Developer Program brand
  guidelines): "Garmin [device model]" when the device is known, else "Garmin".
-->
<script lang="ts">
  import { garminAttributionLabel } from '$lib/utils/garminConnect';

  interface Props {
    device?: string | null;
    class?: string;
  }

  let { device = null, class: className = '' }: Props = $props();
  const label = $derived(garminAttributionLabel(device));
</script>

<span class="inline-flex items-center gap-1 text-[12px] text-text2 {className}" data-testid="garmin-attribution">
  <span aria-hidden="true" class="w-1.5 h-1.5 rounded-full bg-[#007AC3]"></span>{label}
</span>
