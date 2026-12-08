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
    selectedLap = $bindable(null),
  }: {
    laps: ActivityLap[];
    sport: string;
    zones?: ZoneDef[];
    measurementUnits?: Units;
    /** Index into `laps` (bindable, so the parent can keep it across tabs and select from the splits table). */
    selectedLap?: number | null;
  } = $props();

  // Bars can be a few px wide (56 laps on a phone), so the whole strip is the target:
  // press and slide along it, and the lap under the pointer is shown.
  let stripEl = $state<HTMLDivElement | null>(null);
  let scrubbing = false;
  let scrubMoved = false;
  let scrubStartX = 0;

  function lapIndexAt(clientX: number): number | null {
    if (!stripEl) return null;
    const bars = stripEl.querySelectorAll<HTMLElement>('[data-lap]');
    let best: number | null = null;
    let bestDist = Infinity;
    bars.forEach((el, i) => {
      const r = el.getBoundingClientRect();
      const d = clientX < r.left ? r.left - clientX : clientX > r.right ? clientX - r.right : 0;
      if (d < bestDist) {
        bestDist = d;
        best = i;
      }
    });
    return best;
  }

  function onStripPointerDown(e: PointerEvent) {
    if (e.button !== 0) return;
    scrubbing = true;
    scrubMoved = false;
    scrubStartX = e.clientX;
  }

  function onStripPointerMove(e: PointerEvent) {
    if (!scrubbing) return;
    if (!scrubMoved && Math.abs(e.clientX - scrubStartX) < 6) return;
    if (!scrubMoved) {
      scrubMoved = true;
      try {
        stripEl?.setPointerCapture(e.pointerId);
      } catch {
        /* pointer already gone */
      }
    }
    const i = lapIndexAt(e.clientX);
    if (i != null) selectedLap = i;
  }

  function onStripPointerUp(e: PointerEvent) {
    if (!scrubbing) return;
    scrubbing = false;
    if (scrubMoved) return;
    // A tap: the nearest bar, so a tap in a 1 px gap or beside a thin bar still lands.
    const i = lapIndexAt(e.clientX);
    if (i != null) selectedLap = selectedLap === i ? null : i;
  }

  function onLapClick(e: MouseEvent, i: number) {
    // Pointer taps are handled on the strip; this is the keyboard (Enter / Space) path.
    if (e.detail !== 0) return;
    selectedLap = selectedLap === i ? null : i;
  }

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
      <span class="font-mono text-[11px] text-text2">{laps.length} laps · {laps.length > 20 ? 'tap or slide for detail' : 'tap for detail'}</span>
    </div>

    <div
      role="group"
      aria-label="Lap strip, colored by heart-rate zone"
      bind:this={stripEl}
      class="-my-2 flex h-14 w-full min-w-0 items-center py-2 touch-pan-y select-none"
      style="gap: {gapPx}px;"
      onpointerdown={onStripPointerDown}
      onpointermove={onStripPointerMove}
      onpointerup={onStripPointerUp}
      onpointercancel={() => (scrubbing = false)}
    >
      {#each laps as lap, i (lap.lap_index ?? i)}
        <!-- Selection is an inset outline: a border would force a 4px floor on thin bars. -->
        <button
          type="button"
          data-lap={i}
          class="h-10 cursor-pointer border-0 p-0 {laps.length > 40 ? 'rounded-sm' : 'rounded-md'} {selectedLap === i ? 'outline outline-2 -outline-offset-2 outline-text0' : ''}"
          style="flex: {Math.max(Number(lap.elapsed_time) || 0, 1)} 1 0; min-width: {barMinWidth}; background: {lapBarColor(lap.average_heartrate)}; opacity: {selectedLap === null || selectedLap === i ? 1 : 0.4};"
          aria-label={lapAriaLabel(lap, i)}
          aria-pressed={selectedLap === i}
          onclick={(e) => onLapClick(e, i)}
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
