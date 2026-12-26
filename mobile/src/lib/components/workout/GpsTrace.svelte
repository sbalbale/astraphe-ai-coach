<script lang="ts">
  import UiIcon from '$lib/components/ui/UiIcon.svelte';
  import { browser } from '$app/environment';
  import * as d3 from 'd3';
  import type { ZoneDef } from '$lib/services/activityService';
  import {
    HR_ZONE_COLOR_BY_INDEX,
    bpmToHrZone,
    formatHrZoneTitle,
  } from '$lib/hrZoneDisplay';
  import { decodePolyline } from '$lib/utils/polyline';
  import 'maplibre-gl/dist/maplibre-gl.css';
  import { onMount, tick, untrack } from 'svelte';
  import { useHistoryOverlay } from '$lib/actions/historyOverlay.svelte';
  import { focusableWithin } from '$lib/actions/modalDialog';
  import type {
    DataDrivenPropertyValueSpecification,
    GeoJSONSource,
    Map as MapLibreMap,
  } from 'maplibre-gl';

  // OpenFreeMap vector tiles (free, no API key) with a small dark style. Text labels use
  // OpenFreeMap's hosted Noto Sans glyphs; no sprite is needed (no icons). Layer ids
  // follow the OpenMapTiles schema.
  const STYLE = {
    version: 8 as const,
    glyphs: 'https://tiles.openfreemap.org/fonts/{fontstack}/{range}.pbf',
    sources: {
      openmaptiles: {
        type: 'vector' as const,
        url: 'https://tiles.openfreemap.org/planet',
        attribution:
          '<a href="https://openfreemap.org" target="_blank">OpenFreeMap</a> © <a href="https://openmaptiles.org/" target="_blank">OpenMapTiles</a> Data from <a href="https://www.openstreetmap.org/copyright" target="_blank">OpenStreetMap</a>',
      },
    },
    layers: [
      { id: 'bg', type: 'background' as const, paint: { 'background-color': '#0E0E10' } },
      {
        id: 'landcover',
        type: 'fill' as const,
        source: 'openmaptiles',
        'source-layer': 'landcover',
        paint: { 'fill-color': '#182720', 'fill-opacity': 0.9 },
      },
      {
        id: 'park',
        type: 'fill' as const,
        source: 'openmaptiles',
        'source-layer': 'park',
        paint: { 'fill-color': '#192B21', 'fill-opacity': 0.9 },
      },
      {
        id: 'landuse',
        type: 'fill' as const,
        source: 'openmaptiles',
        'source-layer': 'landuse',
        filter: ['in', 'class', 'residential', 'commercial', 'industrial', 'cemetery', 'pitch'],
        paint: { 'fill-color': '#17171A', 'fill-opacity': 0.8 },
      },
      {
        id: 'water',
        type: 'fill' as const,
        source: 'openmaptiles',
        'source-layer': 'water',
        paint: { 'fill-color': '#0B1B30' },
      },
      {
        id: 'waterway',
        type: 'line' as const,
        source: 'openmaptiles',
        'source-layer': 'waterway',
        paint: { 'line-color': '#0B1B30', 'line-width': ['interpolate', ['linear'], ['zoom'], 8, 0.5, 14, 2] },
      },
      {
        id: 'building',
        type: 'fill' as const,
        source: 'openmaptiles',
        'source-layer': 'building',
        minzoom: 13,
        paint: { 'fill-color': '#1F1F23', 'fill-opacity': 0.85 },
      },
      {
        id: 'road-minor',
        type: 'line' as const,
        source: 'openmaptiles',
        'source-layer': 'transportation',
        filter: ['in', 'class', 'minor', 'service', 'track', 'path', 'tertiary'],
        layout: { 'line-cap': 'round' as const, 'line-join': 'round' as const },
        paint: {
          'line-color': '#2E2E34',
          'line-width': ['interpolate', ['linear'], ['zoom'], 10, 0.4, 14, 1.2, 18, 5],
        },
      },
      {
        id: 'road-major',
        type: 'line' as const,
        source: 'openmaptiles',
        'source-layer': 'transportation',
        filter: ['in', 'class', 'motorway', 'trunk', 'primary', 'secondary'],
        layout: { 'line-cap': 'round' as const, 'line-join': 'round' as const },
        paint: {
          'line-color': '#4A4A52',
          'line-width': ['interpolate', ['linear'], ['zoom'], 6, 0.5, 12, 1.5, 18, 8],
        },
      },
      {
        id: 'boundary',
        type: 'line' as const,
        source: 'openmaptiles',
        'source-layer': 'boundary',
        filter: ['<=', 'admin_level', 4],
        paint: { 'line-color': '#2E2E34', 'line-width': 0.8, 'line-dasharray': [3, 2] },
      },
      {
        id: 'road-label',
        type: 'symbol' as const,
        source: 'openmaptiles',
        'source-layer': 'transportation_name',
        minzoom: 13,
        layout: {
          'symbol-placement': 'line' as const,
          'text-field': ['coalesce', ['get', 'name:latin'], ['get', 'name']],
          'text-font': ['Noto Sans Regular'],
          'text-size': ['interpolate', ['linear'], ['zoom'], 13, 10, 18, 13],
          'text-letter-spacing': 0.05,
        },
        paint: { 'text-color': '#6A6A72', 'text-halo-color': '#0E0E10', 'text-halo-width': 1.5 },
      },
      {
        id: 'water-label',
        type: 'symbol' as const,
        source: 'openmaptiles',
        'source-layer': 'water_name',
        layout: {
          'text-field': ['coalesce', ['get', 'name:latin'], ['get', 'name']],
          'text-font': ['Noto Sans Italic'],
          'text-size': 11,
        },
        paint: { 'text-color': '#52779F', 'text-halo-color': '#0B1B30', 'text-halo-width': 1.2 },
      },
      {
        id: 'place-minor',
        type: 'symbol' as const,
        source: 'openmaptiles',
        'source-layer': 'place',
        minzoom: 10,
        filter: ['in', 'class', 'suburb', 'neighbourhood', 'hamlet', 'village'],
        layout: {
          'text-field': ['coalesce', ['get', 'name:latin'], ['get', 'name']],
          'text-font': ['Noto Sans Regular'],
          'text-size': ['interpolate', ['linear'], ['zoom'], 10, 10, 16, 13],
          'text-max-width': 8,
        },
        paint: { 'text-color': '#8A877F', 'text-halo-color': '#0E0E10', 'text-halo-width': 1.5 },
      },
      {
        id: 'place-major',
        type: 'symbol' as const,
        source: 'openmaptiles',
        'source-layer': 'place',
        filter: ['in', 'class', 'city', 'town', 'state'],
        layout: {
          'text-field': ['coalesce', ['get', 'name:latin'], ['get', 'name']],
          'text-font': ['Noto Sans Bold'],
          'text-size': ['interpolate', ['linear'], ['zoom'], 6, 11, 12, 16],
          'text-max-width': 8,
        },
        paint: { 'text-color': '#A9A69E', 'text-halo-color': '#0E0E10', 'text-halo-width': 2 },
      },
    ],
  };

  const ZONE_COLORS = HR_ZONE_COLOR_BY_INDEX;

  const HR_LEGEND_ZONES = [1, 2, 3, 4, 5] as const;

  let {
    latlng = [],
    polyline = null,
    heartrate = undefined,
    time = undefined,
    zones = undefined,
    hero = false,
    heroHeightClass = 'h-[260px]',
  }: {
    latlng?: [number, number][];
    polyline?: string | null;
    heartrate?: number[];
    /** Stream time in seconds; required when route point count ≠ heartrate length. */
    time?: number[];
    zones?: ZoneDef[];
    /** Full-bleed header map (no card, title or legend) for the workout detail hero. */
    hero?: boolean;
    /** Hero map height (Tailwind class); the wide Training log uses a taller hero. */
    heroHeightClass?: string;
  } = $props();

  const PREVIEW_HEIGHT = $derived(
    hero ? heroHeightClass : 'h-[240px] md:h-[min(28rem,52vh)] md:min-h-[22rem]'
  );

  const routeLatLng = $derived<[number, number][]>(
    latlng.length >= 2 ? latlng : polyline ? decodePolyline(polyline) : []
  );

  const hrMode = $derived(Boolean(heartrate?.length && zones?.length && routeLatLng.length >= 2));

  /**
   * What the map is built for: point count, first and last point and bounding box (so a route
   * that differs only in the middle but reaches elsewhere still refits). The workout page swaps
   * cached streams for fresh ones with equal content but a new array, and rebuilding the map
   * for that (new WebGL context, style and tiles) is the slow path; data changes under the
   * same route go through `setData` instead.
   */
  const routeKey = $derived.by(() => {
    const r = routeLatLng;
    if (r.length < 2) return '';
    const a = r[0];
    const b = r[r.length - 1];
    let s = Infinity;
    let w = Infinity;
    let nth = -Infinity;
    let e = -Infinity;
    for (const [lat, lng] of r) {
      if (lat < s) s = lat;
      if (lat > nth) nth = lat;
      if (lng < w) w = lng;
      if (lng > e) e = lng;
    }
    return `${r.length}|${a[0]},${a[1]}|${b[0]},${b[1]}|${s},${w},${nth},${e}`;
  });

  let mapContainer = $state<HTMLDivElement | null>(null);
  let mapInstance = $state<MapLibreMap | null>(null);
  /** Set once the map's style has loaded and the route sources and layers exist. */
  let routeLayersMap = $state<MapLibreMap | null>(null);
  /** The inputs the route sources were last filled from, so an unchanged set isn't pushed again. */
  let routeDataInputs: readonly unknown[] = [];
  /** The routeKey that routeLayersMap was built for. */
  let routeLayersKey = '';
  let clientReady = $state(false);
  let mapExpanded = $state(false);

  let workerUrlSet = false;

  let closeButton = $state<HTMLButtonElement | null>(null);
  let focusBeforeOpen: HTMLElement | null = null;

  // The expanded map gets its own history entry (lib/actions/historyOverlay), so the phone's
  // Back gesture or the browser's Back button closes the map first instead of leaving the
  // workout; closing it any other way (or unmounting on resize) removes the entry again.
  useHistoryOverlay(() => mapExpanded, () => collapseMap());

  function openMap() {
    focusBeforeOpen = document.activeElement as HTMLElement | null;
    mapExpanded = true;
  }

  /** Close button, backdrop or Esc. */
  function closeMap() {
    collapseMap();
  }

  function collapseMap() {
    if (!mapExpanded) return;
    mapExpanded = false;
    // The expand button is re-created on close; focus the new one, else what had focus.
    void tick().then(() => {
      const expand = mapContainer?.parentElement?.querySelector<HTMLElement>('.explore-overlay');
      (expand ?? (focusBeforeOpen?.isConnected ? focusBeforeOpen : null))?.focus({ preventScroll: true });
      focusBeforeOpen = null;
    });
  }

  // Put focus in the expanded map dialog so screen readers and keyboards land on it.
  $effect(() => {
    if (mapExpanded && closeButton) closeButton.focus({ preventScroll: true });
  });

  let mapPanel = $state<HTMLDivElement | null>(null);

  function onWindowKeydown(e: KeyboardEvent) {
    if (!mapExpanded) return;
    if (e.key === 'Escape') {
      closeMap();
      return;
    }
    // aria-modal: keep Tab / Shift+Tab inside the expanded map (close button, map, attribution).
    if (e.key === 'Tab' && mapPanel) {
      // Move focus ourselves: MapLibre keeps hidden focusable controls in the panel, so the
      // browser's own order can step past the last visible one and out of the dialog.
      // MapLibre's attribution toggle is a <summary>, which the shared list leaves out.
      const extra = Array.from(mapPanel.querySelectorAll<HTMLElement>('summary'));
      const items = [...focusableWithin(mapPanel), ...extra]
        .filter((el) => el.getClientRects().length > 0)
        .sort((a, b) => (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1));
      if (items.length === 0) return;
      e.preventDefault();
      const at = items.indexOf(document.activeElement as HTMLElement);
      const next =
        at === -1
          ? e.shiftKey
            ? items.length - 1
            : 0
          : (at + (e.shiftKey ? -1 : 1) + items.length) % items.length;
      items[next].focus();
    }
  }

  function bumpMapResize() {
    if (!mapInstance) return;
    requestAnimationFrame(() => {
      mapInstance?.resize();
      requestAnimationFrame(() => mapInstance?.resize());
    });
  }

  function fitMapToRoute(
    map: MapLibreMap,
    coords: [number, number][],
    LngLatBounds: typeof import('maplibre-gl').LngLatBounds
  ) {
    if (coords.length < 2) return;
    const bounds = coords.reduce(
      (b, c) => b.extend(c),
      new LngLatBounds(coords[0], coords[0])
    );
    map.fitBounds(bounds, { padding: 48, animate: false });
  }

  function setMapInteractive(map: MapLibreMap, enabled: boolean) {
    const toggle = enabled ? 'enable' : 'disable';
    map.dragPan[toggle]();
    map.dragRotate[toggle]();
    map.scrollZoom[toggle]();
    map.boxZoom[toggle]();
    map.doubleClickZoom[toggle]();
    map.touchZoomRotate[toggle]();
    map.touchPitch[toggle]();
    map.keyboard[toggle]();
  }

  function routeCoordsLngLat(): [number, number][] {
    return routeLatLng.map(([lat, lng]) => [lng, lat] as [number, number]);
  }

  async function syncMapExpandedState(expanded: boolean) {
    const map = mapInstance;
    if (!map || routeLatLng.length < 2) return;

    setMapInteractive(map, expanded);
    bumpMapResize();

    const ml = await import('maplibre-gl');
    if (!mapInstance) return;

    // On open: start fitted to the route. On close: undo pan/zoom from the session.
    fitMapToRoute(mapInstance, routeCoordsLngLat(), ml.LngLatBounds);
  }

  async function ensureWorker(ml: typeof import('maplibre-gl')) {
    if (workerUrlSet || !browser) return;
    const workerMod = await import('maplibre-gl/dist/maplibre-gl-csp-worker.js?url');
    const url = workerMod.default as string;
    ml.setWorkerUrl(url);
    workerUrlSet = true;
  }

  onMount(() => {
    clientReady = true;
    return () => {
      routeLayersMap = null;
      mapInstance?.remove();
      mapInstance = null;
    };
  });

  $effect(() => {
    if (!browser) return;
    document.body.style.overflow = mapExpanded ? 'hidden' : '';
    return () => {
      document.body.style.overflow = '';
    };
  });

  $effect(() => {
    const expanded = mapExpanded;
    mapInstance;
    void tick().then(() => syncMapExpandedState(expanded));
  });

  $effect(() => {
    routeKey;
    untrack(() => closeMap());
  });

  function getZone(bpm: number, zoneList: ZoneDef[]): number {
    if (!Number.isFinite(bpm) || bpm <= 0) return 0;
    return bpmToHrZone(zoneList, bpm);
  }

  function resampleHrToRoute(
    numCoords: number,
    hr: number[],
    timeSec: number[] | undefined
  ): number[] {
    if (numCoords < 1 || !hr.length) return [];
    if (numCoords === hr.length) return hr;

    const tArr =
      timeSec?.length === hr.length ? timeSec : hr.map((_, i) => i);
    const tMin = tArr[0] ?? 0;
    const tMax = tArr[tArr.length - 1] ?? hr.length - 1;
    const span = tMax - tMin;

    const out: number[] = new Array(numCoords);
    for (let i = 0; i < numCoords; i++) {
      const frac = numCoords <= 1 ? 0 : i / (numCoords - 1);
      const targetT = span > 0 ? tMin + frac * span : tMin;
      const idx = Math.min(d3.bisectLeft(tArr, targetT), hr.length - 1);
      out[i] = hr[idx];
    }
    return out;
  }

  function buildHrMergedLineFeatures(
    coords: [number, number][],
    hr: number[],
    zoneList: ZoneDef[]
  ): GeoJSON.Feature[] {
    const n = coords.length;
    if (n < 2) return [];

    const features: GeoJSON.Feature[] = [];
    let runCoords: [number, number][] | null = null;
    let runColor: string | null = null;

    const flushRun = (): void => {
      if (!runCoords || runCoords.length < 2 || runColor == null) {
        runCoords = null;
        runColor = null;
        return;
      }
      features.push({
        type: 'Feature',
        properties: { color: runColor },
        geometry: {
          type: 'LineString',
          coordinates: [...runCoords],
        },
      });
      runCoords = null;
      runColor = null;
    };

    for (let i = 0; i < n - 1; i++) {
      const bpm = hr[i];
      const z = bpm == null || !Number.isFinite(bpm) ? 0 : getZone(bpm, zoneList);
      const color = ZONE_COLORS[z] ?? ZONE_COLORS[0];

      if (runColor !== color) {
        flushRun();
        runColor = color;
        runCoords = [coords[i], coords[i + 1]];
      } else {
        runCoords!.push(coords[i + 1]);
      }
    }
    flushRun();
    return features;
  }

  function buildRouteCasingGeoJson(coords: [number, number][]): GeoJSON.FeatureCollection {
    return {
      type: 'FeatureCollection',
      features: [
        {
          type: 'Feature',
          properties: {},
          geometry: { type: 'LineString', coordinates: coords },
        },
      ],
    };
  }

  function buildRouteGeoJson(
    coords: [number, number][],
    hr: number[] | undefined,
    zoneList: ZoneDef[] | undefined,
    timeSec: number[] | undefined
  ): GeoJSON.FeatureCollection {
    const useHr = Boolean(hr?.length && zoneList?.length);

    if (useHr && hr && zoneList) {
      const hrAligned = resampleHrToRoute(coords.length, hr, timeSec);
      const features = buildHrMergedLineFeatures(coords, hrAligned, zoneList);
      return { type: 'FeatureCollection', features };
    }

    return {
      type: 'FeatureCollection',
      features: [
        {
          type: 'Feature',
          properties: {},
          geometry: {
            type: 'LineString',
            coordinates: coords,
          },
        },
      ],
    };
  }

  function buildEndpointsGeoJson(coords: [number, number][]): GeoJSON.FeatureCollection {
    return {
      type: 'FeatureCollection',
      features: [
        {
          type: 'Feature',
          properties: { color: '#00C8A8' },
          geometry: { type: 'Point', coordinates: coords[0] },
        },
        {
          type: 'Feature',
          properties: { color: '#F07178' },
          geometry: { type: 'Point', coordinates: coords[coords.length - 1] },
        },
      ],
    };
  }

  type RouteSourcesData = {
    casing: GeoJSON.FeatureCollection;
    route: GeoJSON.FeatureCollection;
    endpoints: GeoJSON.FeatureCollection;
    useHr: boolean;
  };

  function buildRouteSourcesData(
    coords: [number, number][],
    hrStream: number[] | undefined,
    zoneList: ZoneDef[] | undefined,
    timeSec: number[] | undefined
  ): RouteSourcesData {
    return {
      casing: buildRouteCasingGeoJson(coords),
      route: buildRouteGeoJson(coords, hrStream, zoneList, timeSec),
      endpoints: buildEndpointsGeoJson(coords),
      useHr: Boolean(hrStream?.length && zoneList?.length),
    };
  }

  const routeLineColor = (useHr: boolean): DataDrivenPropertyValueSpecification<string> =>
    useHr ? ['get', 'color'] : '#7FB4FF';

  // Route data → the map's sources. Every reactive input is read here synchronously, so a
  // change to the route, heart rate, time or zones repaints the line in place.
  $effect(() => {
    const map = routeLayersMap;
    const key = routeKey;
    const route = routeLatLng;
    const hrStream = heartrate;
    const zoneList = zones;
    const timeSec = time;
    // A new route rebuilds the map (effect below); don't push it into the old one first.
    if (!map || route.length < 2 || key !== routeLayersKey) return;
    const inputs = [route, hrStream, zoneList, timeSec];
    if (inputs.every((v, i) => v === routeDataInputs[i])) return;
    // Casing and endpoints depend on the route alone: an HR / zone / time update leaves them be.
    const routeChanged = route !== routeDataInputs[0];
    routeDataInputs = inputs;
    try {
      const coords = routeCoordsLngLat();
      if (routeChanged) {
        (map.getSource('route-casing') as GeoJSONSource | undefined)?.setData(
          buildRouteCasingGeoJson(coords)
        );
        (map.getSource('endpoints') as GeoJSONSource | undefined)?.setData(
          buildEndpointsGeoJson(coords)
        );
      }
      (map.getSource('route') as GeoJSONSource | undefined)?.setData(
        buildRouteGeoJson(coords, hrStream, zoneList, timeSec)
      );
      if (map.getLayer('route-line')) {
        const useHr = Boolean(hrStream?.length && zoneList?.length);
        map.setPaintProperty('route-line', 'line-color', routeLineColor(useHr));
      }
    } catch (err) {
      console.warn('[GpsTrace] Failed to update route data', err);
    }
  });

  // Builds the map. Keyed on `routeKey` (not the route array) so a same-content data swap keeps
  // the map; the effect above pushes the data.
  $effect(() => {
    const key = routeKey;
    if (!browser || !clientReady || !key || !mapContainer) return;

    let cancelled = false;
    let ro: ResizeObserver | null = null;

    void (async () => {
      await tick();
      const ml = await import('maplibre-gl');
      await ensureWorker(ml);

      if (cancelled || !mapContainer) return;

      routeLayersMap = null;
      mapInstance?.remove();
      mapInstance = null;

      const { Map, LngLatBounds } = ml;

      const map = new Map({
        container: mapContainer,
        style: STYLE as import('maplibre-gl').StyleSpecification,
        attributionControl: { compact: true },
      });

      if (cancelled) {
        map.remove();
        return;
      }
      mapInstance = map;

      // MapLibre's compact attribution starts expanded and only collapses on user
      // interaction, which never happens on this non-interactive card map. Collapse it
      // to the (i) button; the full text opens from the button in the explore view.
      const collapseAttribution = () => {
        const el = map.getContainer().querySelector('.maplibregl-ctrl-attrib');
        el?.classList.remove('maplibregl-compact-show');
        el?.removeAttribute('open');
      };
      collapseAttribution();
      map.once('load', collapseAttribution);

      map.on('error', (e) => {
        console.warn('[GpsTrace] MapLibre error', e.error);
      });

      map.on('load', () => {
        if (cancelled) return;
        // The route may have changed (or emptied) after this map was built but before the
        // effect's teardown ran; that map is about to be replaced, so leave it bare.
        if (untrack(() => routeKey) !== key) return;
        // Draw the current data straight away; the data effect takes over from here.
        const inputs = untrack(() => [routeLatLng, heartrate, zones, time] as const);
        if (inputs[0].length < 2) return;
        const coords = inputs[0].map(([lat, lng]) => [lng, lat] as [number, number]);
        const data = buildRouteSourcesData(coords, inputs[1], inputs[2], inputs[3]);
        routeDataInputs = inputs;
        try {
          // Dark casing keeps the route separated from roads/labels on the dark basemap,
          // with or without HR zone coloring.
          map.addSource('route-casing', { type: 'geojson', data: data.casing });
          map.addLayer({
            id: 'route-line-casing',
            type: 'line',
            source: 'route-casing',
            layout: {
              'line-cap': 'round',
              'line-join': 'round',
            },
            paint: {
              'line-color': '#141416',
              'line-opacity': 0.92,
              'line-width': 11,
            },
          });

          map.addSource('route', { type: 'geojson', data: data.route });
          map.addLayer({
            id: 'route-line',
            type: 'line',
            source: 'route',
            layout: { 'line-cap': 'round', 'line-join': 'round' },
            paint: {
              'line-color': routeLineColor(data.useHr),
              'line-width': 5,
              'line-opacity': 1,
            },
          });

          map.addSource('endpoints', { type: 'geojson', data: data.endpoints });
          map.addLayer({
            id: 'endpoints-layer',
            type: 'circle',
            source: 'endpoints',
            paint: {
              'circle-radius': 7,
              'circle-color': ['get', 'color'],
              'circle-stroke-width': 2,
              'circle-stroke-color': '#141416',
            },
          });

          fitMapToRoute(map, coords, LngLatBounds);
          setMapInteractive(map, mapExpanded);
          routeLayersKey = key;
          routeLayersMap = map;
        } catch (err) {
          console.warn('[GpsTrace] Failed to add route layers', err);
        }

        bumpMapResize();
        map.once('idle', bumpMapResize);
      });

      if (mapContainer) {
        ro = new ResizeObserver(() => map.resize());
        ro.observe(mapContainer);
        bumpMapResize();
      }
    })();

    return () => {
      cancelled = true;
      ro?.disconnect();
      routeLayersMap = null;
      mapInstance?.remove();
      mapInstance = null;
    };
  });

