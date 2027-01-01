<script lang="ts" module>
  /** Zoom per day, kept for the session: opening a workout and coming Back keeps the zoom. */
  const zoomByDay = new Map<string, [number, number]>();
</script>

<script lang="ts">
  import { garminConnection } from '$lib/stores/garminConnection.svelte';
  import { garminAttributionLabel } from '$lib/utils/garminConnect';
  import GarminSuffix from '$lib/components/GarminSuffix.svelte';
  /**
   * Full-day heart rate (design: HeartDay; phone PHeart, wide WHeart). Chart of the
   * athlete's all-day series with sleep / workouts / detected activities shaded,
   * hover-to-read and drag-to-zoom, zoom presets, the day's timeline, time in zone and
   * a week of resting HR. `wide` moves the stats and side cards into a 300 px column.
   */
  import { addDays, format, parseISO, subDays } from 'date-fns';
  import { today as currentDay } from '$lib/stores/today';
  import { MediaQuery } from 'svelte/reactivity';
  import { api } from '$lib/api';
  import { navTo } from '$lib/nav';
  import LoadErrorCard from '$lib/components/dashboard/LoadErrorCard.svelte';
  import type { HeartRateDay } from '$lib/types/heartRate';
  import { athleteStore } from '$lib/stores/athleteStore.svelte';
  import { bodyDate, rememberBodyDate } from '$lib/stores/bodyDate.svelte';
  import { afterNavigate, replaceState } from '$app/navigation';
  import { page } from '$app/stores';
  import { untrack } from 'svelte';
  import { liveUrl, parseDayParam, startDay, withDayParam } from '$lib/utils/dayParam';
  import { cachedHeartRateDay, heartRateDayIsFresh, loadHeartRateDay } from '$lib/stores/bodyCache';
  import { hrZoneAnchorLabel } from '$lib/hrZoneDisplay';
  import {
    buildDayModel,
    chartPath,
    chartRange,
    clockAt,
    formatMins,
    rangeStats,
    restFloor,
    restingVsAverage,
    sameRange,
    tickMinutes,
    zoneMinutes,
    zoneOf,
    zoomPresets,
    type DaySpan,
    type SpanKind,
    type ZoneDef
  } from '$lib/utils/heartDay';

  let { wide = false, sourceLabel = $bindable('') }: { wide?: boolean; sourceLabel?: string } = $props();

  const SLEEP = 'var(--stage-deep)';
  const COL: Record<SpanKind, string> = { sleep: SLEEP, workout: 'var(--blue)', detected: 'var(--amber)' };
  const ZONE_COL = (z: number) => `var(--zone-${z})`;
  const MAX_BACK_DAYS = 365;

  const todayStr = format(new Date(), 'yyyy-MM-dd');
  // Opens on ?day= when the URL has one (as Recovery, Sleep and Strain do), else the day picked
  // on another Body tab, else today.
  let day = $state(startDay(liveUrl($page.url), bodyDate.value));
  let data = $state<HeartRateDay | null>(null);
  let loading = $state(true);
  let zoom = $state<[number, number] | null>(zoomByDay.get(untrack(() => day)) ?? null);

  // Deep links (/heart-rate?day=2026-12-07) move the day; only real navigations, never the
  // shallow URL writes below.
  afterNavigate((nav) => {
    const to = nav.to ? liveUrl(nav.to.url) : null;
    if (!to?.searchParams.has('day')) return;
    const d = parseDayParam(to.searchParams.get('day')) ?? format(new Date(), 'yyyy-MM-dd');
    if (d !== untrack(() => day)) setDay(d);
  });
  // Write the shown day to ?day= in place (no history entry); today drops it.
  $effect(() => {
    const next = withDayParam(liveUrl(untrack(() => $page.url)), day, todayStr);
    if (!next) return;
    try {
      replaceState(next, untrack(() => $page.state));
    } catch {
      // router not started yet: the URL catches up on the next pick
    }
  });
  $effect(() => {
    if (zoom) zoomByDay.set(day, zoom);
    else zoomByDay.delete(day);
  });
  /** A mouse or trackpad (hover to read, drag to zoom), not a touch screen. */
  const finePointer = new MediaQuery('(hover: hover) and (pointer: fine)', true);
  let hover = $state<number | null>(null);
  let dragA = $state<number | null>(null);
  let dragB = $state<number | null>(null);
  /** Mouse press: where it started (px) and whether it has moved far enough to be a drag. */
  let pressX = 0;
  let moved = $state(false);
  /** The workout the readout links to. With a mouse it stays after the pointer leaves the band
   *  (so "Open workout" can be reached) until the pointer leaves the chart card. */
  let linkWorkout = $state<string | null>(null);

  let reqId = 0;
  /** The day's request failed (shown as "couldn't load" with Retry, never as "no heart rate"). */
  let loadError = $state(false);
  let retryTick = $state(0);
  let retrying = $state(false);
  $effect(() => {
    const d = day;
    void retryTick;
    rememberBodyDate(d, todayStr);
    const id = ++reqId;
    loadError = false;
    // Show the cached day at once (no skeleton) and refresh it when stale. Without a
    // cached copy, clear the old day so its chart isn't shown under the new date.
    const cached = cachedHeartRateDay(d);
    data = cached;
    loading = !cached;
    const done = () => {
      if (id === reqId) loading = false;
      prefetch(format(subDays(parseISO(d), 1), 'yyyy-MM-dd'));
    };
    if (cached && heartRateDayIsFresh(d, todayStr)) return done();
    void loadHeartRateDay(d, api.getHeartRateDay)
      .then((res) => {
        if (id === reqId && res) data = res;
        done();
      })
      .catch(() => {
        if (id === reqId) {
          loadError = true;
          loading = false;
        }
      })
      .finally(() => {
        if (id === reqId) retrying = false;
      });
  });

  function retryLoad() {
    retrying = true;
    retryTick++;
  }

  /** Fetch a day into the cache ahead of time (the previous day: the usual next step). */
  function prefetch(d: string) {
    if (d < format(subDays(new Date(), MAX_BACK_DAYS), 'yyyy-MM-dd') || heartRateDayIsFresh(d, todayStr)) return;
    void loadHeartRateDay(d, api.getHeartRateDay).catch(() => {});
  }

  function setDay(d: string) {
    day = d;
    zoom = zoomByDay.get(d) ?? null;
    hover = null;
  }
  const atToday = $derived(day >= todayStr);
  const atFirst = $derived(day <= format(subDays(currentDay.date, MAX_BACK_DAYS), 'yyyy-MM-dd'));
  const dayLabel = $derived(format(parseISO(day), 'EEE d MMM') + (atToday ? ' · so far' : ''));

  const model = $derived(data ? buildDayModel(data) : null);
  const hasData = $derived(!!model && (data?.samples.length ?? 0) > 0);
  const len = $derived(model?.len ?? 1440);
  const nowMin = $derived(
    model && atToday ? Math.min(len, Math.max(0, (Date.now() - model.dayStartMs) / 60_000)) : len
  );

  $effect(() => {
    if (data?.source === 'garmin') void garminConnection.load();
  });

  $effect(() => {
    const iv = data?.interval_sec;
    const src = data?.source;
    // Garmin data reads "Garmin [device model]" (Garmin brand guidelines).
    const name = src === 'garmin' ? garminAttributionLabel(garminConnection.deviceModel) : src ? `${src.charAt(0).toUpperCase()}${src.slice(1)}` : '';
    sourceLabel = src && iv ? `${name} ${Math.round(iv / 60)}-minute heart rate` : src === 'garmin' ? `${name} all-day heart rate` : 'All-day heart rate';
  });

  const a = $derived(zoom ? zoom[0] : 0);
  const b = $derived(zoom ? zoom[1] : len);
  const span = $derived(Math.max(1, b - a));
  const X = (m: number) => ((m - a) / span) * 1000;
  const range = $derived(chartRange(model?.hr ?? []));
  const Y = (v: number) => 200 - ((Math.max(range.lo, Math.min(range.hi, v)) - range.lo) / (range.hi - range.lo)) * 200;
  const clock = (m: number) => clockAt(m);

  const path = $derived(model ? chartPath(model.hr, a, b, Y) : '');
  const stats = $derived(model ? rangeStats(model.hr, a, b) : { avg: null, max: null, min: null, n: 0 });

  const visible = $derived(
    (model?.spans ?? [])
      .map((s) => ({ ...s, c: [Math.max(a, s.a), Math.min(b, s.b)] as [number, number] }))
      .filter((s) => s.c[1] > s.c[0])
  );
  const bands = $derived(
    visible.map((s) => ({
      x: X(s.c[0]),
      w: X(s.c[1]) - X(s.c[0]),
      c: COL[s.kind],
      op: s.kind === 'workout' ? 0.16 : 0.12
    }))
  );
  /** Rendered width of the chart in px (0 until measured). Sizes band labels and axis ticks. */
  let chartW = $state(0);
  /** Width of an 11 px mono label as a percentage of the chart (about 0.6em a character). */
  const labelPct = (text: string) => (chartW > 0 ? ((text.length * 6.7 + 4) / chartW) * 100 : text.length * 2);
  const bandLabels = $derived.by(() => {
    const out: { text: string; left: number; maxW: number; c: string }[] = [];
    let end = -Infinity;
    for (const s of visible) {
      if (s.kind === 'sleep' && (s.c[1] - s.c[0]) / span <= (wide ? 0.06 : 0.12)) continue;
      const band = (X(s.c[1]) - X(s.c[0])) / 10;
      // The workout's own title when it fits over its band, otherwise the short kind name.
      const short = s.kind === 'detected' ? 'Detected' : s.kind === 'workout' ? 'Workout' : s.title;
      const text = labelPct(s.title) <= Math.max(band, 14) ? s.title : short;
      // A label may run past its band but is never cut short; keep it inside the chart and
      // skip one that would collide with the previous label.
      const maxW = Math.max(band, labelPct(text));
      const left = Math.max(0, Math.min(X(s.c[0]) / 10, 100 - maxW));
      if (left < end) continue;
      out.push({ text, left, maxW, c: COL[s.kind] });
      end = left + maxW;
    }
    return out;
  });

  const zones = $derived(
    ((athleteStore.profile?.hr_zones?.zones ?? []) as ZoneDef[]).filter((z) => z.zone >= 1 && z.zone <= 5)
  );
  const zlines = $derived(
    zones.slice(1).map((z) => ({ id: `Z${z.zone}`, c: ZONE_COL(z.zone), y: Y(z.min) })).filter((z) => z.y > 0 && z.y < 200)
  );
  const floor = $derived(restFloor(athleteStore.profile?.max_hr));
  const zoneMins = $derived(model ? zoneMinutes(model.hr, a, b, zones, floor) : {});
  const zoneMax = $derived(Math.max(1, ...Object.values(zoneMins)));
  const anchor = $derived(hrZoneAnchorLabel(athleteStore.profile));

  const ticks = $derived(
    // Sparse ticks whenever the chart itself is narrow: on a tablet the wide layout's chart
    // column is under 300 px and the full set ran together ("00:0000:00").
    tickMinutes(a, b, chartW > 0 ? chartW < 640 : !wide).map((m) => ({
      m,
      label: m >= len ? '24:00' : clock(m),
      shift: m === a ? '0' : m === b ? '-100%' : '-50%'
    }))
  );

  const presets = $derived(model ? zoomPresets(model) : []);

  function pad(s: DaySpan): [number, number] {
    return [Math.max(0, s.a - 15), Math.min(len, s.b + 15)];
  }

  const events = $derived(
    (model?.spans ?? []).map((s) => {
      const es = rangeStats(model!.hr, s.a, Math.min(s.b, nowMin));
      const sub = s.kind === 'sleep' ? `low ${es.min ?? '—'}` : `max ${es.max ?? '—'}`;
      const when =
        `${clock(s.a)} – ${s.b >= len ? 'into tomorrow' : clock(s.b)} · ${formatMins(s.b - s.a)}` +
        (s.kind === 'detected' ? ' · found in your heart rate' : '');
      return { s, es, sub, when, on: sameRange(pad(s), zoom) };
    })
  );

  const readout = $derived.by(() => {
    if (hover !== null && model) {
      const v = model.hr[hover];
      if (v !== null && v !== undefined) {
        const inS = model.spans.find((s) => hover! >= s.a && hover! < s.b);
        const z = v >= floor ? zoneOf(v, zones) : null;
        return `${clock(hover)} · ${v} bpm${z ? ` · Z${z}` : ''}${inS ? ` · ${inS.title}` : ''}`;
      }
    }
    if (zoom) return `${clock(a)}–${clock(b)} · avg ${stats.avg ?? '—'} bpm`;
    return `${atToday ? 'Today so far' : format(parseISO(day), 'EEE d MMM')} · ${stats.avg ?? '—'} bpm average`;
  });
  const hoverVal = $derived(hover !== null && model ? model.hr[hover] ?? null : null);
  /** The workout under the reading, if any: the readout offers a link to it. */
  const hoverWorkout = $derived(
    hover !== null && model ? (model.spans.find((s) => s.workoutId && hover! >= s.a && hover! < s.b) ?? null) : null
  );

  /** The day's heart rate (and its resting-HR history) came from Garmin: its cards say so in their titles. */
  const fromGarmin = $derived(data?.source === 'garmin');
  const rhrDelta = $derived(data ? restingVsAverage(data.resting_hr_history, day) : null);
  const rhrWeek = $derived.by(() => {
    const hist = new Map((data?.resting_hr_history ?? []).map((h) => [h.date, h.resting_hr]));
    return Array.from({ length: 7 }, (_, i) => {
      const d = format(subDays(parseISO(day), 6 - i), 'yyyy-MM-dd');
      const v = hist.get(d) ?? null;
      return { d, letter: format(parseISO(d), 'EEEEE'), v, on: d === day };
    });
  });
  const rhrLo = $derived(Math.min(...rhrWeek.map((r) => r.v ?? 999)) - 6);

  const statTiles = $derived([
    { k: 'Resting', v: data?.resting_hr ?? null },
    { k: zoom ? 'Avg (range)' : 'Average', v: stats.avg },
    { k: 'Max', v: stats.max },
    { k: 'Min', v: stats.min }
  ]);

  // ---- pointer ----
  // Mouse: hover to read, drag to zoom. Touch / pen: tap to read (the reading stays after
  // lifting), drag sideways to scrub, pinch to zoom (or the chips below). A finger drag used to zoom,
  // and a touch "leave" (fired on every lift) cleared the reading straight away.
  function mAt(e: PointerEvent): number {
    const r = (e.currentTarget as HTMLElement).getBoundingClientRect();
    const f = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width));
    return Math.min(len - 1, Math.round(a + f * span));
  }
  const isMouse = (e: PointerEvent) => e.pointerType === 'mouse';
  /** A mouse press that moves more than this many pixels is a drag (zoom), never a click. */
  const DRAG_PX = 6;
  const MIN_DRAG_MIN = 2;

  // Two-finger pinch zooms around the point between the fingers (and moving both pans).
  // Anchored to the minute under the fingers' midpoint when the pinch began.
  const MIN_ZOOM_MIN = 30;
  const fingers = new Map<number, number>(); // pointerId -> clientX
  let pinch: { d0: number; span0: number; mid0: number } | null = null;
  let pinched = false; // until every finger lifts: no tap reading after a pinch
  const pair = () => [...fingers.values()].slice(0, 2);
  function startPinch(el: HTMLElement) {
    const [x1, x2] = pair();
    const r = el.getBoundingClientRect();
    const f = ((x1 + x2) / 2 - r.left) / r.width;
    pinch = { d0: Math.max(8, Math.abs(x1 - x2)), span0: span, mid0: a + f * span };
    pinched = true;
    hover = null;
  }
  function movePinch(el: HTMLElement) {
    if (!pinch) return;
    const [x1, x2] = pair();
    const r = el.getBoundingClientRect();
    const f = Math.max(0, Math.min(1, ((x1 + x2) / 2 - r.left) / r.width));
    const newSpan = Math.max(MIN_ZOOM_MIN, Math.min(len, (pinch.span0 * pinch.d0) / Math.max(8, Math.abs(x1 - x2))));
    if (newSpan >= len - 1) {
      zoom = null;
      return;
    }
    const start = Math.max(0, Math.min(len - newSpan, pinch.mid0 - f * newSpan));
    zoom = [Math.round(start), Math.round(start + newSpan)];
  }
  function releaseFinger(e: PointerEvent) {
    fingers.delete(e.pointerId);
    if (fingers.size < 2) pinch = null;
  }

  function pDown(e: PointerEvent) {
    const el = e.currentTarget as HTMLElement;
    if (!isMouse(e)) {
      fingers.set(e.pointerId, e.clientX);
      if (fingers.size >= 2) {
        try {
          for (const id of fingers.keys()) el.setPointerCapture(id);
        } catch {
          /* not capturable (synthetic event) */
        }
        startPinch(el);
        return;
      }
      if (!pinched) hover = mAt(e);
      return;
    }
    const m = mAt(e);
    hover = m;
    try {
      el.setPointerCapture(e.pointerId);
    } catch {
      /* not capturable (synthetic event) */
    }
    dragA = m;
    dragB = m;
    pressX = e.clientX;
    moved = false;
    trackLink(e);
  }
  function pMove(e: PointerEvent) {
    if (!isMouse(e) && fingers.has(e.pointerId)) {
      fingers.set(e.pointerId, e.clientX);
      if (pinch) return movePinch(e.currentTarget as HTMLElement);
      if (pinched) return;
    }
    // A touch only moves while pressed; a mouse also moves while hovering.
    const m = mAt(e);
    if (dragA !== null) {
      dragB = m;
      if (Math.abs(e.clientX - pressX) > DRAG_PX) moved = true;
    }
    hover = m;
    trackLink(e);
  }
  function pUp(e: PointerEvent) {
    if (!isMouse(e)) {
      releaseFinger(e);
      if (pinched) {
        if (fingers.size === 0) pinched = false;
        return;
      }
      hover = mAt(e);
      trackLink(e);
      return;
    }
    const m = mAt(e);
    const s0 = dragA;
    const wasDrag = moved || Math.abs(e.clientX - pressX) > DRAG_PX;
    dragA = null;
    dragB = null;
    moved = false;
    if (s0 === null) return;
    if (wasDrag) {
      // A visible drag zooms and never opens the workout; one covering under 2 minutes does nothing.
      if (Math.abs(m - s0) >= MIN_DRAG_MIN) zoom = [Math.min(s0, m), Math.max(s0, m)];
      hover = null;
    } else {
      hover = m;
      // A click (not a drag) on a workout's band opens the workout; hovering still reads.
      const w = model?.spans.find((s) => s.workoutId && m >= s.a && m < s.b);
      if (w?.workoutId) navTo(`/training?workout_id=${encodeURIComponent(w.workoutId)}`);
    }
  }
  /** Keep the readout's workout link in step with the reading. A mouse keeps the last workout it
   *  passed over (cleared when it leaves the card); a tap elsewhere clears it. */
  function trackLink(e: PointerEvent) {
    if (hoverWorkout?.workoutId) linkWorkout = hoverWorkout.workoutId;
    else if (!isMouse(e)) linkWorkout = null;
  }
  function pLeave(e: PointerEvent) {
    if (isMouse(e) && dragA === null) hover = null;
  }
  function pCancel(e: PointerEvent) {
    // The browser took the gesture over (a vertical scroll): keep the last reading.
    releaseFinger(e);
    if (fingers.size === 0) pinched = false;
    dragA = null;
    dragB = null;
    moved = false;
  }
  const dragging = $derived(dragA !== null && dragB !== null && moved);
  /** Only link to a workout that is on the day (and range) being viewed. */
  const shownLink = $derived(
    linkWorkout !== null && model?.spans.some((s) => s.workoutId === linkWorkout && s.b > a && s.a < b) ? linkWorkout : null
  );
  const chartH = $derived(wide ? 300 : 190);
