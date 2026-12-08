<script lang="ts">
  import type { ActivityLap, ZoneDef } from '$lib/services/activityService';
  import {
    bpmToHrZone,
    canonicalHrZoneShortName,
    hrZoneColorForBpm,
  } from '$lib/hrZoneDisplay';
  import {
    coercePaceSport,
    formatPaceWithSuffix,
    formatSpeedFromMps,
    paceSecondsFromVelocity,
    type Units,
  } from '$lib/utils/paceChart';
  import { formatSegmentDistance } from '$lib/utils/units';

  let {
    laps,
    sport,
    zones = [],
    measurementUnits = 'metric',
  }: {
    laps: ActivityLap[];
    sport: string;
    zones?: ZoneDef[];
    measurementUnits?: Units;
  } = $props();

  let selectedLap = $state<number | null>(null);

  function lapBarColor(bpm: number | null): string {
    return hrZoneColorForBpm(zones, bpm);
  }

  function lapZoneDescription(bpm: number | null): string {
    if (bpm == null || !Number.isFinite(bpm)) return 'No HR data';
    const z = bpmToHrZone(zones, bpm);
    if (z === 0) return zones.length ? 'Outside defined zones' : 'Add HR zones in training settings';
    const canon = canonicalHrZoneShortName(z);
    if (canon) return `Z${z} · ${canon}`;
    const def = zones.find((x) => x.zone === z);
    return def?.name ? `Z${z} · ${def.name}` : `Z${z}`;
  }

  function lapAriaLabel(lap: ActivityLap, i: number): string {
    // Position, not lap_index: Garmin numbers laps from 0, Strava from 1.
    const n = i + 1;
    const hr = lap.average_heartrate;
    if (hr == null || !Number.isFinite(hr)) return `Lap ${n}, no average HR`;
    return `Lap ${n}, average ${Math.round(hr)} bpm, ${lapZoneDescription(hr)}`;
  }

  // The strip always fits its card: gaps tighten as laps pile up, and each bar's minimum
  // width is capped at an even share of what's left, so the minimums can never sum past
  // the container (56 laps on a 308px phone card used to run ~470px off the edge).
  const gapPx = $derived(laps.length > 40 ? 1 : laps.length > 20 ? 2 : 4);
  const barMinWidth = $derived(
    `min(10px, calc((100% - ${(laps.length - 1) * gapPx}px) / ${Math.max(laps.length, 1)}))`
  );

  function formatLapPaceOrSpeed(lap: ActivityLap): string {
    const v = lap.average_speed;
    if (v == null || v <= 0) return '—';
    const kind = coercePaceSport(sport);
    if (kind === 'row' || kind === 'run') {
      const sec = paceSecondsFromVelocity(v, sport, measurementUnits);
      return formatPaceWithSuffix(sec, sport, measurementUnits);
    }
    return formatSpeedFromMps(v, measurementUnits);
  }

  function formatDuration(sec: number): string {
    const m = Math.floor(sec / 60);
    const s = Math.round(sec % 60);
    return `${m}:${String(s).padStart(2, '0')}`;
  }

  const labelIndices = $derived.by(() => {
    if (laps.length <= 3) return laps.map((_, i) => i);
    const mid = Math.floor(laps.length / 2);
    return [0, mid, laps.length - 1];
  });
</script>

{#if laps.length >= 2}
  <div class="flex min-w-0 flex-col gap-3">
    <div class="flex items-baseline justify-between gap-2">
      <h2 class="m-0 font-display font-normal text-[22px]">Laps</h2>
      <span class="font-mono text-[11px] text-text2">{laps.length} laps · tap for detail</span>
    </div>

    <div role="group" aria-label="Lap strip, colored by heart-rate zone" class="flex h-10 w-full min-w-0" style="gap: {gapPx}px;">
      {#each laps as lap, i (lap.lap_index ?? i)}
        <!-- Selection is an inset outline: a border would force a 4px floor on thin bars. -->
        <button
          type="button"
          class="h-10 cursor-pointer border-0 p-0 {laps.length > 40 ? 'rounded-sm' : 'rounded-md'} {selectedLap === i ? 'outline outline-2 -outline-offset-2 outline-text0' : ''}"
          style="flex: {Math.max(Number(lap.elapsed_time) || 0, 1)} 1 0; min-width: {barMinWidth}; background: {lapBarColor(lap.average_heartrate)}; opacity: {selectedLap === null || selectedLap === i ? 1 : 0.4};"
          aria-label={lapAriaLabel(lap, i)}
          aria-pressed={selectedLap === i}
          onclick={() => (selectedLap = selectedLap === i ? null : i)}
        ></button>
      {/each}
    </div>

    <div aria-hidden="true" class="flex justify-between font-mono text-[11px] text-text2">
      {#each labelIndices as idx (idx)}<span>{idx + 1}</span>{/each}
    </div>

    {#if selectedLap != null}
      {@const lap = laps[selectedLap]}
      {@const zone = lap.average_heartrate != null && Number.isFinite(lap.average_heartrate) ? bpmToHrZone(zones, lap.average_heartrate) : 0}
      <div class="grid grid-cols-[auto_repeat(4,minmax(0,1fr))] items-end gap-2 rounded-[14px] bg-bg3 p-3">
        <span class="flex flex-col gap-0.5"><span class="text-[11px] text-text2">Lap</span><span class="font-display text-2xl leading-none">{selectedLap + 1}</span></span>
        <span class="flex min-w-0 flex-col gap-0.5"><span class="text-[11px] text-text2">Duration</span><span class="truncate text-[13px] font-medium tabular-nums">{formatDuration(lap.elapsed_time ?? 0)}</span></span>
        <span class="flex min-w-0 flex-col gap-0.5"><span class="text-[11px] text-text2">Distance</span><span class="truncate text-[13px] font-medium tabular-nums">{formatSegmentDistance(lap.distance, measurementUnits, sport)}</span></span>
        <span class="flex min-w-0 flex-col gap-0.5"><span class="text-[11px] text-text2">Avg HR</span><span class="truncate text-[13px] font-medium tabular-nums">{#if lap.average_heartrate != null}{Math.round(lap.average_heartrate)}{' '}<span class="text-[11px] font-normal text-text2">bpm</span>{:else}—{/if}</span></span>
        <span class="flex min-w-0 flex-col gap-0.5" title={lapZoneDescription(lap.average_heartrate)}><span class="text-[11px] text-text2">HR zone</span><span class="text-[13px] font-medium" style="color: {zone > 0 ? lapBarColor(lap.average_heartrate) : 'var(--text2)'}">{zone > 0 ? 'Z' + zone : '—'}</span></span>
      </div>
    {/if}
  </div>
{/if}
