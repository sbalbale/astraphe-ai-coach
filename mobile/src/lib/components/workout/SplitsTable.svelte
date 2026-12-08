<script lang="ts">
  /**
   * Splits / laps table for one workout (phone Laps tab and the wide Splits card). Units live
   * in the column headers. When the rows are the workout's laps, a row is a tap target that
   * selects that lap in the lap strip (the strip's bars get thin with many laps).
   */
  import type { ActivitySplit } from '$lib/utils/lapSplits';
  import type { Units } from '$lib/utils/units';
  import { splitColumnLabels, splitDistance, splitPace, splitSpeed, splitSwimPace, splitTime } from '$lib/utils/trainingFormat';

  let {
    splits,
    sport,
    units,
    selectable = false,
    selected = $bindable(null),
    onselect,
  }: {
    splits: ActivitySplit[];
    sport: string;
    units: Units;
    /** Rows map one-to-one onto the lap strip's laps. */
    selectable?: boolean;
    selected?: number | null;
    onselect?: (index: number | null) => void;
  } = $props();

  const cols = $derived(splitColumnLabels(units, sport));
  const swim = $derived(['swim', 'swimming'].includes(String(sport).toLowerCase()));
  const showWatts = $derived(splits.some((r) => Number(r.average_watts) > 0));

  function pick(i: number) {
    selected = selected === i ? null : i;
    onselect?.(selected);
  }
</script>

<div class="w-full overflow-x-auto">
  <table class="w-full border-collapse text-[13px]">
    <thead>
      <tr class="text-right font-mono text-[11px] text-text2">
        <th scope="col" class="py-1.5 text-left font-normal">Lap</th>
        <th scope="col" class="font-normal">Time</th>
        <th scope="col" class="font-normal">{cols.distance}</th>
        <th scope="col" class="font-normal">{cols.rate}</th>
        <th scope="col" class="font-normal">HR</th>
        {#if showWatts}<th scope="col" class="font-normal">Watts</th>{/if}
      </tr>
    </thead>
    <tbody>
      {#each splits as r, i (r.split_number)}
        <tr
          class="relative border-t border-border text-right font-mono text-xs tabular-nums {selectable && selected === i
            ? 'bg-bg3'
            : ''} {selectable ? 'hover:bg-bg3/60' : ''}"
        >
          <th scope="row" class="{selectable ? 'py-3' : 'py-2'} text-left font-sans font-medium">
            {#if selectable}
              <!-- Stretched over the whole row, so any part of it is the tap target. -->
              <button
                type="button"
                class="border-0 bg-transparent p-0 pl-1 text-left font-sans font-medium text-text0 cursor-pointer before:absolute before:inset-0 before:content-[''] focus-visible:outline-none focus-visible:before:outline focus-visible:before:outline-2 focus-visible:before:-outline-offset-2 focus-visible:before:outline-blue"
                aria-label="Lap {r.split_number}, show detail"
                aria-pressed={selected === i}
                onclick={() => pick(i)}
              >{r.split_number}</button>
            {:else}
              {r.split_number}
            {/if}
          </th>
          <td>{splitTime(r.elapsed_time)}</td>
          <td>{splitDistance(r.distance, units, sport)}</td>
          <td>{swim ? splitPace(splitSwimPace(r, units)) : cols.usePace ? splitPace(r.pace_seconds) : splitSpeed(r, units)}</td>
          <td class="text-text1">{r.average_heartrate ? Math.round(r.average_heartrate) : '—'}</td>
          {#if showWatts}<td class="pr-1">{Number(r.average_watts) > 0 ? Math.round(Number(r.average_watts)) : '—'}</td>{/if}
        </tr>
      {/each}
    </tbody>
  </table>
</div>