</script>

{#snippet statGrid(big: boolean)}
  <dl class="m-0 grid {big ? 'grid-cols-2 gap-2' : 'grid-cols-4 gap-1.5'}">
    {#each statTiles as x (x.k)}
      <div class="bg-bg2 border border-border flex flex-col-reverse gap-0.5 {big ? 'p-3.5 rounded-2xl' : 'p-2.5 rounded-[14px]'}">
        <dt class="text-text2 text-[11px]">{x.k}</dt>
        <dd class="m-0 font-medium text-text0 {big ? 'text-[26px] tracking-[-0.02em]' : 'text-[18px]'}">
          {x.v ?? '—'}{' '}<span class="text-text2 {big ? 'text-[12px]' : 'text-[11px]'}">bpm</span>
        </dd>
      </div>
    {/each}
  </dl>
{/snippet}

{#snippet sideCards()}
  <section aria-label="Time in zone" class="bg-bg2 border border-border rounded-[24px] p-4 flex flex-col gap-2.5">
    <div class="flex justify-between items-baseline">
      <h3 class="m-0 font-display font-normal text-[22px]">Time in zone<GarminSuffix show={fromGarmin} /></h3>
      <span class="font-mono text-[11px] text-text2">{zoom ? `${clock(a)}–${clock(b)}` : 'Whole day'}</span>
    </div>
    {#if zones.length}
      {#each zones as z (z.zone)}
        {@const mins = zoneMins[z.zone] ?? 0}
        <div class="grid grid-cols-[26px_1fr_52px] gap-2.5 items-center text-[12px]">
          <span class="font-mono" style="color: {ZONE_COL(z.zone)}">Z{z.zone}</span>
          <span aria-hidden="true" class="h-2 rounded bg-border overflow-hidden">
            <span class="block h-2 rounded" style="background: {ZONE_COL(z.zone)}; width: {((mins / zoneMax) * 100).toFixed(1)}%"></span>
          </span>
          <span class="text-right font-mono text-text1">{formatMins(mins)}</span>
        </div>
      {/each}
      <span class="text-[11px] text-text3">Zones from {anchor ?? 'your profile'} · under {floor} bpm counts as rest</span>
    {:else}
      <span class="text-[12px] text-text2">Set a max or threshold heart rate in Training settings to see zones.</span>
    {/if}
  </section>

  <section aria-label="Resting heart rate" class="bg-bg2 border border-border rounded-[24px] p-4 flex flex-col gap-2.5">
    <div class="flex justify-between items-baseline">
      <h3 class="m-0 font-display font-normal text-[22px]">Resting HR<GarminSuffix show={fromGarmin} /></h3>
      {#if rhrDelta !== null}
        <span class="text-[12px]" style="color: {rhrDelta <= 0 ? 'var(--green)' : 'var(--amber)'}">
          {rhrDelta === 0 ? 'At' : rhrDelta < 0 ? `↓ ${-rhrDelta}` : `↑ ${rhrDelta}`} vs 30-day avg
        </span>
      {/if}
    </div>
    <div class="flex items-end gap-2 h-[70px]">
      {#each rhrWeek as r (r.d)}
        <span class="flex-1 h-full flex flex-col justify-end gap-1">
          <span class="font-mono text-[11px] text-center" style="color: {r.on ? 'var(--text0)' : 'var(--text2)'}">{r.v ?? '–'}</span>
          <span
            class="block rounded-[5px]"
            style="height: {r.v ? Math.max(4, Math.min(44, (r.v - rhrLo) * 3.2)) : 2}px; background: {r.on ? 'var(--green)' : 'var(--border)'}"
          ></span>
          <span class="font-mono text-[11px] text-text2 text-center">{r.letter}</span>
        </span>
      {/each}
    </div>
    <span class="text-[12px] leading-[1.45] text-text1">Your lowest sustained heart rate of the day. Lower than usual means you're absorbing training well.</span>
  </section>
{/snippet}

<!-- Side column only from 1024 px: on a portrait tablet it squeezed the chart narrower than the cards. -->
<div class={wide ? 'grid grid-cols-1 min-[1024px]:grid-cols-[minmax(0,1fr)_300px] gap-5 items-start' : 'flex flex-col gap-3'}>
  <div class="flex flex-col gap-3 min-w-0">
    <!-- Day switcher -->
    <div class="flex items-center gap-2">
      <div class="flex-1 flex items-center h-11 rounded-xl bg-bg2 border border-border">
        <button
          type="button"
          aria-label="Previous day"
          disabled={atFirst}
          onclick={() => setDay(format(subDays(parseISO(day), 1), 'yyyy-MM-dd'))}
          class="w-11 h-11 flex items-center justify-center bg-transparent border-0 {atFirst ? 'text-text2/40' : 'text-text1 cursor-pointer'}"
        >
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="m15 6-6 6 6 6"></path></svg>
        </button>
        <span class="flex-1 text-center text-[14px] font-medium">{dayLabel}</span>
        <button
          type="button"
          aria-label="Next day"
          disabled={atToday}
          onclick={() => setDay(format(addDays(parseISO(day), 1), 'yyyy-MM-dd'))}
          class="w-11 h-11 flex items-center justify-center bg-transparent border-0 {atToday ? 'text-text2/40' : 'text-text1 cursor-pointer'}"
        >
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="m9 6 6 6-6 6"></path></svg>
        </button>
      </div>
      <button
        type="button"
        disabled={atToday}
        onclick={() => setDay(todayStr)}
        class="h-11 px-3 rounded-xl text-[13px] font-medium {atToday ? 'bg-transparent border border-border text-text3' : 'bg-blue border-0 text-on-accent cursor-pointer'}"
      >Today</button>
    </div>

    <!-- The wide header names the source; the phone says it here, so a workout's average on this
         page (from the all-day series) isn't read as the workout's own recorded average. -->
    {#if !wide && sourceLabel}<span class="px-1 font-mono text-[11px] text-text2">{sourceLabel}</span>{/if}

    {#if !wide}{@render statGrid(false)}{/if}

    {#if loading && !data}
      <div class="bg-bg2 border border-border rounded-[24px] h-[260px] animate-pulse" aria-label="Loading heart rate"></div>
    {:else if loadError && !data}
      <LoadErrorCard title="Couldn't load heart rate for this day" compact={!wide} {retrying} onretry={retryLoad} />
    {:else if !hasData}
      <div class="bg-bg2 border border-border rounded-[24px] p-6 flex flex-col gap-1.5">
        <span class="text-[14px] font-medium">No heart rate for this day</span>
        <span class="text-[13px] leading-[1.45] text-text1">
          All-day heart rate comes from a connected Garmin. It arrives each time your watch syncs with Garmin Connect, so today fills in through the day.
        </span>
      </div>
    {:else}
      <!-- Chart -->
      <section
        aria-label="Heart rate over the day"
        onpointerleave={(e) => { if (e.pointerType === 'mouse') linkWorkout = null; }}
        class="bg-bg2 border border-border rounded-[24px] pt-3.5 px-3.5 pb-3 flex flex-col gap-2">
        <div class="flex justify-between items-center min-h-8 gap-2">
          <span aria-live="polite" class="min-w-0 font-mono text-[11px] {hover !== null ? 'text-text0' : 'text-text2'}">{readout}</span>
          {#if shownLink}
            <a
              href="/training?workout_id={encodeURIComponent(shownLink)}"
              class="flex-none ml-auto h-8 px-2.5 rounded-lg border border-popover-border text-text0 text-[12px] font-medium no-underline inline-flex items-center gap-1"
            >Open workout<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="m9 6 6 6-6 6"></path></svg></a>
          {/if}
          {#if zoom}
            <button
              type="button"
              onclick={() => { zoom = null; hover = null; }}
              class="flex-none h-8 px-2.5 rounded-lg border border-popover-border bg-transparent text-text0 text-[12px] font-medium cursor-pointer"
            >Whole day</button>
          {/if}
        </div>
        <div aria-hidden="true" class="relative h-4">
          {#each bandLabels as l, i (i)}
            <span
              class="absolute top-0 whitespace-nowrap overflow-hidden text-ellipsis font-mono text-[11px] leading-4"
              style="color: {l.c}; left: {l.left.toFixed(2)}%; max-width: {l.maxW.toFixed(2)}%"
            >{l.text}</span>
          {/each}
        </div>
        <div class="relative" style="height: {chartH}px" bind:clientWidth={chartW}>
          <svg width="100%" height={chartH} viewBox="0 0 1000 200" preserveAspectRatio="none" role="img" aria-label="Heart rate across {dayLabel}, with sleep and workouts shaded" class="block">
            {#each bands as bd, i (i)}
              <rect x={bd.x.toFixed(1)} y="0" width={bd.w.toFixed(1)} height="200" fill={bd.c} fill-opacity={bd.op}></rect>
            {/each}
            {#each zlines as z (z.id)}
              <line x1="0" y1={z.y.toFixed(1)} x2="1000" y2={z.y.toFixed(1)} stroke={z.c} stroke-opacity="0.35" stroke-dasharray="4 5" vector-effect="non-scaling-stroke"></line>
            {/each}
            <path d={path} fill="none" stroke="var(--red)" stroke-width="1.6" stroke-linejoin="round" vector-effect="non-scaling-stroke"></path>
            {#if atToday && nowMin > a && nowMin < b}
              <line x1={X(nowMin).toFixed(1)} y1="0" x2={X(nowMin).toFixed(1)} y2="200" stroke="var(--text0)" stroke-opacity="0.35" stroke-dasharray="2 4" vector-effect="non-scaling-stroke"></line>
            {/if}
            {#if dragging && dragA !== null && dragB !== null}
              <rect x={X(Math.min(dragA, dragB)).toFixed(1)} y="0" width={Math.abs(X(dragB) - X(dragA)).toFixed(1)} height="200" fill="var(--blue)" fill-opacity="0.15"></rect>
            {/if}
          </svg>
          <div aria-hidden="true" class="absolute right-0.5 top-0 bottom-0 pointer-events-none">
            {#each zlines as z (z.id)}
              <span class="absolute right-0 -translate-y-[110%] font-mono text-[9px] opacity-80" style="color: {z.c}; top: {(z.y / 2).toFixed(1)}%">{z.id}</span>
            {/each}
          </div>
          {#if hover !== null && hoverVal !== null}
            <span aria-hidden="true" class="absolute top-0 bottom-0 w-px bg-[rgba(237,235,230,0.45)] pointer-events-none" style="left: {(X(hover) / 10).toFixed(2)}%"></span>
            <span
              aria-hidden="true"
              class="absolute w-2.5 h-2.5 -ml-[5px] -mt-[5px] rounded-full bg-red pointer-events-none shadow-[0_0_0_3px_var(--bg2)]"
              style="left: {(X(hover) / 10).toFixed(2)}%; top: {(Y(hoverVal) / 2).toFixed(2)}%"
            ></span>
          {/if}
          <div
            role="presentation"
            onpointerdown={pDown}
            onpointermove={pMove}
            onpointerup={pUp}
            onpointerleave={pLeave}
            onpointercancel={pCancel}
            oncontextmenu={(e) => e.preventDefault()}
            class="absolute inset-0 touch-pan-y select-none {hoverWorkout && !dragging ? 'cursor-pointer' : 'cursor-crosshair'}"
            style="-webkit-touch-callout: none; -webkit-user-select: none; -webkit-tap-highlight-color: transparent"
          ></div>
        </div>
        <div aria-hidden="true" class="relative h-4 font-mono text-[11px] text-text3">
          {#each ticks as t (t.m)}
            <span class="absolute top-0" style="left: {(X(t.m) / 10).toFixed(2)}%; transform: translateX({t.shift})">{t.label}</span>
          {/each}
        </div>
        <div class="flex gap-3 flex-wrap text-[11px] text-text2">
          <span class="flex items-center gap-1"><span class="w-2.5 h-2.5 rounded-sm" style="background: rgba(76,124,240,0.35)"></span>Sleep</span>
          <span class="flex items-center gap-1"><span class="w-2.5 h-2.5 rounded-sm" style="background: rgba(127,180,255,0.35)"></span>Workout</span>
          <span class="flex items-center gap-1"><span class="w-2.5 h-2.5 rounded-sm" style="background: rgba(255,203,136,0.3)"></span>Detected</span>
          <span class="ml-auto text-text3">{finePointer.current ? 'Hover to read · drag to zoom' : 'Tap to read · pinch to zoom'}</span>
        </div>
      </section>

      <!-- Zoom chips -->
      <div role="group" aria-label="Zoom to" class="flex gap-1.5 flex-wrap">
        {#each presets as z, i (i)}
          {@const on = sameRange(z.r, zoom)}
          <button
            type="button"
            aria-pressed={on}
            onclick={() => { zoom = z.r; hover = null; }}
            class="min-h-9 px-3 rounded-[10px] text-[12px] font-medium cursor-pointer border {on ? 'bg-accent-surface border-blue text-text0' : 'bg-transparent border-popover-border text-text1 hover:border-text3'}"
          >{z.label}</button>
        {/each}
      </div>

      <!-- Day timeline -->
      {#if events.length}
        <section aria-label="Day timeline" class="flex flex-col gap-1.5">
          <span class="px-1 pt-1 font-mono text-[11px] text-text2">The day</span>
          {#each events as e, i (i)}
            <div class="flex items-center gap-2.5 min-h-14 py-2 px-3 rounded-2xl border hover:bg-popover {e.on ? 'bg-accent-surface border-accent-surface-border' : 'bg-bg1 border-rail-border'}">
              <button
                type="button"
                onclick={() => { zoom = pad(e.s); hover = null; }}
                aria-label="Zoom to {e.s.title}"
                class="flex-1 min-w-0 flex items-center gap-3 p-0 border-0 bg-transparent text-text0 text-left cursor-pointer"
              >
                <span aria-hidden="true" class="flex-none w-2.5 h-2.5 rounded-[3px]" style="background: {COL[e.s.kind]}"></span>
                <span class="flex-1 min-w-0 flex flex-col gap-0.5">
                  <span class="text-[14px] font-medium truncate">{e.s.title}</span>
                  <span class="text-[12px] text-text2">{e.when}</span>
                </span>
                <span class="flex flex-col items-end gap-0.5">
                  <span class="font-mono text-[13px]">{e.es.avg ? `${e.es.avg} avg` : '—'}</span>
                  <span class="text-[11px] text-text2">{e.sub}</span>
                </span>
              </button>
              {#if e.s.workoutId}
                <a
                  href="/training?workout_id={encodeURIComponent(e.s.workoutId)}"
                  aria-label="Open workout"
                  class="flex-none w-9 h-9 rounded-[10px] border border-popover-border flex items-center justify-center"
                >
                  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="var(--text1)" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="m9 6 6 6-6 6"></path></svg>
                </a>
              {/if}
            </div>
          {/each}
        </section>
      {/if}

      {#if !wide}{@render sideCards()}{/if}
    {/if}
  </div>

  {#if wide}
    <div class="flex flex-col gap-3 min-w-0">
      {@render statGrid(true)}
      {#if hasData}{@render sideCards()}{/if}
    </div>
  {/if}
</div>
