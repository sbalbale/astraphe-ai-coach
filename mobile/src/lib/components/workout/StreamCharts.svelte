<script lang="ts">
  import { axisMinuteLabel, durationTile, splitTime } from '$lib/utils/trainingFormat';
  import * as d3 from 'd3';
  import { slide } from 'svelte/transition';
  import {
    cadenceChartTitle,
    cadenceUnitLabel,
    clampPaceSeries,
    coercePaceSport,
    formatPaceAxisTick,
    formatPaceSeconds,
    formatPaceWithSuffix,
    invertedPaceYScale,
    paceChartTitle,
    paceDistanceSuffix,
    paceSecondsFromVelocity,
    speedFromMps,
    speedUnitLabel,
    supportsPaceChart,
    type Units,
  } from '$lib/utils/paceChart';
  import {
    elevationFromMeters,
    elevationUnitLabel,
    formatElevationMeters,
  } from '$lib/utils/units';

  const MIN_SELECTION_SAMPLES = 10;
  const AXIS_TICK_EPSILON = 1e-6;
  const X_AXIS_LABEL_CHAR_PX = 5.5;
  const X_AXIS_LABEL_GAP_PX = 4;
  const METERS_PER_MILE = 1609.344;

  const STREAM_COLORS = {
    heartrate: 'var(--red)',
    pace: 'var(--teal)',
    speed: 'var(--sky)',
    power: 'var(--amber)',
    cadence: 'var(--violet)',
    elevation: 'var(--green)',
  } as const;

  interface Zone {
    zone: number;
    min_bpm: number;
    max_bpm: number;
  }

  interface RangeStats {
    durationSecs: number;
    distanceM: number | null;
    avgHr: number | null;
    maxHr: number | null;
    avgPace: string | null;
    avgWatts: number | null;
    avgCadence: number | null;
    elevGain: number | null;
  }

  let {
    streams,
    laps = [],
    sport = '',
    zones = [],
    measurementUnits = 'metric',
    avgHr = null,
    maxHr = null,
    movingSecs = null,
  }: {
    streams: any;
    laps?: any[];
    sport?: string;
    zones?: Zone[];
    measurementUnits?: Units;
    /** The workout's own average and max HR (the header's numbers). The stored stream can miss
     *  samples the device counted, so its own average and peak read a few bpm off the header. */
    avgHr?: number | null;
    maxHr?: number | null;
    /** The workout's moving time: when the stream runs a minute or more past it, the charts
     *  (which run on elapsed time) say so. */
    movingSecs?: number | null;
  } = $props();

  const zonesSorted = $derived(
    [...zones].sort((a, b) => a.zone - b.zone)
  );

  function getZone(bpm: number): number {
    if (!zonesSorted.length) return 0;
    for (const z of zonesSorted) {
      if (bpm >= z.min_bpm && bpm < z.max_bpm) return z.zone;
    }
    const last = zonesSorted[zonesSorted.length - 1];
    if (last && bpm >= last.min_bpm) return last.zone;
    return 0;
  }

  /** Extra top space so the unit label clears the uppermost y-axis tick (pace/HRV labels need ~12px). */
  const MARGIN = { top: 24, right: 8, bottom: 24, left: 40 };
  const CHART_H = 100;
  const svgH = CHART_H + MARGIN.top + MARGIN.bottom;

  type ChartId = 'hr' | 'pace' | 'speed' | 'cadence' | 'power' | 'elev';

  type ChartModel = {
    id: ChartId;
    title: string;
    unitLabel: string;
    color: string;
    gradientId: string;
    yScale: d3.ScaleLinear<number, number>;
    yTickFormat: (v: d3.NumberValue) => string;
    areaPath: string | null;
    linePath: string | null;
    fillHrArea: boolean;
    stats: {
      subtitle: string;
      hoverLine: (idx: number) => string;
    };
  };

  let chartWidth = $state(300);
  let chartInteractionEl: HTMLDivElement | undefined = $state();
  let hoveredIdx = $state<number | null>(null);
  let hoveredX = $state<number | null>(null);

  let selStartIdx = $state<number | null>(null);
  let selEndIdx = $state<number | null>(null);
  let isDragging = $state(false);
  let dragStartIdx: number | null = null;
  /** Chart row where the user started or is adjusting the selection */
  let interactionChartId = $state<ChartId | null>(null);

  // Single-finger touch scrubbing state
  let touchStartX: number | null = null;
  let touchStartY: number | null = null;
  let isTouchScrubbing = $state(false);
  /** One finger down on a chart and not moved yet: lifting it is a tap, which clears the selection. */
  let tapCandidate = false;

  /** Touch screens select with two fingers (one finger scrubs the crosshair). */
  const coarsePointer =
    typeof window !== 'undefined' && typeof window.matchMedia === 'function'
      ? window.matchMedia('(pointer: coarse)').matches
      : false;
  const selectHint = coarsePointer ? 'Use two fingers to select a range' : 'Drag to select a range';
  const clearHint = coarsePointer ? 'tap to clear' : 'click or Esc to clear';

  const hasSelection = $derived(
    selStartIdx !== null &&
      selEndIdx !== null &&
      Math.abs(selEndIdx - selStartIdx) >= MIN_SELECTION_SAMPLES
  );

  let axisXRefs = $state<Partial<Record<ChartId, SVGGElement | undefined>>>({});
  let axisYRefs = $state<Partial<Record<ChartId, SVGGElement | undefined>>>({});

  const ts = $derived(streams?.time_series ?? {});
  const tArr = $derived((ts.time as number[] | undefined) ?? []);
  const hrArr = $derived((ts.heartrate as number[] | undefined) ?? []);
  const velArr = $derived((ts.velocity_smooth as number[] | undefined) ?? []);
  const cadArr = $derived((ts.cadence as number[] | undefined) ?? []);
  const watArr = $derived((ts.watts as number[] | undefined) ?? []);
  const altArr = $derived((ts.altitude as number[] | undefined) ?? []);

  const innerW = $derived(Math.max(1, chartWidth - MARGIN.left - MARGIN.right));
  /** End time in seconds — last index is authoritative for Strava-style streams */
  const tEndSec = $derived(
    Math.max(tArr.length ? (tArr[tArr.length - 1] ?? 0) : 0, d3.max(tArr) ?? 0)
  );
  const xMaxMin = $derived(tEndSec / 60);
  /** "3:32 h" when the charts' elapsed time runs past the header's moving time, else null. */
  const elapsedNote = $derived.by(() => {
    const moving = Number(movingSecs);
    if (!(moving > 0) || tEndSec - moving < 60) return null;
    const t = durationTile(tEndSec);
    return `Elapsed ${t.v}${t.unit ? ` ${t.unit}` : ''}`;
  });

  const xScale = $derived(
    d3.scaleLinear<number>().domain([0, xMaxMin || 1]).range([0, innerW])
  );

  function paceAt(i: number): number | null {
    const v = velArr[i];
    if (v == null || !Number.isFinite(v)) return null;
    return paceSecondsFromVelocity(v, sport, measurementUnits);
  }

  function speedAt(i: number): number | null {
    const v = velArr[i];
    if (v == null || !Number.isFinite(v) || v <= 0) return null;
    return speedFromMps(v, measurementUnits);
  }

  function xAxisLabelWidthPx(label: string): number {
    return label.length * X_AXIS_LABEL_CHAR_PX;
  }

  function xAxisTickMinutes(xMax: number, widthPx: number): number[] {
    if (xMax <= 0) return [0];
    const ticks = d3.ticks(0, xMax, 6).filter((t) => t < xMax - AXIS_TICK_EPSILON);
    const finalLabelWidth = xAxisLabelWidthPx(formatXAxisTickMinute(xMax, xMax));
    const spacedTicks = ticks.filter((tick) => {
      const distanceFromFinalPx = ((xMax - tick) / xMax) * widthPx;
      const requiredSpacingPx =
        xAxisLabelWidthPx(formatXAxisTickMinute(tick, xMax)) / 2 +
        finalLabelWidth +
        X_AXIS_LABEL_GAP_PX;

      return distanceFromFinalPx >= requiredSpacingPx;
    });

    return [...spacedTicks, xMax];
  }

  // The last tick is the stream's last sample, rounded like the header (41:09 reads 41m, not 42m).
  function formatXAxisTickMinute(value: number, _xMax: number): string {
    return axisMinuteLabel(value);
  }

  function plotXFromClientX(clientX: number): number | null {
    const el = chartInteractionEl;
    if (!el || chartWidth <= 0) return null;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0) return null;
    const frac = (clientX - rect.left) / rect.width;
    const svgX = frac * chartWidth;
    return svgX - MARGIN.left;
  }

  function clientXToIndex(clientX: number): number {
    const px = plotXFromClientX(clientX);
    if (px == null || !tArr.length || innerW <= 0) return 0;
    const clamped = Math.max(0, Math.min(innerW, px));
    const t_sec = xScale.invert(clamped) * 60;
    return Math.min(d3.bisectLeft(tArr, t_sec), tArr.length - 1);
  }

  function formatDuration(secs: number): string {
    const m = Math.floor(secs / 60);
    const s = Math.round(secs % 60);
    return `${m}:${String(s).padStart(2, '0')}`;
  }

  function formatRangeDistance(m: number): string {
    if (measurementUnits === 'imperial') {
      return `${(m / METERS_PER_MILE).toFixed(2)} mi`;
    }
    return `${(m / 1000).toFixed(2)} km`;
  }

  function paceDivisorM(): number {
    if (coercePaceSport(sport) === 'row') return 500;
    if (measurementUnits === 'imperial') return METERS_PER_MILE;
    return 1000;
  }

  function clearSelection() {
    selStartIdx = null;
    selEndIdx = null;
    interactionChartId = null;
  }

  let rootEl = $state<HTMLDivElement | null>(null);

  /** A modal or full-screen overlay is open above the charts (not one they sit inside). */
  function overlayAbove(): boolean {
    if (typeof document === 'undefined') return false;
    for (const el of document.querySelectorAll('[aria-modal="true"]')) {
      if (!rootEl || !el.contains(rootEl)) return true;
    }
    return false;
  }

  /**
   * Esc clears a selection first (capture phase, so an enclosing dialog stays open). When a
   * modal or the full-screen map is open above the charts, Esc is theirs and the selection stays.
   */
  function onWindowKeydown(e: KeyboardEvent) {
    if (e.key !== 'Escape' || !hasSelection || e.defaultPrevented) return;
    if (overlayAbove()) return;
    e.preventDefault();
    e.stopPropagation();
    clearSelection();
  }

  /**
   * The selection's figure for one chart, shown in that chart's own subtitle line. It
   * replaces the line in place, so nothing above the charts moves while dragging.
   */
  function selectionLine(id: ChartId): string | null {
    const r = rangeStats;
    if (!r) return null;
    const imperial = measurementUnits === 'imperial';
    switch (id) {
      case 'hr':
        return r.avgHr !== null ? `Avg ${r.avgHr} · Max ${r.maxHr} bpm` : null;
      case 'pace':
        return r.avgPace !== null ? `Avg ${r.avgPace}${paceDistanceSuffix(sport, measurementUnits)}` : null;
      case 'speed': {
        if (r.distanceM === null || r.durationSecs <= 0) return null;
        const mps = r.distanceM / r.durationSecs;
        return `Avg ${imperial ? (mps * 2.23694).toFixed(1) + ' mph' : (mps * 3.6).toFixed(1) + ' km/h'}`;
      }
      case 'power':
        return r.avgWatts !== null ? `Avg ${r.avgWatts} W` : null;
      case 'cadence':
        return r.avgCadence !== null ? `Avg ${r.avgCadence} ${cadenceUnitLabel(sport)}` : null;
      case 'elev':
        return r.elevGain !== null
          ? `Gain +${imperial ? Math.round(r.elevGain * 3.28084) + ' ft' : r.elevGain + ' m'}`
          : null;
    }
    return null;
  }

  /** "12m → 18m", or "0:20 → 1:05" for a range under ten minutes (whole minutes read "0m → 1m"). */
  function selRangeLabel(i0: number, i1: number): string {
    const a = tArr[i0] ?? 0;
    const b = tArr[i1] ?? 0;
    if (b - a < 600) {
      return `${splitTime(a)} → ${splitTime(b)}`;
    }
    return `${Math.round(a / 60)}m → ${Math.round(b / 60)}m`;
  }

  function chartIdAtClientY(clientY: number): ChartId | null {
    const el = chartInteractionEl;
    if (!el) return null;
    for (const row of el.querySelectorAll<HTMLElement>('[data-chart-row]')) {
      const rect = row.getBoundingClientRect();
      if (clientY >= rect.top && clientY <= rect.bottom) {
        return row.dataset.chartId as ChartId;
      }
    }
    return null;
  }

  const overlayStyle = $derived.by(() => {
    if (!hasSelection || !tArr.length || chartWidth <= 0) return null;
    const x0 = MARGIN.left + xScale(tArr[selStartIdx!] / 60);
    const x1 = MARGIN.left + xScale(tArr[selEndIdx!] / 60);
    const leftPct = ((x0 / chartWidth) * 100).toFixed(3);
    const widthPct = (((x1 - x0) / chartWidth) * 100).toFixed(3);
    return `left: ${leftPct}%; width: ${widthPct}%;`;
  });

  const rangeStats = $derived.by((): RangeStats | null => {
    if (!hasSelection) return null;

    const timeArr = (ts.time as number[] | undefined) ?? [];
    const hrStream = (ts.heartrate as (number | null)[] | undefined) ?? [];
    const distArr = (ts.distance as number[] | undefined) ?? [];
    const wattsStream = (ts.watts as (number | null)[] | undefined) ?? [];
    const cadenceStream = (ts.cadence as (number | null)[] | undefined) ?? [];
    const altStream = (ts.altitude as (number | null)[] | undefined) ?? [];
    const movingArr = (ts.moving as (boolean | null)[] | undefined) ?? [];

    const i0 = selStartIdx!;
    const i1 = selEndIdx!;

    const durationSecs = timeArr.length
      ? (timeArr[Math.min(i1, timeArr.length - 1)] ?? 0) -
        (timeArr[Math.max(i0, 0)] ?? 0)
      : i1 - i0;

    const distanceM = distArr.length
      ? (distArr[Math.min(i1, distArr.length - 1)] ?? 0) -
        (distArr[Math.max(i0, 0)] ?? 0)
      : null;

    function sliceActive<T>(arr: (T | null)[]): T[] {
      const out: T[] = [];
      for (let i = i0; i <= i1 && i < arr.length; i++) {
        const moving = movingArr.length ? movingArr[i] : true;
        if (moving === false) continue;
        const v = arr[i];
        if (v !== null && v !== undefined) out.push(v as T);
      }
      return out;
    }

    const hrSlice = sliceActive(hrStream).filter((v) => (v as number) > 0) as number[];
    const wSlice = sliceActive(wattsStream).filter((v) => (v as number) > 0) as number[];
    const cadSlice = sliceActive(cadenceStream) as number[];

    const avg = (arr: number[]) =>
      arr.length ? arr.reduce((a, b) => a + b, 0) / arr.length : null;

    const avgHr = hrSlice.length ? Math.round(avg(hrSlice)!) : null;
    const maxHr = hrSlice.length ? Math.max(...hrSlice) : null;
    const avgWatts = wSlice.length ? Math.round(avg(wSlice)!) : null;
    const avgCadence = cadSlice.length ? Math.round(avg(cadSlice)!) : null;

    let avgPace: string | null = null;
    if (distanceM != null && distanceM > 0 && durationSecs > 0) {
      const divisor = paceDivisorM();
      const secsPerUnit = durationSecs / (distanceM / divisor);
      avgPace = formatPaceSeconds(secsPerUnit);
    }

    let elevGain: number | null = null;
    if (altStream.length) {
      let gain = 0;
      for (let i = i0 + 1; i <= i1 && i < altStream.length; i++) {
        const prev = altStream[i - 1];
        const curr = altStream[i];
        if (prev !== null && curr !== null && curr > prev) gain += curr - prev;
      }
      elevGain = Math.round(gain);
    }

    return {
      durationSecs,
      distanceM,
      avgHr,
      maxHr,
      avgPace,
      avgWatts,
      avgCadence,
      elevGain,
    };
  });

  function onChartPointerDown(e: PointerEvent) {
    if (e.pointerType === 'touch') return;
    interactionChartId = chartIdAtClientY(e.clientY);
    const idx = clientXToIndex(e.clientX);
    dragStartIdx = idx;
    isDragging = true;
    selStartIdx = idx;
    selEndIdx = idx;
    (e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
  }

  function onChartPointerUpOrCancel(e: PointerEvent) {
    if (isDragging) {
      isDragging = false;
      dragStartIdx = null;
      if (!hasSelection) clearSelection();
    }
    try {
      (e.currentTarget as HTMLElement).releasePointerCapture(e.pointerId);
    } catch {
      /* already released */
    }
  }

  function updateTwoFingerSelection(e: TouchEvent) {
    const midY = (e.touches[0].clientY + e.touches[1].clientY) / 2;
    interactionChartId = chartIdAtClientY(midY) ?? interactionChartId;
    const idxA = clientXToIndex(e.touches[0].clientX);
    const idxB = clientXToIndex(e.touches[1].clientX);
    selStartIdx = Math.min(idxA, idxB);
    selEndIdx = Math.max(idxA, idxB);
  }

  function onTouchStart(e: TouchEvent) {
    // Passive — no preventDefault() here so iOS can start scroll without delay
    if (e.touches.length === 2) {
      tapCandidate = false;
      updateTwoFingerSelection(e);
      return;
    }
    if (e.touches.length === 1) {
      // Only track touches that begin on a chart row — not on the averages bar or other UI
      const target = e.target as Element;
      if (!target.closest('[data-chart-row]')) return;
      touchStartX = e.touches[0].clientX;
      touchStartY = e.touches[0].clientY;
      isTouchScrubbing = false;
      tapCandidate = true;
    }
  }

  function onTouchMove(e: TouchEvent) {
    if (e.touches.length === 2) {
      // 2-finger selection: prevent pinch-zoom and scroll
      e.preventDefault();
      updateTwoFingerSelection(e);
      return;
    }
    if (e.touches.length !== 1) return;

    const touch = e.touches[0];

    if (!isTouchScrubbing) {
      if (touchStartX === null || touchStartY === null) return;
      const dx = Math.abs(touch.clientX - touchStartX);
      const dy = Math.abs(touch.clientY - touchStartY);
      // Wait for 8px of movement and require clearly horizontal before committing
      if (dx < 8 && dy < 8) return;
      tapCandidate = false;
      if (dx > dy * 1.5) {
        isTouchScrubbing = true;
      } else {
        // Vertical intent — let scroll win, stop tracking this gesture
        touchStartX = null;
        touchStartY = null;
        return;
      }
    }

    // Committed to horizontal scrub: block scroll and drive the crosshair
    e.preventDefault();
    const idx = clientXToIndex(touch.clientX);
    hoveredIdx = idx;
    const px = plotXFromClientX(touch.clientX);
    if (px != null && tArr.length && innerW > 0) {
      hoveredX = xScale(tArr[Math.min(idx, tArr.length - 1)] / 60);
    }
  }

  function onTouchEnd(e?: TouchEvent) {
    // A plain tap on a chart clears the selection (two-finger gestures never count).
    if (tapCandidate && (e?.touches.length ?? 0) === 0) {
      tapCandidate = false;
      if (hasSelection) clearSelection();
    }
    if (isTouchScrubbing) {
      isTouchScrubbing = false;
      hoveredIdx = null;
      hoveredX = null;
    }
    touchStartX = null;
    touchStartY = null;
  }

  const chartModels = $derived.by((): ChartModel[] => {
    if (tArr.length < 2 || innerW <= 0) return [];
    const xS = xScale;
    const list: ChartModel[] = [];

    if (hrArr.length > 1) {
      const hrs = hrArr
        .map((h) => (h != null && Number.isFinite(h) ? h : null))
        .filter((h): h is number => h != null);
      let yMin = d3.min(hrs) ?? 0;
      let yMax = d3.max(hrs) ?? 1;
      const pad = Math.max(4, (yMax - yMin) * 0.08);
      yMin -= pad;
      yMax += pad;
      const yS = d3.scaleLinear().domain([yMin, yMax]).range([CHART_H, 0]);

      const areaGen = d3
        .area<number>()
        .x((_, i) => xS(tArr[i] / 60))
        .y0(yS(yMin))
        .y1((v) => yS(v))
        .defined((v, i) => v != null && Number.isFinite(v))
        .curve(d3.curveMonotoneX);

      const areaPath = areaGen(hrArr) as string | null;

      /** One continuous stroke — per-zone spline segments distort at boundaries (flattened “rails” near BPM thresholds). */
      const lineGen = d3
        .line<number>()
        .x((_, i) => xS(tArr[i] / 60))
        .y((v) => yS(v))
        .defined((v) => v != null && Number.isFinite(v))
        .curve(d3.curveMonotoneX);

      const linePath = lineGen(hrArr) as string | null;

      // The workout's recorded average and max when it has them, so the chart and the header
      // agree; the stream's own figures otherwise.
      const pos = (v: unknown) => (typeof v === 'number' && Number.isFinite(v) && v > 0 ? v : null);
      const avg =
        pos(avgHr) ?? hrs.reduce((a, b) => a + b, 0) / Math.max(1, hrs.length);
      const max = pos(maxHr) ?? d3.max(hrs) ?? 0;

      list.push({
        id: 'hr',
        title: 'Heart rate',
        unitLabel: 'bpm',
        color: STREAM_COLORS.heartrate,
        gradientId: 'grad-hr',
        yScale: yS,
        yTickFormat: (v) => String(Math.round(Number(v))),
        areaPath,
        linePath,
        fillHrArea: true,
        stats: {
          subtitle: `Avg ${Math.round(avg)} bpm · Max ${Math.round(max)} bpm`,
          hoverLine: (idx: number) => {
            const hb = hrArr[idx];
            if (hb == null || !Number.isFinite(hb)) return '';
            return `${Math.round(tArr[idx] / 60)}m · ${Math.round(hb)} bpm`;
          },
        },
      });
    }

    if (velArr.length > 1 && supportsPaceChart(sport)) {
      const paceVals = tArr.map((_, i) => paceAt(i));
      const pValid = paceVals.filter((v): v is number => v != null);
      if (pValid.length > 1) {
        const { lo: pLo, hi: pHi } = clampPaceSeries(pValid);
        const yS = invertedPaceYScale(pLo, pHi, CHART_H);
        /** Stopped / bad velocity: pin to slow (top) edge on inverted axis */
        const paceFloor = pHi;
        const paceDisplay = tArr.map((_, i) => {
          const p = paceAt(i);
          if (p == null) return paceFloor;
          return Math.min(pHi, Math.max(pLo, p));
        });

        const areaGen = d3
          .area<number>()
          .x((_, i) => xS(tArr[i] / 60))
          .y0(CHART_H)
          .y1((v) => yS(v))
          .curve(d3.curveMonotoneX);

        const lineGen = d3
          .line<number>()
          .x((_, i) => xS(tArr[i] / 60))
          .y((v) => yS(v))
          .curve(d3.curveMonotoneX);

        const best = d3.min(pValid) ?? 0;
        const avg = pValid.reduce((a, b) => a + b, 0) / pValid.length;
        const paceSuffix = paceDistanceSuffix(sport, measurementUnits);

        list.push({
          id: 'pace',
          title: paceChartTitle(sport, measurementUnits),
          unitLabel: paceSuffix,
          color: STREAM_COLORS.pace,
          gradientId: 'grad-pace',
          yScale: yS,
          yTickFormat: formatPaceAxisTick,
          areaPath: areaGen(paceDisplay),
          linePath: lineGen(paceDisplay),
          fillHrArea: false,
          stats: {
            subtitle: `Best ${formatPaceWithSuffix(best, sport, measurementUnits)} · Avg ${formatPaceWithSuffix(avg, sport, measurementUnits)}`,
            hoverLine: (idx: number) => {
              const p = paceDisplay[idx];
              return `${Math.round(tArr[idx] / 60)}m · ${formatPaceWithSuffix(p, sport, measurementUnits)}`;
            },
          },
        });
      }
    }

    if (velArr.length > 1) {
      const spdVals = tArr.map((_, i) => speedAt(i));
      const sValid = spdVals.filter((v): v is number => v != null);
      if (sValid.length > 1) {
        let yMin = d3.min(sValid) ?? 0;
        let yMax = d3.max(sValid) ?? 1;
        const pad = Math.max(0.5, (yMax - yMin) * 0.08);
        yMin = Math.max(0, yMin - pad);
        yMax += pad;
        const yS = d3.scaleLinear().domain([yMin, yMax]).range([CHART_H, 0]);
        const areaGen = d3
          .area<number | null>()
          .x((_, i) => xS(tArr[i] / 60))
          .y0(yS(yMin))
          .y1((v) => yS(v as number))
          .defined((v) => v != null)
          .curve(d3.curveMonotoneX);
        const lineGen = d3
          .line<number | null>()
          .x((_, i) => xS(tArr[i] / 60))
          .y((v) => yS(v as number))
          .defined((v) => v != null)
          .curve(d3.curveMonotoneX);
        const mx = d3.max(sValid) ?? 0;
        const av = sValid.reduce((a, b) => a + b, 0) / sValid.length;
        const speedUnit = speedUnitLabel(measurementUnits);

        list.push({
          id: 'speed',
          title: `Speed ${speedUnit}`,
          unitLabel: speedUnit,
          color: STREAM_COLORS.speed,
          gradientId: 'grad-speed',
          yScale: yS,
          yTickFormat: (v) => String(Math.round(Number(v))),
          areaPath: areaGen(spdVals),
          linePath: lineGen(spdVals),
          fillHrArea: false,
          stats: {
            subtitle: `Max ${mx.toFixed(1)} ${speedUnit} · Avg ${av.toFixed(1)} ${speedUnit}`,
            hoverLine: (idx: number) => {
              const s = speedAt(idx);
              if (s == null) return '';
              return `${Math.round(tArr[idx] / 60)}m · ${s.toFixed(1)} ${speedUnit}`;
            },
          },
        });
      }
    }

    if (cadArr.length > 1) {
      const cadVals = tArr.map((_, i) => {
        const c = cadArr[i];
        if (c == null || !Number.isFinite(c)) return null;
        return c;
      });
      const cValid = cadVals.filter((v): v is number => v != null);
      if (cValid.length > 1) {
        let yMin = d3.min(cValid) ?? 0;
        let yMax = d3.max(cValid) ?? 1;
        const pad = Math.max(1, (yMax - yMin) * 0.08);
        yMin -= pad;
        yMax += pad;
        const yS = d3.scaleLinear().domain([yMin, yMax]).range([CHART_H, 0]);
        const areaGen = d3
          .area<number | null>()
          .x((_, i) => xS(tArr[i] / 60))
          .y0(yS(yMin))
          .y1((v) => yS(v as number))
          .defined((v) => v != null)
          .curve(d3.curveMonotoneX);
        const lineGen = d3
          .line<number | null>()
          .x((_, i) => xS(tArr[i] / 60))
          .y((v) => yS(v as number))
          .defined((v) => v != null)
          .curve(d3.curveMonotoneX);
        const av = cValid.reduce((a, b) => a + b, 0) / cValid.length;
        const unit = cadenceUnitLabel(sport);
        list.push({
          id: 'cadence',
          title: cadenceChartTitle(sport),
          unitLabel: unit,
          color: STREAM_COLORS.cadence,
          gradientId: 'grad-cadence',
          yScale: yS,
          yTickFormat: (v) => String(Math.round(Number(v))),
          areaPath: areaGen(cadVals),
          linePath: lineGen(cadVals),
          fillHrArea: false,
          stats: {
            subtitle: `Avg ${av.toFixed(0)} ${unit}`,
            hoverLine: (idx: number) => {
              const c = cadVals[idx];
              if (c == null) return '';
              return `${Math.round(tArr[idx] / 60)}m · ${Math.round(c)} ${unit}`;
            },
          },
        });
      }
    }

    if (watArr.length > 1) {
      const wVals = tArr.map((_, i) => {
        const w = watArr[i];
        if (w == null || !Number.isFinite(w)) return null;
        return w;
      });
      const wValid = wVals.filter((v): v is number => v != null);
      if (wValid.length > 1) {
        let yMin = 0;
        let yMax = d3.max(wValid) ?? 1;
        const pad = Math.max(10, yMax * 0.05);
        yMax += pad;
        const yS = d3.scaleLinear().domain([yMin, yMax]).range([CHART_H, 0]);
        const areaGen = d3
          .area<number | null>()
          .x((_, i) => xS(tArr[i] / 60))
          .y0(yS(yMin))
          .y1((v) => yS(v as number))
          .defined((v) => v != null)
          .curve(d3.curveMonotoneX);
        const lineGen = d3
          .line<number | null>()
          .x((_, i) => xS(tArr[i] / 60))
          .y((v) => yS(v as number))
          .defined((v) => v != null)
          .curve(d3.curveMonotoneX);
        const mx = d3.max(wValid) ?? 0;
        const av = wValid.reduce((a, b) => a + b, 0) / wValid.length;

        list.push({
          id: 'power',
          title: 'Power',
          unitLabel: 'W',
          color: STREAM_COLORS.power,
          gradientId: 'grad-power',
          yScale: yS,
          yTickFormat: (v) => String(Math.round(Number(v))),
          areaPath: areaGen(wVals),
          linePath: lineGen(wVals),
          fillHrArea: false,
          stats: {
            subtitle: `Avg ${av.toFixed(0)} W · Max ${Math.round(mx)} W`,
            hoverLine: (idx: number) => {
              const w = wVals[idx];
              if (w == null) return '';
              return `${Math.round(tArr[idx] / 60)}m · ${Math.round(w)} W`;
            },
          },
        });
      }
    }

    if (altArr.length > 1) {
      const aVals = tArr.map((_, i) => {
        const a = altArr[i];
        if (a == null || !Number.isFinite(a)) return null;
        return a;
      });
      const aValid = aVals.filter((v): v is number => v != null);
      const elevRange =
        aValid.length > 1 ? (d3.max(aValid) ?? 0) - (d3.min(aValid) ?? 0) : 0;
      if (aValid.length > 1 && elevRange >= 1) {
        const elevDisplay = aValid.map((m) => elevationFromMeters(m, measurementUnits));
        const elevRangeDisplay =
          (d3.max(elevDisplay) ?? 0) - (d3.min(elevDisplay) ?? 0);
        const elevMinM = d3.min(aValid) ?? 0;
        const elevMaxM = d3.max(aValid) ?? 0;
        if (elevRangeDisplay >= (measurementUnits === 'imperial' ? 3 : 1)) {
          let yMin = d3.min(elevDisplay) ?? 0;
          let yMax = d3.max(elevDisplay) ?? 1;
          const pad = Math.max(1, (yMax - yMin) * 0.08);
          yMin -= pad;
          yMax += pad;
          const yS = d3.scaleLinear().domain([yMin, yMax]).range([CHART_H, 0]);
          const elevSeries = tArr.map((_, i) => {
            const a = altArr[i];
            if (a == null || !Number.isFinite(a)) return null;
            return elevationFromMeters(a, measurementUnits);
          });
          const areaGen = d3
            .area<number | null>()
            .x((_, i) => xS(tArr[i] / 60))
            .y0(yS(yMin))
            .y1((v) => yS(v as number))
            .defined((v) => v != null)
            .curve(d3.curveMonotoneX);
          const lineGen = d3
            .line<number | null>()
            .x((_, i) => xS(tArr[i] / 60))
            .y((v) => yS(v as number))
            .defined((v) => v != null)
            .curve(d3.curveMonotoneX);
          const elevUnit = elevationUnitLabel(measurementUnits);

          list.push({
            id: 'elev',
            title: 'Elevation',
            unitLabel: elevUnit,
            color: STREAM_COLORS.elevation,
            gradientId: 'grad-elev',
            yScale: yS,
            yTickFormat: (v) => String(Math.round(Number(v))),
            areaPath: areaGen(elevSeries),
            linePath: lineGen(elevSeries),
            fillHrArea: false,
            stats: {
              subtitle: `Min ${formatElevationMeters(elevMinM, measurementUnits)} · Max ${formatElevationMeters(elevMaxM, measurementUnits)}`,
              hoverLine: (idx: number) => {
                const a = altArr[idx];
                if (a == null || !Number.isFinite(a)) return '';
                return `${Math.round(tArr[idx] / 60)}m · ${formatElevationMeters(a, measurementUnits)}`;
              },
            },
          });
        }
      }
    }

    return list;
  });

  $effect(() => {
    if (!chartInteractionEl) return;
    const ro = new ResizeObserver((entries) => {
      const w = entries[0]?.contentRect.width;
      if (w) chartWidth = w;
    });
    ro.observe(chartInteractionEl);
    chartWidth = chartInteractionEl.clientWidth || 300;
    return () => ro.disconnect();
  });

  $effect(() => {
    const el = chartInteractionEl;
    if (!el) return;
    const onStart = (e: TouchEvent) => onTouchStart(e);
    const onMove = (e: TouchEvent) => onTouchMove(e);
    const onEnd = (e: TouchEvent) => onTouchEnd(e);
    const onCancel = () => {
      tapCandidate = false;
      onTouchEnd();
    };
    // touchstart passive: lets iOS begin scroll immediately without waiting for JS
    // touchmove non-passive: we may call preventDefault() for horizontal scrub
    el.addEventListener('touchstart', onStart, { passive: true });
    el.addEventListener('touchmove', onMove, { passive: false });
    el.addEventListener('touchend', onEnd);
    el.addEventListener('touchcancel', onCancel);
    return () => {
      el.removeEventListener('touchstart', onStart);
      el.removeEventListener('touchmove', onMove);
      el.removeEventListener('touchend', onEnd);
      el.removeEventListener('touchcancel', onCancel);
    };
  });

  function onChartPointerMove(e: PointerEvent) {
    if (isDragging && dragStartIdx !== null) {
      interactionChartId = chartIdAtClientY(e.clientY) ?? interactionChartId;
      const idx = clientXToIndex(e.clientX);
      selStartIdx = Math.min(dragStartIdx, idx);
      selEndIdx = Math.max(dragStartIdx, idx);
      return;
    }

    const px = plotXFromClientX(e.clientX);
    if (px == null || !tArr.length || innerW <= 0) return;
    if (px < 0 || px > innerW) {
      hoveredIdx = null;
      hoveredX = null;
      return;
    }
    const t_min = xScale.invert(px);
    const t_sec = t_min * 60;
    const bisect = d3.bisectLeft(tArr, t_sec);
    const idx = Math.min(bisect, tArr.length - 1);
    hoveredIdx = idx;
    hoveredX = xScale(tArr[idx] / 60);
  }

  function onChartPointerLeave() {
    hoveredIdx = null;
    hoveredX = null;
  }

  $effect(() => {
    axisXRefs;
    axisYRefs;
    const xs = xScale;
    const xMax = xMaxMin;
    for (const c of chartModels) {
      const gx = axisXRefs[c.id];
      if (gx) {
        const ticks = xAxisTickMinutes(xMax, innerW);
        const axis = d3
          .axisBottom(xs)
          .tickValues(ticks)
          .tickFormat((d) => formatXAxisTickMinute(Number(d), xMax))
          .tickSize(3)
          .tickSizeOuter(0);
        const sel = d3.select(gx);
        sel.call(axis);
        sel.select('.domain').remove();
        sel
          .selectAll('.tick line')
          .attr('stroke', 'var(--border)')
          .attr('stroke-opacity', 0.5);
        sel
          .selectAll('.tick text')
          .attr('font-size', 9)
          .attr('font-family', 'monospace')
          .attr('fill', 'var(--text2)');
        sel.selectAll<SVGGElement, number>('.tick').each(function (_, i, nodes) {
          const text = d3.select(this).select('text');
          if (i === 0) {
            text.attr('text-anchor', 'start');
          } else if (i === nodes.length - 1) {
            text.attr('text-anchor', 'end');
          } else {
            text.attr('text-anchor', 'middle');
          }
        });
      }

      const gy = axisYRefs[c.id];
      if (gy) {
        const axis = d3
          .axisLeft(c.yScale)
          .ticks(4)
          .tickFormat(c.yTickFormat)
          .tickSize(0)
          .tickSizeOuter(0);
        const sel = d3.select(gy);
        sel.call(axis);
        sel.select('.domain').remove();
        sel
          .selectAll('.tick text')
          .attr('dx', -6)
          .attr('font-size', 9)
          .attr('font-family', 'monospace')
          .attr('fill', 'var(--text2)');
      }
    }
  });

</script>

<svelte:window onkeydowncapture={onWindowKeydown} />

<!-- The full summary sits under the charts, and the header row keeps its height either way,
     so starting a selection never moves a chart under the pointer. -->
{#snippet selectionCard()}
  {#if hasSelection && rangeStats}
    {@const i0 = Math.min(selStartIdx ?? 0, selEndIdx ?? 0)}
    {@const i1 = Math.max(selStartIdx ?? 0, selEndIdx ?? 0)}
    {@const imperial = measurementUnits === 'imperial'}
    {@const speedMps = rangeStats.distanceM !== null && rangeStats.durationSecs > 0 ? rangeStats.distanceM / rangeStats.durationSecs : null}
    <div
      class="relative z-30 flex flex-col gap-3 rounded-2xl border border-blue/30 bg-blue-dim px-4 py-3"
      transition:slide={{ duration: 200, axis: 'y' }}
    >
      <div class="flex items-center justify-between gap-2">
        <span class="font-mono text-[11px] text-blue">
          Selection · {selRangeLabel(i0, i1)}
        </span>
        <button
          type="button"
          class="h-8 px-3 rounded-[10px] border border-border bg-bg0/60 text-text0 text-[13px] font-medium cursor-pointer"
          onclick={clearSelection}
        >Clear</button>
      </div>
      <dl class="m-0 grid grid-cols-4 gap-x-3 gap-y-2.5">
        {#each [
          { k: 'Duration', v: formatDuration(rangeStats.durationSecs), show: true },
          { k: 'Distance', v: rangeStats.distanceM !== null ? formatRangeDistance(rangeStats.distanceM) : '', show: rangeStats.distanceM !== null },
          { k: 'Avg HR', v: rangeStats.avgHr !== null ? rangeStats.avgHr + ' bpm' : '', show: rangeStats.avgHr !== null },
          { k: 'Max HR', v: rangeStats.maxHr !== null ? rangeStats.maxHr + ' bpm' : '', show: rangeStats.maxHr !== null },
          { k: 'Avg power', v: rangeStats.avgWatts !== null ? rangeStats.avgWatts + ' W' : '', show: rangeStats.avgWatts !== null },
          { k: 'Avg pace', v: rangeStats.avgPace !== null ? rangeStats.avgPace + paceDistanceSuffix(sport, measurementUnits) : '', show: rangeStats.avgPace !== null },
          { k: 'Avg speed', v: speedMps !== null ? (imperial ? (speedMps * 2.23694).toFixed(1) + ' mph' : (speedMps * 3.6).toFixed(1) + ' km/h') : '', show: speedMps !== null && rangeStats.avgPace === null },
          { k: 'Cadence', v: rangeStats.avgCadence !== null ? rangeStats.avgCadence + ' ' + cadenceUnitLabel(sport) : '', show: rangeStats.avgCadence !== null },
          { k: 'Elev gain', v: rangeStats.elevGain !== null ? '+' + (imperial ? Math.round(rangeStats.elevGain * 3.28084) + ' ft' : rangeStats.elevGain + ' m') : '', show: rangeStats.elevGain !== null && rangeStats.elevGain > 0 }
        ].filter((x) => x.show) as stat (stat.k)}
          <div class="flex min-w-0 flex-col-reverse gap-0.5">
            <dt class="truncate text-[11px] text-text2">{stat.k}</dt>
            <dd class="m-0 truncate text-[15px] font-medium tabular-nums">{stat.v}</dd>
          </div>
        {/each}
      </dl>
    </div>
  {/if}
{/snippet}

<div class="space-y-4" bind:this={rootEl}>
  <!-- Fixed height either way: the hint and the selection swap in place. -->
  <div>
    <div class="flex h-8 items-center justify-between gap-2">
      <h2 class="m-0 truncate font-display font-normal text-[22px]">Activity streams</h2>
      {#if !hasSelection && elapsedNote && chartModels.length > 0}
        <span class="shrink-0 font-mono text-[11px] text-text2">{elapsedNote}</span>
      {/if}
      {#if hasSelection}
        <button
          type="button"
          class="h-8 shrink-0 px-3 rounded-[10px] border border-border bg-bg0/60 text-text0 text-[13px] font-medium cursor-pointer"
          onclick={clearSelection}
        >Clear</button>
      {/if}
    </div>
    {#if chartModels.length > 0}
      {@const i0 = Math.min(selStartIdx ?? 0, selEndIdx ?? 0)}
      {@const i1 = Math.max(selStartIdx ?? 0, selEndIdx ?? 0)}
      <p class="m-0 mt-1 h-4 truncate font-mono text-[11px] {hasSelection ? 'text-blue' : 'text-text2'}">
        {hasSelection ? `Selection ${selRangeLabel(i0, i1)} · ${clearHint}` : selectHint}
      </p>
    {/if}
  </div>

  {#if chartModels.length === 0}
    <p class="text-[12px] text-text2 font-mono text-center py-6">
      Stream data unavailable for this workout.
    </p>
  {:else}
    <div
      class="chart-interaction-wrapper space-y-3"
      style="touch-action: {isDragging || isTouchScrubbing ? 'none' : 'pan-y'};"
      bind:this={chartInteractionEl}
      onpointerdown={onChartPointerDown}
      onpointermove={onChartPointerMove}
      onpointerup={onChartPointerUpOrCancel}
      onpointercancel={onChartPointerUpOrCancel}
      onpointerleave={onChartPointerLeave}
      role="presentation"
    >
      {#each chartModels as c (c.id)}
      {@const selLine = hoveredIdx === null && !isDragging ? selectionLine(c.id) : null}
      <div
        data-chart-row
        data-chart-id={c.id}
        class="relative"
      >
        <div class="mb-0.5 flex items-baseline justify-between gap-2">
          <p class="m-0 flex shrink-0 items-center gap-2 whitespace-nowrap text-sm font-medium text-text0"><span aria-hidden="true" class="h-2.5 w-2.5 rounded-[3px]" style="background: {c.color}"></span>{c.title}</p>
          <p class="m-0 min-h-4 truncate text-right font-mono text-xs {selLine ? 'text-blue' : 'text-text2'}">
            {hoveredIdx === null ? (selLine ?? c.stats.subtitle) : c.stats.hoverLine(hoveredIdx)}
          </p>
        </div>
        <svg
          class="pointer-events-none block w-full"
          width="100%"
          height={svgH}
          viewBox="0 0 {chartWidth} {svgH}"
          preserveAspectRatio="none"
        >
          <defs>
            <linearGradient
              id={c.gradientId}
              x1="0"
              y1="0"
              x2="0"
              y2="1"
            >
              <stop
                offset="0%"
                stop-color={c.color}
                stop-opacity={c.fillHrArea ? 0.15 : 0.25}
              />
              <stop
                offset="100%"
                stop-color={c.color}
                stop-opacity="0"
              />
            </linearGradient>
          </defs>

          <text
            x={6}
            y={MARGIN.top - 14}
            text-anchor="start"
            font-size="9"
            fill="var(--text2)"
            font-family="monospace"
          >
            {c.unitLabel}
          </text>

          <g transform="translate({MARGIN.left},{MARGIN.top})">
            {#if c.areaPath}
              <path
                d={c.areaPath}
                fill={`url(#${c.gradientId})`}
                stroke="none"
              />
            {/if}

            {#if c.linePath}
              <path
                d={c.linePath}
                fill="none"
                stroke={c.color}
                stroke-width="1.5"
              />
            {/if}

            {#if hoveredIdx !== null && hoveredX !== null}
              <line
                x1={hoveredX}
                x2={hoveredX}
                y1="0"
                y2={CHART_H}
                stroke="white"
                stroke-opacity="0.15"
                stroke-width="1"
                pointer-events="none"
              />
            {/if}
          </g>

          <g
            bind:this={axisXRefs[c.id]}
            transform="translate({MARGIN.left},{MARGIN.top + CHART_H})"
          ></g>
          <g
            bind:this={axisYRefs[c.id]}
            transform="translate({MARGIN.left},{MARGIN.top})"
          ></g>
        </svg>
      </div>


    {/each}

      {#if overlayStyle}
        <div
          class="absolute top-0 bottom-0 pointer-events-none z-10 bg-blue/10 border-l border-r border-blue/40"
          style={overlayStyle}
          aria-hidden="true"
        ></div>
      {/if}
    </div>
  {/if}

  {@render selectionCard()}
</div>

<style>
  .chart-interaction-wrapper {
    position: relative;
    isolation: isolate;
    user-select: none;
    -webkit-user-select: none;
  }

</style>
