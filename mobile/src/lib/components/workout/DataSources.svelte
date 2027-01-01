<script lang="ts">
  import { garminAttributionLabel } from '$lib/utils/garminConnect';
  import UiIcon from '$lib/components/ui/UiIcon.svelte';

  let {
    workout,
    features = null,
    loadFailed = false,
    onRetry
  }: {
    workout: any;
    /** What the recording carries (recordingFeatures), once the detail has loaded. */
    features?: string[] | null;
    /** The detail request failed: what the recording carries is unknown, not "summary only". */
    loadFailed?: boolean;
    onRetry?: () => void;
  } = $props();

  let expanded = $state(false);

  /** Name plus a monogram (or a line icon) for the tile beside it. */
  const SOURCE_META: Record<string, { label: string; mono: string }> = {
    strava: { label: 'Strava', mono: 'S' },
    whoop: { label: 'WHOOP', mono: 'W' },
    garmin: { label: 'Garmin', mono: 'G' },
    healthkit: { label: 'HealthKit', mono: '' },
    intervals_icu: { label: 'Intervals.icu', mono: 'I' },
    manual: { label: 'Manual', mono: 'M' },
    // FIT / GPX files and Garmin data exports (Connected apps → Import history).
    file_import: { label: 'Imported file', mono: 'F' },
    // Sessions found in the all-day heart rate rather than recorded as a workout.
    hr_detected: { label: 'Detected from heart rate', mono: '' },
  };

  const effectiveSourceIds = $derived.by((): Record<string, string | string[]> => {
    const raw = workout?.source_ids;
    if (raw && typeof raw === 'object' && Object.keys(raw).length > 0) {
      return raw;
    }
    // Fallback for cached/list payloads missing source_ids (legacy API responses).
    const out: Record<string, string | string[]> = {};
    const legacy = workout?.primary_source || workout?.source;
    if (!legacy) return out;
    if (legacy === 'strava' && workout?.strava_activity_id != null) {
      out.strava = [String(workout.strava_activity_id)];
    } else if (workout?.external_id != null) {
      out[legacy] = String(workout.external_id);
    } else {
      out[legacy] = '—';
    }
    return out;
  });

  /** What each provider can contribute, for the one-line summary under its name. */
  const SOURCE_PROVIDES: Record<string, string> = {
    garmin: 'GPS · Streams · Power · Laps',
    strava: 'Activity title · Segments',
    whoop: 'Strain · Recovery · HRV',
    healthkit: 'Heart rate · Workouts',
    intervals_icu: 'Intervals · Power · Laps',
    manual: 'Logged by hand',
    file_import: 'From an uploaded FIT / GPX file',
    hr_detected: 'Found in your all-day heart rate',
  };

  /** Providers that deliver the recording itself: describe what this one actually has. */
  const RECORDING_SOURCES = new Set(['garmin', 'intervals_icu', 'healthkit']);

  function provides(source: string): string {
    if (RECORDING_SOURCES.has(source)) {
      if (loadFailed) return ''; // unknown: the note below offers Retry
      if (features) return features.length ? features.join(' · ') : 'Summary only';
    }
    return SOURCE_PROVIDES[source] ?? '';
  }

  const sources = $derived(Object.keys(effectiveSourceIds));
  const primary = $derived(workout?.primary_source ?? workout?.source ?? '');
  const merged = $derived(sources.length > 1);
</script>

<div class="flex flex-col gap-1">
  <div class="mb-1 flex items-baseline justify-between">
    <h2 class="m-0 font-display font-normal text-[22px]">Data sources</h2>
    {#if merged}<span class="font-mono text-[11px] text-text2">Merged</span>{/if}
  </div>

  <!-- Garmin reads "Garmin [device model]" (Garmin brand guidelines). -->
  {#each sources as source (source)}
    {@const base = SOURCE_META[source] ?? { label: source, mono: source.charAt(0).toUpperCase() }}
    {@const meta = source === 'garmin' ? { ...base, label: garminAttributionLabel(workout?.device_name) } : base}
    <div class="flex items-center gap-3 border-t border-border py-3">
      <span aria-hidden="true" class="flex h-11 w-11 shrink-0 items-center justify-center rounded-xl bg-bg3 font-mono text-sm text-text1">{#if source === 'healthkit' || source === 'hr_detected'}<UiIcon name={source === 'hr_detected' ? 'pulse' : 'heart'} size={16} />{:else}{meta.mono}{/if}</span>
      <div class="flex min-w-0 flex-col gap-0.5">
        <span class="flex items-center gap-2 text-base font-medium">
          {meta.label}
          {#if source === primary}
            <span class="font-mono text-[11px] font-normal text-text2">Primary</span>
          {/if}
        </span>
        <span class="truncate text-[13px] text-text2">{provides(source)}</span>
      </div>
    </div>
  {/each}

  {#if loadFailed}
    <p role="status" class="m-0 flex items-center gap-2 border-t border-border pt-3 text-[13px] text-text2">
      Couldn't load what this recording carries
      {#if onRetry}<button type="button" class="h-10 border-0 bg-transparent px-1 text-[13px] font-medium text-blue cursor-pointer" onclick={() => onRetry?.()}>Retry</button>{/if}
    </p>
  {/if}

  {#if sources.length > 0}
    <button
      type="button"
      class="mt-1 flex h-10 items-center gap-1.5 border-0 bg-transparent p-0 text-sm text-text1 cursor-pointer"
      onclick={() => (expanded = !expanded)}
    >
      <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true" class="transition-transform duration-150 {expanded ? 'rotate-90' : ''}"><path d="m9 6 6 6-6 6"></path></svg>
      {expanded ? 'Hide IDs' : 'Show IDs'}
    </button>

    {#if expanded}
      <div class="space-y-0.5 pl-5 font-mono text-[11px] text-text2">
        {#each sources as source (source)}
          {@const raw = effectiveSourceIds[source]}
          <p class="m-0">
            <span class="text-text1">{source}:</span>
            {Array.isArray(raw) ? raw.join(', ') : String(raw ?? '—')}
          </p>
        {/each}
      </div>
    {/if}
  {/if}
</div>