</script>

<svelte:window onkeydown={onWindowKeydown} />

<div class={hero ? '' : 'bg-bg2 border border-border rounded-2xl p-4'}>
  {#if !hero}<p class="text-[11px] font-medium text-text1 mb-3 font-sans">Route</p>{/if}

  {#if routeLatLng.length < 2}
    <div class="text-text2 text-[11px] text-center py-8">No GPS data</div>
  {:else}
    <div class="gps-map-slot {PREVIEW_HEIGHT}">
      <div class="gps-map-shell" class:expanded={mapExpanded} class:hero={hero && !mapExpanded}>
        {#if mapExpanded}
          <button
            type="button"
            class="map-backdrop"
            tabindex="-1"
            aria-hidden="true"
            onclick={closeMap}
          ></button>
        {/if}

        <div
          bind:this={mapPanel}
          class="map-panel"
          class:expanded={mapExpanded}
          role={mapExpanded ? 'dialog' : undefined}
          aria-modal={mapExpanded ? 'true' : undefined}
          aria-label={mapExpanded ? 'Route map' : undefined}
        >
          {#if mapExpanded}
            <button
              type="button"
              class="map-close"
              aria-label="Close map"
              bind:this={closeButton}
              onclick={closeMap}
            >
              <UiIcon name="close" size={16} />
            </button>
          {/if}

          <div
            bind:this={mapContainer}
            class="map-host"
            class:interactive={mapExpanded}
          ></div>

          {#if !mapExpanded}
            <button
              type="button"
              class="explore-overlay"
              aria-label="Expand map"
              onclick={openMap}
            ></button>
            {#if hero}
              <span aria-hidden="true" class="pointer-events-none absolute right-4 bottom-9 z-10 flex h-10 w-10 items-center justify-center rounded-xl border border-border bg-bg0/80 text-text0">
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7"></path></svg>
              </span>
            {/if}
          {/if}
        </div>
      </div>
    </div>

    {#if hero}
      <!-- hero map: no legend -->
    {:else if hrMode}
      <div class="mt-2 flex flex-wrap items-center gap-3 text-[11px] font-mono text-text2">
        {#each HR_LEGEND_ZONES as z (z)}
          <span class="inline-flex items-center gap-1.5">
            <span
              class="shrink-0 rounded-full"
              style="width: 8px; height: 8px; background: {ZONE_COLORS[z]};"
            ></span>
            {formatHrZoneTitle(z)}
          </span>
        {/each}
      </div>
    {:else}
      <div class="mt-2 flex flex-wrap items-center gap-3 text-[11px] font-mono text-text2">
        <span class="inline-flex items-center gap-1.5">
          <span class="h-2 w-2 shrink-0 rounded-full bg-teal"></span>
          Start
        </span>
        <span class="inline-flex items-center gap-1.5">
          <span class="h-2 w-2 shrink-0 rounded-full bg-red"></span>
          End
        </span>
      </div>
    {/if}
  {/if}
</div>

<style>
  .gps-map-slot {
    position: relative;
    width: 100%;
  }

  .gps-map-shell {
    position: relative;
    width: 100%;
    height: 100%;
    overflow: hidden;
    border-radius: 1rem;
    border: 1px solid var(--border, #26262B);
    background: var(--bg1, #141416);
  }

  .gps-map-shell.hero {
    border: none;
    border-radius: 0;
  }

  .gps-map-shell.expanded {
    position: fixed;
    inset: 0;
    z-index: 100;
    width: auto;
    height: auto;
    border-radius: 0;
    border: none;
    overflow: visible;
    background: transparent;
  }

  .map-backdrop {
    position: absolute;
    inset: 0;
    border: none;
    padding: 0;
    margin: 0;
    cursor: pointer;
    background: rgba(14, 14, 16, 0.8);
    display: block;
  }

  .map-panel {
    position: relative;
    width: 100%;
    height: 100%;
    display: flex;
    flex-direction: column;
    overflow: hidden;
    border-radius: inherit;
  }

  .map-panel.expanded {
    position: absolute;
    left: 0;
    right: 0;
    bottom: 0;
    width: 100%;
    height: min(92dvh, 100%);
    border-radius: 16px 16px 0 0;
    background: var(--bg1, #141416);
    border-top: 1px solid var(--border, #26262B);
    transform: translateY(100%);
    transition: transform 0.25s ease;
    z-index: 1;
  }

  .gps-map-shell.expanded .map-panel.expanded {
    transform: translateY(0);
  }

  @media (min-width: 768px) {
    .map-panel.expanded {
      inset: auto;
      top: 50%;
      left: 50%;
      right: auto;
      bottom: auto;
      width: min(720px, 92vw);
      height: min(80vh, 640px);
      border-radius: 16px;
      border: 1px solid var(--border, #26262B);
      transform: translate(-50%, -50%);
      transition: none;
    }

    .gps-map-shell.expanded .map-panel.expanded {
      transform: translate(-50%, -50%);
    }
  }

  .map-close {
    position: absolute;
    top: max(8px, env(safe-area-inset-top, 0px));
    right: 12px;
    width: 36px;
    height: 36px;
    display: flex;
    align-items: center;
    justify-content: center;
    border: 1px solid var(--border, #26262B);
    border-radius: 10px;
    background: var(--bg3);
    color: var(--text1, #A9A69E);
    cursor: pointer;
    line-height: 1;
    z-index: 2;
  }

  .map-close:hover {
    background: var(--border);
  }

  .map-host {
    flex: 1;
    min-height: 0;
    width: 100%;
    position: relative;
    pointer-events: none;
  }

  .map-host.interactive {
    pointer-events: auto;
  }

  /* Keep the attribution small when it is opened (it is collapsed by default). */
  .map-host :global(.maplibregl-ctrl-attrib-inner) {
    font-size: 10px;
    line-height: 14px;
  }

  /* Hero map: the workout sheet overlaps the bottom 24px and the expand icon sits
     bottom-right, so the (license-required) attribution moves bottom-left, above the
     overlap, and is dimmed until tapped. */
  .gps-map-shell.hero :global(.maplibregl-ctrl-bottom-right) {
    right: auto;
    left: 4px;
    bottom: 28px;
  }
  .gps-map-shell.hero :global(.maplibregl-ctrl-attrib.maplibregl-compact:not(.maplibregl-compact-show)) {
    opacity: 0.45;
  }

  .map-host:not(.interactive) :global(.maplibregl-canvas-container),
  .map-host:not(.interactive) :global(.maplibregl-canvas) {
    pointer-events: none !important;
  }

  .explore-overlay {
    position: absolute;
    inset: 0;
    z-index: 10;
    border: none;
    padding: 0;
    margin: 0;
    cursor: pointer;
    background: transparent;
  }
</style>
