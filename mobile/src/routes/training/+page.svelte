<script module lang="ts">
  import { WEEK_STARTS_ON } from '$lib/utils/week';
  import { SvelteMap, SvelteSet } from 'svelte/reactivity';

  const workoutAnalysisMemo = new SvelteMap<string, string | null>();
</script>

<script lang="ts">
  import GarminAttribution from '$lib/components/GarminAttribution.svelte';
  import GarminDataNotes from '$lib/components/GarminDataNotes.svelte';
  import { hasGarminLink, workoutFromGarmin, workoutGarminLabel } from '$lib/utils/garminConnect';
  import Spinner from '$lib/components/ui/Spinner.svelte';
  import UiIcon from '$lib/components/ui/UiIcon.svelte';
  import EmptyStateCard from '$lib/components/ui/EmptyStateCard.svelte';
  import LoadErrorCard from '$lib/components/dashboard/LoadErrorCard.svelte';
  import ManualWorkoutDetail from '$lib/components/workout/ManualWorkoutDetail.svelte';
  import { isManualWorkout, workoutEffort } from '$lib/utils/manualWorkout';
  import { formatRpe } from '$lib/utils/rpe';
  import { confirm } from '$lib/confirm';
  import WeekNavigator from '$lib/components/WeekNavigator.svelte';
  import { pageHeader, claimPageHeader } from '$lib/stores/pageHeader.svelte';
  import { athleteStore } from '$lib/stores/athleteStore.svelte';
  import { authStore } from '$lib/stores/authStore.svelte';
  import { api, errorMessage } from '$lib/api';
  import { notice } from '$lib/notice.svelte';
  import { goto } from '$app/navigation';
  import { backTo, previousEntryPath } from '$lib/nav';
  import { resolve } from '$app/paths';
  import { page } from '$app/stores';
  import { endOfWeek, format, startOfWeek } from 'date-fns';
  import { today as currentDay } from '$lib/stores/today';
  import { workoutStrainContribution } from '$lib/utils/bodyWide';
  import { untrack } from 'svelte';
  import {
    mergeWorkoutZoneDefs,
    HR_ZONE_HEX,
    formatZoneBpmRange,
    canonicalHrZoneShortName,
    hrZoneAnchorLabel,
  } from '$lib/hrZoneDisplay';
  import {
    getActivityDetail,
    hydrateActivityStreams,
    refetchWorkoutFromStrava,
    streamsHaveVelocity,
    streamsHaveHeartrate,
    type ActivityStreams,
    type ActivityLap,
    type ActivityIntervals,
    type ActivityZones,
  } from '$lib/services/activityService';
  import {
    getCachedWorkoutDetail,
    loadCachedWorkoutDetail,
    saveWorkoutDetailToCache,
    clearWorkoutDetailFromCache,
    preloadWorkoutDetail,
    type WorkoutDetailEntry,
  } from '$lib/stores/workoutDetailCache';
  import { getCacheOwner } from '$lib/stores/cacheOwner';
  import { formatElevationMeters, normalizeUnits, weekDistanceParts } from '$lib/utils/units';
  import { supportsPaceChart } from '$lib/utils/paceChart';
  import { intervalsToSplits, lapsToSplits } from '$lib/utils/lapSplits';
  import { newestByStart } from '$lib/utils/localDay';
  import StreamCharts from '$lib/components/workout/StreamCharts.svelte';
  import GpsTrace from '$lib/components/workout/GpsTrace.svelte';
  import LapStrip from '$lib/components/workout/LapStrip.svelte';
  import DataSources from '$lib/components/workout/DataSources.svelte';
  import SplitsTable from '$lib/components/workout/SplitsTable.svelte';
  import WorkoutPlanPanel from '$lib/components/linking/WorkoutPlanPanel.svelte';
  import AddActivityModal from '$lib/components/AddActivityModal.svelte';
  import WideTrainingList from '$lib/components/wide/training/WideTrainingList.svelte';
  import WideWorkoutDetail from '$lib/components/wide/training/WideWorkoutDetail.svelte';
  import WorkoutEffort from '$lib/components/workout/WorkoutEffort.svelte';
  import { viewport } from '$lib/stores/viewport.svelte';
  import {
    activityMeta as formatActivityMeta,
    formatAvgPower,
    formatMMSS,
    getDurationSecs,
    getHrZonePcts,
    getHrZonePctsTopDown,
    getWorkoutLabel,
    hasAnyHrZone,
    sportIcon,
    recordingFeatures,
    distanceTile,
    durationTile,
    durationTileLabel,
    streamEndSecs,
    freeAnalysisText,
    weekEyebrow,
    formatHoursMinutes,
  } from '$lib/utils/trainingFormat';

  let addActivityOpen = $state(false);
  // Deep link from other tabs' empty states: /training?log=1 opens the log form once.
  $effect(() => {
    if ($page.url.searchParams.get('log') !== '1') return;
    const url = new URL($page.url);
    url.searchParams.delete('log');
    // Through the router (not the raw history API), so SvelteKit and the history map agree.
    // Open the form once the URL is clean: its Back entry must sit above the replaced one.
    void goto(url.pathname + url.search + url.hash, { replaceState: true, keepFocus: true, noScroll: true }).then(() => {
      addActivityOpen = true;
    });
  });
  let editActivityOpen = $state(false);
  let editingWorkout = $state<any>(null);

  const measurementUnitsForModal = $derived(
    (athleteStore.profile as any)?.measurement_units === 'imperial' ? 'imperial' : 'metric'
  );

  async function handleActivitySaved(payload: object) {
    await athleteStore.addWorkout(payload);
  }

  async function handleActivityUpdated(payload: object) {
    const workoutId = editingWorkout?.id ?? selectedWorkout?.id;
    if (!workoutId) throw new Error('No workout selected');

    // Throws ApiError on failure; AddActivityModal shows it and stays open.
    const result = await athleteStore.updateWorkout(workoutId, payload);

    if (typeof result === 'object') {
      const updated = { ...selectedWorkout, ...result };
      selectedWorkout = updated;
      editingWorkout = updated;
      return;
    }

    const match = (athleteStore.workouts || []).find((w) => String(w?.id) === String(workoutId));
    if (match) {
      selectedWorkout = match;
      editingWorkout = match;
    }
  }

  /** Effort row: PATCH the session RPE (null clears it); the server recomputes strain, the refresh brings the day's back. */
  async function saveSelectedRpe(rpe: number | null) {
    const workoutId = selectedWorkout?.id;
    if (!workoutId) throw new Error('No workout selected');
    const result = await athleteStore.updateWorkout(workoutId, { rpe });
    const match = (athleteStore.workouts || []).find((w) => String(w?.id) === String(workoutId));
    if (String(selectedWorkout?.id) !== String(workoutId)) return;
    selectedWorkout = typeof result === 'object' ? { ...selectedWorkout, ...(match ?? {}), ...result } : (match ?? { ...selectedWorkout, rpe });
  }

  let metric = $state('history');
  const tabs = ['load', 'history']; // Simplified tabs for now as pace/zones need complex processing
  // Avoid UI flicker: `syncStatus` can be briefly null/undefined even when workouts are loaded.
  // Only show "No Training Data" once we know initial load is done and we truly have no workouts.
  const hasWorkouts = $derived(athleteStore.workouts?.length > 0);
  const isConnected = $derived(
    athleteStore.syncStatus
      ? Object.values(athleteStore.syncStatus?.integrations || {}).some((i: any) => i.connected)
      : true
  );
  let checkingSync = $state(false);
  async function checkSync() {
    checkingSync = true;
    try {
      await athleteStore.fetchAll(true);
    } finally {
      checkingSync = false;
    }
  }
  const showNoTrainingData = $derived(athleteStore.initialLoadDone && !athleteStore.loading && !isConnected && !hasWorkouts);

  let selectedWorkout = $state<any>(null);
  $effect(() => {
    const workouts = athleteStore.workouts;
    if (!workouts?.length) return;

    // Background preload the most recent workout
    const latest = newestByStart(workouts);
    if (latest?.id) {
      void preloadWorkoutDetail(latest.id);
    }
  });

  function onWorkoutCardIntent(workoutId: string) {
    void preloadWorkoutDetail(workoutId);
  }

  let workoutAnalysisText = $state<string | null>(null);
  let workoutAnalysisLoading = $state(false);

  let detailStreams = $state<ActivityStreams | null>(null);
  let detailLaps = $state<ActivityLap[]>([]);
  let detailIntervals = $state<ActivityIntervals | null>(null);
  let detailZones = $state<ActivityZones | null>(null);
  let detailLoading = $state(false);
  let detailHydrating = $state(false);
  let detailError = $state<string | null>(null);
  /** The detail request failed with nothing cached: Charts / Laps show Retry, not "no laps". */
  let detailLoadFailed = $state(false);
  let detailRepulling = $state(false);
  let detailReloadEpoch = $state(0);
  let lastRepullWorkoutId = $state<string | null>(null);
  let repullDismissedWorkoutIds = new SvelteSet<string>();

  const mergedHrZoneDefs = $derived(
    mergeWorkoutZoneDefs(detailZones?.zones, athleteStore.profile?.hr_zones?.zones)
  );

  const measurementUnits = $derived(
    normalizeUnits((athleteStore.profile as { measurement_units?: string })?.measurement_units)
  );

  function hasActivityDetailSource(w: any): boolean {
    return Boolean(w?.id);
  }


  /** True when streams/laps/intervals loaded enough for the detail charts to render. */
  const detailChartsReady = $derived.by(() => {
    const w = selectedWorkout;
    if (!hasActivityDetailSource(w) || detailLoading || detailRepulling) {
      return false;
    }
    if (detailError) return false;

    const hasHrStream = (detailStreams?.time_series?.heartrate?.length ?? 0) > 1;
    const hasRoute = (detailStreams?.time_series?.latlng?.length ?? 0) > 1;
    const hasIntervals = (detailIntervals?.intervals?.length ?? 0) >= 2;

    if (w.sport === 'row') {
      return hasIntervals && (hasHrStream || hasRoute);
    }
    return hasHrStream || hasRoute || detailLaps.length >= 2;
  });

  const showRepullDataButton = $derived.by(() => {
    const w = selectedWorkout;
    if (!w?.strava_activity_id) return false;
    if (repullDismissedWorkoutIds.has(w.id)) return false;
    if (detailLoading) return false;
    if (detailRepulling) return true;
    return !detailChartsReady;
  });

  const detailMissingPaceStream = $derived(
    Boolean(selectedWorkout && supportsPaceChart(selectedWorkout.sport)) &&
      Boolean(detailStreams) &&
      !streamsHaveVelocity(detailStreams) &&
      (detailStreams?.time_series?.heartrate?.length ?? 0) > 1
  );

  const detailSplits = $derived.by(() => {
    const w = selectedWorkout;
    if (!w) return { splits: [], source: 'laps' as string, fromLaps: false };
    const sport = w.sport ?? '';
    if (sport === 'row' && (detailIntervals?.intervals?.length ?? 0) > 0) {
      return {
        splits: intervalsToSplits(detailIntervals!.intervals),
        source: detailIntervals?.source ?? 'laps',
        fromLaps: false,
      };
    }
    if (detailLaps.length >= 2) {
      return {
        // Lap numbers shown 1-based: Garmin's lap_index starts at 0, Strava's at 1.
        splits: lapsToSplits(detailLaps, sport, measurementUnits).map((s, i) => ({ ...s, split_number: i + 1 })),
        source: 'laps',
        fromLaps: true,
      };
    }
    return { splits: [], source: 'laps', fromLaps: false };
  });


  const showSplitsTable = $derived(detailSplits.splits.length >= 2);

  $effect(() => {
    const w = selectedWorkout;
    if (
      !w?.id ||
      w.id !== lastRepullWorkoutId ||
      !detailChartsReady ||
      detailRepulling ||
      detailLoading
    ) {
      return;
    }
    repullDismissedWorkoutIds.add(w.id);
    lastRepullWorkoutId = null;
  });

  // Week selector (History tab)
  // Source of truth is the picked day (YYYY-MM-DD). We derive the Monday week start from it.
  let weekPickerValue = $state(format(new Date(), 'yyyy-MM-dd'));

  function openWorkout(w: { id?: string; started_at?: string }) {
    if (!w?.id) return;
    metric = 'history';
    if (w.started_at) {
      weekPickerValue = format(new Date(w.started_at), 'yyyy-MM-dd');
    }
    const target = resolve(`/training?workout_id=${encodeURIComponent(String(w.id))}`);
    if ($page.url.searchParams.get('workout_id') === String(w.id)) {
      const match = (athleteStore.workouts || []).find((x) => String(x?.id) === String(w.id));
      if (match) selectedWorkout = match;
      return;
    }
    if (viewport.wide) {
      // Master–detail: picking a row swaps the detail, it isn't a new page.
      goto(target, { keepFocus: true, noScroll: true, replaceState: true });
      return;
    }
    // Push the detail on top of the list, so Back (incl. Android's) returns to the list.
    goto(target, { keepFocus: true, noScroll: true });
  }

  /**
   * True when the history entry before this one is the training list (no workout open). Read
   * from the layout's history map, not component state, so it survives a remount (e.g. after
   * detail → Plan → Back).
   */
  function previousIsTrainingList(): boolean {
    const prev = previousEntryPath();
    if (!prev) return false;
    const u = new URL(prev, 'http://x');
    return u.pathname === '/training' && !u.searchParams.has('workout_id') && !u.searchParams.has('log');
  }

  function closeWorkout() {
    if ($page.url.searchParams.has('workout_id')) {
      if (previousIsTrainingList()) {
        // Pop back to the list entry: closing then Back no longer reopens the workout.
        backTo('/training');
      } else {
        goto(resolve('/training'), { keepFocus: true, noScroll: true, replaceState: true });
      }
    } else {
      selectedWorkout = null;
    }
  }

  function parseDateInputLocal(value: string): Date {
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value || '');
    if (!m) {
      const parsed = new Date(value);
      return Number.isNaN(parsed.getTime()) ? new Date() : parsed;
    }
    const y = Number(m[1]);
    const mo = Number(m[2]);
    const d = Number(m[3]);
    // Use local time to avoid timezone shifting when parsing YYYY-MM-DD
    return new Date(y, mo - 1, d, 12, 0, 0, 0);
  }

  $effect(() => {
    if (!weekPickerValue) weekPickerValue = format(new Date(), 'yyyy-MM-dd');
  });

  const selectedWeekStart = $derived.by(() => startOfWeek(parseDateInputLocal(weekPickerValue), { weekStartsOn: WEEK_STARTS_ON }));
  const selectedWeekEnd = $derived(endOfWeek(selectedWeekStart, { weekStartsOn: WEEK_STARTS_ON }));
  // Load older workouts when this view reaches back past what's loaded (the store starts with
  // the newest 200 workouts / 60 days of biometrics).
  $effect(() => {
    const day = format(selectedWeekStart, 'yyyy-MM-dd');
    untrack(() => {
      void athleteStore.ensureWorkoutsFrom(day);
    });
  });


  const workoutIdFromUrl = $derived($page.url.searchParams.get('workout_id'));

  /**
   * A deep link to a workout older than the loaded pages: 'loading' while older pages are
   * fetched, 'missing' when it isn't among the athlete's workouts at all.
   */
  let deepLinkMissingId = $state<string | null>(null);
  let deepLinkResolvingId: string | null = null;
  /**
   * The last workout a deep link resolved to. The store's background refresh swaps its list
   * back to the newest 200, which would otherwise drop an older deep-linked workout again.
   */
  let deepLinkedWorkout: any = null;

  const findLoadedWorkout = (id: string) =>
    (athleteStore.workouts || []).find((w) => String(w?.id) === String(id)) ??
    (deepLinkedWorkout && String(deepLinkedWorkout.id) === String(id) ? deepLinkedWorkout : undefined);

  /** Page back through older workouts until `id` turns up or history runs out. */
  async function resolveDeepLink(id: string) {
    if (deepLinkResolvingId === id) return;
    deepLinkResolvingId = id;
    try {
      let stalls = 0;
      for (let i = 0; i < 40 && !findLoadedWorkout(id) && !athleteStore.workoutsComplete; i++) {
        const before = athleteStore.workouts?.length ?? 0;
        // May first join a load already in flight for a nearer day, hence one free retry.
        await athleteStore.ensureWorkoutsFrom('0000-01-01');
        // No progress twice running (network error): stop rather than spin.
        if ((athleteStore.workouts?.length ?? 0) === before) {
          if (++stalls >= 2) break;
        } else stalls = 0;
      }
    } finally {
      if (deepLinkResolvingId === id) deepLinkResolvingId = null;
    }
    const hit = findLoadedWorkout(id);
    if (hit) {
      deepLinkedWorkout = hit;
      // The list may have been swapped while paging: re-run the sync with the hit.
      if (workoutIdFromUrl === id && String(selectedWorkout?.id) !== id) {
        weekPickerValue = format(new Date(hit.started_at), 'yyyy-MM-dd');
        selectedWorkout = hit;
      }
    } else if (workoutIdFromUrl === id) {
      deepLinkMissingId = id;
    }
  }

  /** Keep detail view in sync with ?workout_id= (deep links, Training tab, browser back). */
  $effect(() => {
    const id = workoutIdFromUrl;
    if (!id) {
      selectedWorkout = null;
      return;
    }
    if (!hasWorkouts) return;

    // The wide layout opened this one by itself, and it has since gone from the list (deleted,
    // maybe on another device): not a link the user followed, so drop it and let the
    // auto-pick choose again instead of showing "Workout not found".
    if (id === autoPickedId && !(athleteStore.workouts || []).some((w) => String(w?.id) === id)) {
      selectedWorkout = null;
      untrack(() => {
        autoPickedId = null;
        if (deepLinkedWorkout && String(deepLinkedWorkout.id) === id) deepLinkedWorkout = null;
        goto(resolve('/training'), { keepFocus: true, noScroll: true, replaceState: true });
      });
      return;
    }

    const match = findLoadedWorkout(id);
    if (!match) {
      // Never leave another workout on screen under this id.
      selectedWorkout = null;
      untrack(() => {
        if (deepLinkMissingId !== id) void resolveDeepLink(id);
      });
      return;
    }
    deepLinkedWorkout = match;

    metric = 'history';
    weekPickerValue = format(new Date(match.started_at), 'yyyy-MM-dd');
    selectedWorkout = match;
  });

  const deepLinkStatus = $derived<'idle' | 'loading' | 'missing'>(
    !workoutIdFromUrl || String(selectedWorkout?.id) === String(workoutIdFromUrl)
      ? 'idle'
      : deepLinkMissingId === workoutIdFromUrl
        ? 'missing'
        : 'loading'
  );

  const weekWorkouts = $derived.by(() => {
    const start = selectedWeekStart.getTime();
    const end = selectedWeekEnd.getTime();
    return (athleteStore.workouts || []).filter((w) => {
      const t = w?.started_at ? new Date(w.started_at).getTime() : NaN;
      return Number.isFinite(t) && t >= start && t <= end;
    });
  });

  /** TSS from workouts started in the last 7 days — source of truth for the Weekly TSS card. */
  const weeklyTss = $derived.by(() => {
    const cutoff = Date.now() - 7 * 24 * 60 * 60 * 1000;
    return (athleteStore.workouts || [])
      .filter((w: any) => w?.started_at && new Date(w.started_at).getTime() >= cutoff)
      .reduce((acc: number, w: any) => acc + (w.tss || 0), 0);
  });

  /** Oldest→newest daily rows for baseline math */
  const trainingLoadSorted = $derived.by(() =>
    [...(athleteStore.metrics?.trainingLoadData ?? [])]
      .filter((r: any) => r?.date)
      .sort((a: any, b: any) => String(a.date).localeCompare(String(b.date)))
  );

  /** Current week TSS vs mean of prior (up to six) trailing 7-day windows from tss_history. */
  const weeklyRollingContext = $derived.by(() => {
    const rows = trainingLoadSorted;
    const n = rows.length;
    const sumWindowEnding = (endEx: number) => {
      if (endEx < 7) return null as number | null;
      let s = 0;
      for (let i = endEx - 7; i < endEx; i++) s += Number((rows[i] as any)?.daily_tss ?? 0);
      return s;
    };

    // weekSum always comes from actual workouts so it's never sourced from stale tss_history.
    // Historical baseline/delta still use tss_history rows which represent longer-term trends.
    if (n >= 14) {
      const historics: number[] = [];
      for (let end = n - 7; end >= 14 && historics.length < 8; end -= 7) {
        const v = sumWindowEnding(end);
        if (v != null) historics.push(v);
      }
      if (historics.length > 0) {
        const baseline = historics.reduce((a, b) => a + b, 0) / historics.length;
        const delta = weeklyTss - baseline;
        const pct = delta / Math.max(baseline, 1e-6);
        return {
          weekSum: Math.round(weeklyTss),
          baseline: Math.round(baseline),
          delta: Math.round(delta),
          pct
        };
      }
    }

    return {
      weekSum: Math.round(weeklyTss),
      baseline: null,
      delta: null,
      pct: null as number | null
    };
  });

  async function deleteSelectedWorkout() {
    // Captured now: Back while the confirm is open closes the detail (selectedWorkout → null).
    const target = selectedWorkout;
    if (!target?.id) return;
    const ok = await confirm({
      title: 'Delete workout?',
      message: 'Delete this workout? This cannot be undone.',
      confirmText: 'Delete',
      cancelText: 'Cancel',
      confirmTone: 'danger'
    });
    if (!ok) return;
    try {
      await athleteStore.deleteWorkout(target.id);
    } catch (e) {
      // Still there: keep the detail open and say so.
      notice.error(errorMessage(e, "Couldn't delete the workout. Try again."));
      return;
    }
    deepLinkedWorkout = null;
    if (selectedWorkout?.id === target.id) closeWorkout();
  }

  function openEditActivity() {
    if (!selectedWorkout?.id) return;
    editingWorkout = selectedWorkout;
    editActivityOpen = true;
  }

  function closeEditActivityModal() {
    editActivityOpen = false;
    editingWorkout = null;
  }

  async function loadWorkoutAnalysis(workoutId: string) {
    if (!authStore.premium) return;

    if (workoutAnalysisMemo.has(workoutId)) {
      workoutAnalysisText = workoutAnalysisMemo.get(workoutId) ?? null;
      return;
    }

    workoutAnalysisLoading = true;
    try {
      const content = await api.getWorkoutAnalysis(workoutId);
      workoutAnalysisMemo.set(workoutId, content);
      if (selectedWorkout?.id === workoutId) workoutAnalysisText = workoutAnalysisMemo.get(workoutId) ?? null;
    } finally {
      workoutAnalysisLoading = false;
    }
  }

  $effect(() => {
    const workoutId = selectedWorkout?.id;
    if (!workoutId) {
      workoutAnalysisText = null;
      return;
    }
    void loadWorkoutAnalysis(workoutId);
  });

  async function repullWorkoutData() {
    const w = selectedWorkout;
    if (!w?.id || !w.strava_activity_id || detailRepulling) return;
    detailRepulling = true;
    detailError = null;
    lastRepullWorkoutId = w.id;
    try {
      const result = await refetchWorkoutFromStrava(w.id);
      if (result.workout) {
        selectedWorkout = { ...w, ...result.workout };
        void clearWorkoutDetailFromCache(w.id);
      }
      detailReloadEpoch += 1;
    } catch (e: unknown) {
      detailError = e instanceof Error ? e.message : 'Failed to repull workout data';
    } finally {
      detailRepulling = false;
    }
  }

  $effect(() => {
    const w = selectedWorkout;
    void detailReloadEpoch;

    detailError = null;
    detailLoadFailed = false;
    detailLoading = false;
    detailHydrating = false;

    if (!hasActivityDetailSource(w)) {
      detailStreams = null;
      detailLaps = [];
      detailIntervals = null;
      detailZones = null;
      return;
    }

    let cancelled = false;

    // SWR: Try cache first. A hit already in memory paints synchronously; otherwise one
    // stored record is read (a few ms) and painted unless the network beat it.
    let networkApplied = false;
    const applyCached = (cached: WorkoutDetailEntry) => {
      detailStreams = cached.streams;
      detailLaps = cached.laps ?? [];
      detailIntervals = cached.intervals;
      detailZones = cached.zones;
      detailLoading = false;
      detailLoadFailed = false;
    };
    const memoryHit = getCachedWorkoutDetail(w.id);
    if (memoryHit) {
      // We still "load" in background, but don't show the skeleton if we have cached data
      applyCached(memoryHit);
    } else {
      detailStreams = null;
      detailLaps = [];
      detailIntervals = null;
      detailZones = null;
      detailLoading = true;
      // Skeleton stays up until the stored record (or the network) arrives.
      void loadCachedWorkoutDetail(w.id)
        .then((cached) => {
          if (cached && !cancelled && !networkApplied) applyCached(cached);
        })
        .catch(() => {});
    }

    const ownerAtStart = getCacheOwner();
    (async () => {
      try {
        let detail = await getActivityDetail(w.id);
        if (cancelled) return;
        networkApplied = true;

        detailStreams = detail.streams;
        detailLaps = detail.laps ?? [];
        detailIntervals = detail.intervals;
        detailZones = detail.zones;
        detailLoading = false;

        if (
          !detail.streams &&
          w.strava_activity_id &&
          w.strava_streams_fetched === false
        ) {
          detailHydrating = true;
          try {
            const hydrated = await hydrateActivityStreams(w.id);
            if (cancelled) return;
            if (hydrated.status === 'hydrated' || hydrated.status === 'already_stored') {
              detail = await getActivityDetail(w.id);
              if (cancelled) return;
              detailStreams = detail.streams;
              detailLaps = detail.laps ?? [];
              detailIntervals = detail.intervals;
              detailZones = detail.zones;
              // (The save below replaces the cached pre-hydration record.)
            }
          } finally {
            if (!cancelled) detailHydrating = false;
          }
        }

        // Account switched without unmounting: don't file user A's detail under user B.
        if (cancelled || getCacheOwner() !== ownerAtStart) return;

        void saveWorkoutDetailToCache(w.id, {
          streams: detail.streams,
          laps: detail.laps ?? [],
          intervals: detail.intervals,
          zones: detail.zones,
        });
      } catch (e: unknown) {
        console.warn('[Training] Workout detail failed to load.', e);
        // With cached streams/laps on screen, a failed refresh changes nothing visible.
        if (!cancelled && !detailStreams && !detailLaps.length) detailLoadFailed = true;
      } finally {
        if (!cancelled) {
          detailLoading = false;
          detailHydrating = false;
        }
      }
    })();

    return () => {
      cancelled = true;
    };
  });

  // (An AI analysis used to be requested here on every change and never shown,
  // costing an LLM generation per view. Removed.)

  // --- Design view: Log (this week + activities) ---
  const isCurrentWeek = $derived(format(selectedWeekStart, "yyyy-MM-dd") === format(startOfWeek(currentDay.date, { weekStartsOn: WEEK_STARTS_ON }), "yyyy-MM-dd"));
  const weekRangeLabel = $derived(
    format(selectedWeekStart, "MMM") === format(selectedWeekEnd, "MMM")
      ? `${format(selectedWeekStart, "d")} – ${format(selectedWeekEnd, "d MMM")}`
      : `${format(selectedWeekStart, "d MMM")} – ${format(selectedWeekEnd, "d MMM")}`
  );
  // Calculated by the backend (calculate_weekly_tss_target) and stored on the athlete.
  const weeklyTarget = $derived(Number((athleteStore.profile as any)?.weekly_tss_target) || 0);
  const weekTotals = $derived.by(() => {
    let tss = 0, secs = 0;
    for (const w of weekWorkouts as any[]) {
      tss += Number(w?.tss) || 0;
      secs += getDurationSecs(w);
    }
    const dist = weekDistanceParts(weekWorkouts as any[], measurementUnits);
    return {
      tss: Math.round(tss),
      time: formatHoursMinutes(secs),
      distance: dist.value,
      distanceUnit: dist.unit
    };
  });
  /** Load, form and strain here are derived partly from Garmin data when Garmin is linked or supplied workouts. */
  const garminDerived = $derived(
    hasGarminLink(athleteStore.syncStatus) || (athleteStore.workouts ?? []).some((w: any) => workoutFromGarmin(w))
  );
  const activityMeta = (w: any) => formatActivityMeta(w, measurementUnits);
  // A trailing 7-day window ending now, so it's labelled as such and only shown on the
  // current week (it read "This week is X TSS" next to a different week total, and
  // described the current week while browsing past ones).
  const loadInsight = $derived.by(() => {
    if (!isCurrentWeek) return null;
    const ctx = weeklyRollingContext;
    if (!ctx || ctx.baseline == null || ctx.pct == null) return null;
    const pct = Math.round(Math.abs(ctx.pct) * 100);
    return `The last 7 days total ${ctx.weekSum} TSS, ${pct}% ${ctx.pct >= 0 ? "above" : "below"} your recent average of ${ctx.baseline}.`;
  });

  // --- Wide (tablet / desktop): master–detail ---
  const wideLayout = $derived(viewport.wide && hasWorkouts);
  // Tablet: just wide enough for a two-month week range ("29 Nov – 5 Dec") in the navigator.
  const wideListClass = $derived(viewport.width < 1100 ? 'w-[324px]' : 'w-[360px]');
  const wideListNarrow = $derived(viewport.width < 1100);
  /** Detail pane width: two card columns once it's wide enough (design: 2 × 350 px). */
  const wideTwoColumn = $derived(
    viewport.width - (viewport.railCollapsed ? 76 : 248) - (viewport.width < 1100 ? 300 : 360) >= 700
  );
  const startedMs = (w: any) => (w?.started_at ? new Date(w.started_at).getTime() : 0);
  const newestFirst = (rows: any[]) => [...rows].sort((a, b) => startedMs(b) - startedMs(a));
  const wideWeekWorkouts = $derived(newestFirst(weekWorkouts));
  /** The detail only shows a workout from the week in the list (design). */
  const wideSelected = $derived(
    selectedWorkout &&
      (weekWorkouts.some((w: any) => String(w?.id) === String(selectedWorkout.id)) ||
        // A deep-linked older workout the store's list no longer holds.
        (String(selectedWorkout.id) === String(workoutIdFromUrl) &&
          !(athleteStore.workouts || []).some((w: any) => String(w?.id) === String(selectedWorkout.id))))
      ? selectedWorkout
      : null
  );
  let wideAutoPicked = false;
  /** The workout the wide layout opened on its own (not a deep link or a click). */
  let autoPickedId: string | null = null;
  function autoPick(w: any) {
    if (w?.id) autoPickedId = String(w.id);
    openWorkout(w);
  }
  $effect(() => {
    if (!wideLayout || wideSelected) return;
    const all = athleteStore.workouts || [];
    // A deep link that is still resolving (or wasn't found): never swap in another workout.
    if (workoutIdFromUrl && String(selectedWorkout?.id) !== String(workoutIdFromUrl)) return;
    const first = wideWeekWorkouts[0];
    if (first) {
      autoPick(first);
      return;
    }
    // First visit with nothing this week: jump to the most recent workout.
    if (!workoutIdFromUrl && !wideAutoPicked) {
      wideAutoPicked = true;
      const latest = newestFirst(all)[0];
      if (latest) autoPick(latest);
    }
  });

  $effect(() => {
    const releaseHeader = claimPageHeader();
    pageHeader.eyebrow = weekRangeLabel;
    pageHeader.add = () => (addActivityOpen = true);
    pageHeader.addLabel = "Log activity";
    pageHeader.hideOnWide = wideLayout;
    return releaseHeader;
  });

  // --- Workout detail (design) ---
  let detailTab = $state('overview');
  let showAllSplits = $state(false);
  /** Selected lap (strip or splits row): kept across tab switches, reset with the workout. */
  let selectedLap = $state<number | null>(null);
  let lapsSection = $state<HTMLElement | null>(null);
  $effect(() => { void selectedWorkout?.id; detailTab = 'overview'; showAllSplits = false; selectedLap = null; });
  // A splits row picked below a long table: bring the lap strip and its detail into view.
  function showPickedLap(i: number | null) {
    if (i == null || !lapsSection) return;
    const r = lapsSection.getBoundingClientRect();
    if (r.top < 0 || r.bottom > window.innerHeight) lapsSection.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }
</script>

{#if addActivityOpen}
  <AddActivityModal
    show={addActivityOpen}
    onClose={() => (addActivityOpen = false)}
    units={measurementUnitsForModal}
    onSaved={handleActivitySaved}
  />
{/if}

{#if editActivityOpen}
  <AddActivityModal
    show={editActivityOpen}
    mode="edit"
    workout={editingWorkout}
    onClose={closeEditActivityModal}
    units={measurementUnitsForModal}
    onSaved={handleActivityUpdated}
  />
{/if}

{#if wideLayout}
  {@const sel = wideSelected}
  <div class="-mx-10 -my-8 flex-1 min-h-0 flex">
    <WideTrainingList
      bind:weekValue={weekPickerValue}
      eyebrow={weekEyebrow(selectedWeekStart, isCurrentWeek)}
      workouts={wideWeekWorkouts}
      totals={weekTotals}
      {weeklyTarget}
      selectedId={sel?.id != null ? String(sel.id) : null}
      {loadInsight}
      units={measurementUnits}
      widthClass={wideListClass}
      narrow={wideListNarrow}
      onSelect={openWorkout}
      onIntent={onWorkoutCardIntent}
      onLog={() => (addActivityOpen = true)}
    />
    {#if sel && isManualWorkout(sel)}
      <div class="flex-1 min-w-0 h-full overflow-y-auto px-6 pt-8 pb-12">
        <ManualWorkoutDetail
          workout={sel}
          sportLabel={getWorkoutLabel(sel.sport)}
          units={measurementUnits}
          onEdit={openEditActivity}
          onDelete={deleteSelectedWorkout}
          onRpeSave={saveSelectedRpe}
        >
          {#if authStore.premium}
            <WorkoutPlanPanel workoutId={String(sel.id)} />
          {/if}
        </ManualWorkoutDetail>
      </div>
    {:else if sel}
      <WideWorkoutDetail
        workout={sel}
        streams={detailStreams}
        laps={detailLaps}
        splits={detailSplits.splits}
        splitsFromLaps={detailSplits.fromLaps}
        zoneDefs={mergedHrZoneDefs}
        units={measurementUnits}
        use24h={(athleteStore.profile as any)?.time_format === '24h'}
        lthr={Number((athleteStore.profile as any)?.lthr ?? (athleteStore.profile as any)?.threshold_hr) || 0}
        twoColumn={wideTwoColumn}
        loading={detailLoading}
        hydrating={detailHydrating}
        error={detailError}
        loadFailed={detailLoadFailed}
        onRetry={() => (detailReloadEpoch += 1)}
        missingPaceStream={detailMissingPaceStream}
        analysis={{
          premium: authStore.premium,
          loading: workoutAnalysisLoading,
          text: workoutAnalysisMemo.get(String(sel.id)) ?? null
        }}
        showRepull={showRepullDataButton}
        repulling={detailRepulling}
        onEdit={openEditActivity}
        onDelete={deleteSelectedWorkout}
        onRpeSave={saveSelectedRpe}
        onRepull={() => repullWorkoutData()}
      />
    {:else if deepLinkStatus === 'loading'}
      <div class="flex-1 min-w-0 h-full flex items-center justify-center gap-2 text-text2 text-[14px]">
        <Spinner size={16} label="Opening workout" />Opening workout…
      </div>
    {:else if deepLinkStatus === 'missing'}
      <div class="flex-1 min-w-0 h-full flex flex-col items-center justify-center gap-2 text-text2 text-[14px]">
        <span class="font-display text-[28px] text-text0">Workout not found</span>
        <span>It may have been deleted. Pick one from the list.</span>
      </div>
    {:else if wideWeekWorkouts.length === 0}
      <div class="flex-1 min-w-0 h-full flex flex-col items-center justify-center gap-2 text-text2 text-[14px]">
        <span class="font-display text-[28px] text-text0">No activity selected</span>
        <span>Pick one from the list, or log one by hand.</span>
      </div>
    {:else}
      <div class="flex-1 min-w-0"></div>
    {/if}
  </div>
{:else}
<div class="flex flex-col gap-3">
  {#if showNoTrainingData}
    <EmptyStateCard
      icon="link"
      tone="blue"
      eyebrow="Not set up"
      title="Connect a training app"
      message="Rides and runs from Garmin land here automatically. You can also log a session by hand."
      actionLabel="Connect an app"
      onAction={() => goto('/profile/connections')}
      secondaryLabel="Log an activity"
      onSecondary={() => (addActivityOpen = true)}
    />
  {:else if !hasWorkouts}
    <EmptyStateCard
      icon="refresh"
      tone="amber"
      eyebrow="Waiting for sync"
      title="Your workouts are on their way"
      message="Your apps are connected. Recent workouts appear here after the first sync, usually within a few minutes."
      actionLabel={checkingSync ? 'Checking…' : 'Check sync now'}
      onAction={checkSync}
      secondaryLabel="Log an activity"
      onSecondary={() => (addActivityOpen = true)}
    />
  {:else}
    {#if metric === 'history'}
      {#if selectedWorkout}
        {#if isManualWorkout(selectedWorkout)}
          <!-- Logged by hand: no streams, map, laps or HR (design: empty states, page 9).
               16 px down, as the map view's buttons sit 16 px into the hero. -->
          <div class="pt-4">
          <ManualWorkoutDetail
            workout={selectedWorkout}
            sportLabel={getWorkoutLabel(selectedWorkout.sport)}
            units={measurementUnits}
            onBack={closeWorkout}
            onEdit={openEditActivity}
            onDelete={deleteSelectedWorkout}
            onRpeSave={saveSelectedRpe}
          >
            {#if authStore.premium}
              <WorkoutPlanPanel workoutId={String(selectedWorkout.id)} />
            {/if}
          </ManualWorkoutDetail>
          </div>
        {:else}
        <!-- Detailed Workout View (map hero + tabs) -->
        {@const sel = selectedWorkout}
        {@const selTss = Number.isFinite(Number(sel?.tss)) && Number(sel.tss) > 0 ? Math.round(Number(sel.tss)) : null}
        {@const selStrain = Math.round(workoutStrainContribution(sel)) || null}
        {@const selSecs = getDurationSecs(sel)}
        {@const selNp = Number(sel?.norm_power_w) || 0}
        {@const selLatlng = detailStreams?.time_series?.latlng}
        {@const selLthr = Number((athleteStore.profile as any)?.lthr ?? (athleteStore.profile as any)?.threshold_hr) || 0}
        {@const selElev = Number(sel?.elevation_gain_m) || 0}
        <!-- Map only with a GPS trace (indoor sessions have none); hold its space only while loading. Same as wide. -->
        {@const selHasGps = (selLatlng?.length ?? 0) > 1}
        {@const selHero = selHasGps || (!detailStreams && (detailLoading || detailHydrating))}
        <div class="-mx-4 flex flex-col">
          <!-- Map hero -->
          <div class="relative {selHero ? '' : 'h-[76px]'}">
            {#if selHasGps && selLatlng}
              <GpsTrace
                hero
                latlng={selLatlng}
                heartrate={detailStreams?.time_series?.heartrate}
                time={detailStreams?.time_series?.time}
                zones={mergedHrZoneDefs}
              />
            {:else if selHero}
              <div class="h-[152px] bg-bg1 animate-pulse"></div>
            {/if}
            <div class="absolute left-4 right-4 top-4 z-10 flex justify-between pointer-events-none">
              <button type="button" aria-label="Back to training" class="pointer-events-auto w-11 h-11 rounded-full bg-bg0/85 border border-border text-text0 flex items-center justify-center cursor-pointer" onclick={closeWorkout}>
                <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="m15 6-6 6 6 6"></path></svg>
              </button>
              <div class="pointer-events-auto flex gap-1.5">
                <button type="button" aria-label="Edit workout" class="w-11 h-11 rounded-full bg-bg0/85 border border-border text-text0 flex items-center justify-center cursor-pointer" onclick={openEditActivity}>
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 20h4L19 9l-4-4L4 16v4z"></path><path d="m13 7 4 4"></path></svg>
                </button>
                <button type="button" aria-label="Delete workout" class="w-11 h-11 rounded-full bg-bg0/85 border border-border text-red flex items-center justify-center cursor-pointer" onclick={deleteSelectedWorkout}>
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13"></path></svg>
                </button>
              </div>
            </div>
          </div>

          <!-- Sheet -->
          <div class="relative px-5 pb-10 bg-bg0 flex flex-col gap-3.5 {selHero ? '-mt-6 pt-5 rounded-t-[28px] border-t border-border' : 'pt-1'}">
            <header class="flex justify-between items-start gap-3">
              <div class="flex flex-col gap-1.5 min-w-0">
                <span class="font-mono text-[11px] text-blue">{getWorkoutLabel(sel.sport)} · {format(new Date(sel.started_at), (athleteStore.profile as any)?.time_format === '24h' ? 'EEE d MMM · HH:mm' : 'EEE d MMM · h:mm a')}</span>
                <h1 class="m-0 font-display font-normal text-[32px] leading-[1.05]">{sel.title || (getWorkoutLabel(sel.sport) + ' Session')}</h1>
                {#if workoutGarminLabel(sel)}<GarminAttribution class="text-[12px] text-text2" device={sel.device_name ?? null} />{/if}
              </div>
              <span class="shrink-0 flex gap-3 pt-5">
                <span class="flex flex-col items-center"><span class="font-display text-[28px] leading-none">{selStrain ?? '--'}</span><span class="font-mono text-[11px] text-text2">Strain</span></span>
                <span class="flex flex-col items-center"><span class="font-display text-[28px] leading-none">{selTss ?? '--'}</span><span class="font-mono text-[11px] text-text2">TSS</span></span>
              </span>
            </header>

            <dl class="m-0 grid grid-cols-4 gap-1.5">
              {#each [
                { k: durationTileLabel(sel, streamEndSecs(detailStreams)), ...durationTile(selSecs) },
                { k: 'Distance', ...distanceTile(sel.distance_m, measurementUnits, sel.sport) },
                { k: 'Avg HR', v: sel.avg_hr ? String(sel.avg_hr) : '--' },
                { k: 'Avg W', v: formatAvgPower(sel) }
              ] as stat (stat.k)}
                <div class="min-w-0 py-2.5 px-2 rounded-[14px] bg-bg2 flex flex-col-reverse gap-0.5">
                  <dt class="text-[11px] text-text2 truncate">{stat.k}</dt>
                  <!-- The unit drops under the number rather than cutting it off ("34.50...") on a 375pt phone. -->
                  <dd class="m-0 flex flex-wrap items-baseline gap-x-0.5 text-[15px] font-medium tabular-nums"><span class="whitespace-nowrap">{stat.v}</span>{#if 'unit' in stat && stat.unit}<span class="text-[11px] font-normal text-text2">{stat.unit}</span>{/if}</dd>
                </div>
              {/each}
            </dl>

            <WorkoutEffort workout={sel} onSave={saveSelectedRpe} />

            <div role="tablist" aria-label="Workout sections" class="grid grid-cols-4 gap-0.5 p-1 rounded-[14px] bg-bg2 border border-border">
              {#each [['overview', 'Overview'], ['charts', 'Charts'], ['laps', 'Laps'], ['data', 'Data']] as [id, label] (id)}
                <button
                  type="button"
                  role="tab"
                  aria-selected={detailTab === id}
                  class="h-9 border-0 rounded-[10px] text-[13px] font-medium cursor-pointer {detailTab === id ? 'bg-bg3 text-text0' : 'bg-transparent text-text2'}"
                  onclick={() => (detailTab = id)}
                >{label}</button>
              {/each}
            </div>

            {#if detailTab === 'overview'}
              {#if selectedWorkout?.id && authStore.premium}
                <WorkoutPlanPanel workoutId={String(selectedWorkout.id)} streams={detailStreams} zones={mergedHrZoneDefs} />
              {/if}
              {#if authStore.premium}
                <section aria-label="Coach analysis" class="flex flex-col gap-2 p-4 rounded-[20px] bg-bg1 border border-dashed border-border">
                  <span class="font-mono text-[11px] text-blue">Coach analysis</span>
                  {#if workoutAnalysisLoading && !workoutAnalysisMemo.has(selectedWorkout.id)}
                    <p class="m-0 flex items-center gap-2 text-sm text-text2"><Spinner size={16} label="Analyzing workout" />Analyzing workout…</p>
                  {:else}
                    <p class="m-0 text-sm leading-[1.5] text-text1">{workoutAnalysisMemo.get(selectedWorkout.id) ?? 'Insight unavailable'}</p>
                  {/if}
                </section>
              {:else}
                <section aria-label="Analysis" class="flex flex-col gap-2 p-4 rounded-[20px] bg-bg1 border border-dashed border-border">
                  <span class="font-mono text-[11px] text-blue">Analysis</span>
                  <p class="m-0 text-sm leading-[1.5] text-text1">
                    {freeAnalysisText(selectedWorkout)}
                  </p>
                  <p class="m-0 text-[12px] text-text2">Coach analysis is a premium feature. <a href="/upgrade" class="text-blue underline-offset-2 hover:underline">Upgrade to premium</a></p>
                </section>
              {/if}

              <dl class="m-0 grid grid-cols-3 gap-2">
                {#each [
                  { k: 'Norm. power', v: selNp > 0 ? `${selNp} W` : '--' },
                  { k: 'Max HR', v: sel.max_hr ? String(sel.max_hr) : '--' },
                  { k: 'Elevation', v: selElev > 0 ? `+${formatElevationMeters(selElev, measurementUnits)}` : '--' }
                ] as stat (stat.k)}
                  <div class="bg-bg2 border border-border rounded-2xl p-3 flex flex-col-reverse gap-0.5">
                    <dt class="text-[11px] text-text2">{stat.k}</dt>
                    <dd class="m-0 text-[17px] font-medium">{stat.v}</dd>
                  </div>
                {/each}
              </dl>

              <section aria-label="Heart-rate zones" class="bg-bg2 border border-border rounded-[24px] px-5 py-4 flex flex-col gap-3">
                <div class="flex justify-between items-baseline">
                  <h2 class="m-0 font-display font-normal text-[22px]">Heart-rate zones</h2>
                  {#if hrZoneAnchorLabel(athleteStore.profile)}<span class="font-mono text-[11px] text-text2">{hrZoneAnchorLabel(athleteStore.profile)}</span>{/if}
                </div>
                {#if hasAnyHrZone(sel)}
                  {@const zp = getHrZonePcts(sel)}
                  <div aria-hidden="true" class="flex gap-1 h-2.5">
                    {#each zp as p, i (i)}
                      {#if (p ?? 0) > 0}<span class="rounded-[3px]" style="flex: {p} 1 0; min-width: 4px; background: var(--zone-{i + 1})"></span>{/if}
                    {/each}
                  </div>
                  <div class="flex flex-col">
                    {#each getHrZonePctsTopDown(sel) as pct, topIdx (topIdx)}
                      {@const zone = 5 - topIdx}
                      {@const zDef = mergedHrZoneDefs.find((d) => d.zone === zone)}
                      {@const zn = canonicalHrZoneShortName(zone) || zDef?.name}
                      <div class="grid grid-cols-[14px_1fr_auto_auto_auto] items-center gap-2.5 py-3 border-t border-border text-[15px]">
                        <span aria-hidden="true" class="h-2.5 w-2.5 rounded-[3px]" style="background: {HR_ZONE_HEX[zone]}"></span>
                        <span class="min-w-0 truncate"><span class="font-medium">Z{zone}</span>{#if zn}<span class="ml-1.5 text-text1">{zn}</span>{/if}</span>
                        <span class="font-mono text-xs text-text2">{formatZoneBpmRange(zDef)}</span>
                        <span class="w-9 text-right font-mono text-[13px] text-text1 tabular-nums">{pct == null ? '--' : `${Math.round(pct)}%`}</span>
                        <span class="w-12 text-right font-mono text-[13px] tabular-nums">{pct == null ? '--' : formatMMSS((selSecs * pct) / 100)}</span>
                      </div>
                    {/each}
                  </div>
                {:else}
                  <p class="m-0 text-[13px] text-text2">No zone data for this workout</p>
                {/if}
              </section>
            {/if}

            {#if detailTab === 'charts'}
              {#if detailLoading || (detailHydrating && !detailStreams)}
                <div class="rounded-[24px] bg-bg2 animate-pulse" style="height: 220px;"></div>
              {:else if detailLoadFailed && !detailStreams}
                <LoadErrorCard title="Couldn't load the charts" compact onretry={() => (detailReloadEpoch += 1)} />
              {:else if detailError}
                <p class="m-0 text-[13px] text-red">{detailError}</p>
              {:else if detailStreams}
                {#if detailMissingPaceStream}
                  <p class="m-0 text-[13px] text-text2 leading-relaxed px-1">Pace stream unavailable for this activity (heart rate is still shown). Try refreshing imported data if streams were imported incorrectly.</p>
                {/if}
                <section aria-label="Power and heart rate" class="bg-bg2 border border-border rounded-[24px] p-5 min-h-[260px]">
                  <StreamCharts streams={detailStreams} laps={detailLaps} sport={sel.sport} zones={mergedHrZoneDefs} measurementUnits={measurementUnits} avgHr={sel.avg_hr} maxHr={sel.max_hr} movingSecs={selSecs} />
                </section>
              {:else}
                <p class="m-0 text-[13px] text-text2 px-1">No stream data stored for this workout.{showRepullDataButton ? ' Use “Repull data” on the Data tab to fetch it.' : ''}</p>
              {/if}
            {/if}

            {#if detailTab === 'laps'}
              {#if detailLoading}
                <div class="rounded-[24px] bg-bg2 animate-pulse" style="height: 160px;"></div>
              {:else if detailLaps.length >= 2 || showSplitsTable}
                {#if detailLaps.length >= 2}
                  <section aria-label="Laps" bind:this={lapsSection} class="bg-bg2 border border-border rounded-[24px] p-5 scroll-mt-4">
                    <LapStrip laps={detailLaps} sport={sel.sport} zones={mergedHrZoneDefs} measurementUnits={measurementUnits} bind:selectedLap />
                  </section>
                {/if}
                {#if showSplitsTable}
                  <section aria-label="Splits" class="bg-bg2 border border-border rounded-[24px] p-5 flex flex-col gap-3">
                    <h2 class="m-0 font-display font-normal text-[22px]">Splits</h2>
                    <SplitsTable
                      splits={detailSplits.splits}
                      sport={sel.sport}
                      units={measurementUnits}
                      selectable={detailSplits.fromLaps && detailLaps.length === detailSplits.splits.length}
                      bind:selected={selectedLap}
                      onselect={showPickedLap}
                    />
                  </section>
                {/if}
              {:else if detailLoadFailed}
                <LoadErrorCard title="Couldn't load laps and splits" compact onretry={() => (detailReloadEpoch += 1)} />
              {:else}
                <p class="m-0 text-[13px] text-text2 px-1">No laps or splits recorded for this workout.</p>
              {/if}
            {/if}

            {#if detailTab === 'data'}
              <section aria-label="Data sources" class="bg-bg2 border border-border rounded-[24px] p-5 flex flex-col gap-4">
                <DataSources workout={selectedWorkout} features={detailLoading || detailHydrating ? null : recordingFeatures(detailStreams, detailLaps.length)} loadFailed={detailLoadFailed && !detailStreams} onRetry={() => (detailReloadEpoch += 1)} />
                {#if hasActivityDetailSource(sel)}
                  {#if sel.strava_activity_id && sel.strava_streams_fetched === false && !detailHydrating && !detailStreams}
                    <p class="m-0 text-[13px] text-text2 leading-relaxed">Strava is linked, but stream data has not been imported for this workout yet. Reconnect Strava or run the Strava backfill script to load charts and GPS.</p>
                  {/if}
                  {#if showRepullDataButton}
                    <button
                      type="button"
                      class="self-start h-11 px-4 rounded-[14px] border border-border bg-transparent text-text0 text-sm font-medium cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
                      disabled={detailRepulling || detailLoading}
                      onclick={() => repullWorkoutData()}
                    >{detailRepulling ? 'Pulling data…' : 'Repull data'}</button>
                  {/if}
                {/if}
              </section>
            {/if}
          </div>
        </div>
        {/if}
      {:else if deepLinkStatus !== 'idle'}
        <div class="flex flex-col items-start gap-3 pt-2">
          <button type="button" aria-label="Back to training" class="w-11 h-11 rounded-full bg-bg1 border border-border text-text0 flex items-center justify-center cursor-pointer" onclick={closeWorkout}>
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="m15 6-6 6 6 6"></path></svg>
          </button>
          {#if deepLinkStatus === 'loading'}
            <p class="m-0 flex items-center gap-2 text-sm text-text2"><Spinner size={16} label="Opening workout" />Opening workout…</p>
          {:else}
            <h1 class="m-0 font-display font-normal text-[28px]">Workout not found</h1>
            <p class="m-0 text-sm text-text2">It may have been deleted.</p>
          {/if}
        </div>
      {:else}
        <div class="flex flex-col gap-3.5">
          <!-- This week -->
          <section aria-label="This week" class="bg-bg2 border border-border rounded-[24px] px-5 py-4 flex flex-col gap-3.5">
            <WeekNavigator bind:value={weekPickerValue} max={format(new Date(), 'yyyy-MM-dd')} />
            <div class="grid grid-cols-3 gap-2">
              <div class="flex flex-col gap-0.5"><span class="text-[22px] font-medium tracking-[-0.02em]">{weekTotals.tss}{#if weeklyTarget}<span class="text-xs text-text2 font-normal">{` / ${weeklyTarget}`}</span>{/if}</span><span class="text-[11px] text-text2">{weeklyTarget ? 'TSS · target' : 'TSS'}</span></div>
              <div class="flex flex-col gap-0.5"><span class="text-[22px] font-medium tracking-[-0.02em]">{weekWorkouts.length ? weekTotals.time : '—'}</span><span class="text-[11px] text-text2">Time</span></div>
              <div class="flex flex-col gap-0.5"><span class="text-[22px] font-medium tracking-[-0.02em]">{#if weekWorkouts.length}{weekTotals.distance}<span class="text-xs text-text2 font-normal">{` ${weekTotals.distanceUnit}`}</span>{:else}—{/if}</span><span class="text-[11px] text-text2">Distance</span></div>
            </div>
            {#if weeklyTarget}
              <div aria-hidden="true" class="h-1.5 rounded-[3px] bg-border overflow-hidden"><div class="h-1.5 rounded-[3px] bg-blue" style="width: {Math.min(100, Math.round((weekTotals.tss / weeklyTarget) * 100))}%"></div></div>
            {/if}
          </section>

          {#if weekWorkouts.length === 0}
            <EmptyStateCard
              icon="bike"
              eyebrow="Nothing yet"
              title={isCurrentWeek ? 'No workouts yet this week' : 'No workouts this week'}
              message={isCurrentWeek
                ? 'Rides and runs from Garmin land here automatically, usually within a few minutes of finishing.'
                : 'Nothing was recorded or logged in this week.'}
              actionLabel={isCurrentWeek ? "See today's session" : 'Log an activity'}
              onAction={() => (isCurrentWeek ? goto('/dashboard') : (addActivityOpen = true))}
              secondaryLabel={isCurrentWeek ? 'Log an activity' : undefined}
              onSecondary={() => (addActivityOpen = true)}
            />
          {/if}

          <!-- Activities -->
          <section aria-label="Activities" class="flex flex-col gap-2 {weekWorkouts.length === 0 ? 'hidden' : ''}">
            <span class="font-mono text-[11px] text-text2">{isCurrentWeek ? 'Recent activities' : 'Activities'}</span>
            {#each weekWorkouts as w, i (w?.id ?? w?.started_at)}
              {@const tssVal = Number.isFinite(Number(w?.tss)) && Number(w.tss) > 0 ? Math.round(Number(w.tss)) : null}
              {@const rpe = workoutEffort(w)}
              <button
                type="button"
                class="flex items-center gap-3 px-3.5 py-3 rounded-[18px] bg-bg1 border border-border text-left w-full cursor-pointer"
                onclick={() => openWorkout(w)}
                onmouseenter={() => w.id && onWorkoutCardIntent(w.id)}
                ontouchstart={() => w.id && onWorkoutCardIntent(w.id)}
              >
                <span aria-hidden="true" class="shrink-0 w-10 h-10 rounded-xl flex items-center justify-center {i === 0 && isCurrentWeek ? 'bg-blue-dim text-blue' : 'bg-bg3 text-text1'}"><UiIcon name={sportIcon(w.sport)} size={18} /></span>
                <span class="flex-1 min-w-0 flex flex-col gap-0.5">
                  <span class="text-sm font-medium truncate">{w.title || (getWorkoutLabel(w.sport) + ' Session')}</span>
                  <span class="text-xs text-text2 tabular-nums truncate">{[activityMeta(w), rpe != null ? `RPE ${formatRpe(rpe)}` : null, workoutGarminLabel(w)].filter(Boolean).join(' · ')}</span>
                </span>
                <span class="flex flex-col items-end gap-0.5">
                  <span class="font-mono text-[13px]">{tssVal ?? '—'}</span>
                  <span class="text-[11px] text-text2">TSS</span>
                </span>
              </button>
            {/each}
          </section>

          {#if loadInsight}
            <div class="flex gap-3 items-start px-4 py-3.5 rounded-[18px] bg-bg1 border border-dashed border-border">
              <span class="font-mono text-[11px] text-blue pt-0.5">Tip</span>
              <span class="text-[13px] leading-[1.45] text-text1">{loadInsight}</span>
            </div>
          {/if}
          <!-- Training load is derived partly from Garmin data: "Garmin" in the page header (Garmin brand guidelines). -->
          <GarminDataNotes derived={garminDerived} />
        </div>
      {/if}
    {/if}
  {/if}
</div>
{/if}
