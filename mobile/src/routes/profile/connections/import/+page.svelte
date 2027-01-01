<script lang="ts">
  /**
   * Import history from files: a Garmin Connect data export (.zip) or single .fit / .gpx
   * files. The official Garmin connection only sends new activities, so this is how past
   * training gets in. The backend imports in the background; this page polls the job.
   */
  import { onDestroy, onMount } from 'svelte';
  import SubpageHeader from '$lib/components/SubpageHeader.svelte';
  import { errorMessage } from '$lib/apiError';
  import { athleteStore } from '$lib/stores/athleteStore.svelte';
  import {
    ACCEPT_ATTR,
    DEFAULT_MAX_UPLOAD_BYTES,
    POLL_MS,
    getImport,
    isActive,
    listImports,
    progressPercent,
    startImport,
    statusLine,
    validateImportFile,
    type ImportJob
  } from '$lib/api/imports';

  let file = $state<File | null>(null);
  let maxBytes = $state(DEFAULT_MAX_UPLOAD_BYTES);
  let uploading = $state(false);
  let error = $state('');
  let job = $state<ImportJob | null>(null);
  let history = $state<ImportJob[]>([]);
  let timer: ReturnType<typeof setTimeout> | null = null;
  let destroyed = false;

  const fileError = $derived(file ? validateImportFile(file, maxBytes) : null);
  const running = $derived(isActive(job));
  const pct = $derived(progressPercent(job));
  const maxMb = $derived(Math.floor(maxBytes / (1024 * 1024)));

  function schedulePoll() {
    if (timer) clearTimeout(timer);
    if (destroyed || !job || !isActive(job)) return;
    timer = setTimeout(poll, POLL_MS);
  }

  async function poll() {
    if (!job) return;
    try {
      const next = await getImport(job.id);
      const finished = isActive(job) && !isActive(next);
      job = next;
      if (finished && next.status === 'completed' && (next.workouts_imported ?? 0) > 0) {
        // New workouts: refresh the dashboard data the rest of the app shows.
        athleteStore.invalidate(['state', 'metrics', 'workouts']);
      }
    } catch {
      /* keep polling: a blip shouldn't end the progress view */
    }
    schedulePoll();
  }

  async function loadHistory() {
    try {
      const r = await listImports();
      maxBytes = r.maxUploadBytes;
      history = r.jobs;
      const active = r.jobs.find((j) => isActive(j));
      if (active && !job) {
        job = active;
        schedulePoll();
      }
    } catch {
      /* the upload form still works without the list */
    }
  }

  function onPick(e: Event) {
    const input = e.currentTarget as HTMLInputElement;
    file = input.files?.[0] ?? null;
    error = '';
  }

  async function submit(e: SubmitEvent) {
    e.preventDefault();
    const problem = validateImportFile(file, maxBytes);
    if (problem || !file) {
      error = problem ?? 'Choose a file first.';
      return;
    }
    uploading = true;
    error = '';
    try {
      job = await startImport(file);
      file = null;
      schedulePoll();
    } catch (err) {
      error = errorMessage(err, "Couldn't upload the file. Try again.");
    } finally {
      uploading = false;
    }
  }

  onMount(loadHistory);
  onDestroy(() => {
    destroyed = true;
    if (timer) clearTimeout(timer);
  });
</script>

<svelte:head><title>Import history · Astraphe AI</title></svelte:head>

<div class="flex flex-col gap-3 pb-6">
  <SubpageHeader
    title="Import history"
    backLabel="Connected apps"
    backHref="/profile/connections"
    subtitle="Bring in past workouts from a Garmin Connect data export or from FIT / GPX files. Connected apps only send new activities."
  />

  <section class="flex flex-col gap-2 p-4 rounded-[20px] bg-bg2 border border-border text-[13px] text-text1 leading-relaxed">
    <h2 class="m-0 text-base font-medium text-text0">Get your Garmin export</h2>
    <ol class="m-0 pl-5 flex flex-col gap-1">
      <li>On the Garmin website, open Account → Data management → Export your data and request the export.</li>
      <li>Garmin emails you a link, usually within a few days. Download the .zip.</li>
      <li>Upload it here. If it's over {maxMb} MB, open it and upload each <span class="font-mono">DI_CONNECT/DI-Connect-Uploaded-Files/UploadedFiles_…zip</span> file one at a time.</li>
    </ol>
    <p class="m-0 text-text2">
      Workouts are imported. Sleep, HRV and daily summaries in the export aren't read: Garmin doesn't document that format.
      Workouts you already have (same start time) are skipped. Your file is deleted as soon as the import finishes.
    </p>
  </section>

  <form class="flex flex-col gap-3 p-4 rounded-[20px] bg-bg2 border border-border" onsubmit={submit}>
    <label class="flex flex-col gap-1.5">
      <span class="text-xs text-text2">Export (.zip) or activity file (.fit, .gpx), up to {maxMb} MB</span>
      <input
        type="file"
        accept={ACCEPT_ATTR}
        disabled={uploading || running}
        onchange={onPick}
        class="text-[13px] text-text1"
        data-testid="import-file"
      />
    </label>
    {#if fileError || error}
      <p role="alert" class="m-0 text-xs text-red">{error || fileError}</p>
    {/if}
    <button
      type="submit"
      disabled={!file || !!fileError || uploading || running}
      class="h-12 rounded-[14px] border-0 bg-blue text-[#0B1420] text-sm font-medium cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
    >{uploading ? 'Uploading…' : running ? 'Import running…' : 'Upload and import'}</button>
  </form>

  {#if job}
    <section class="flex flex-col gap-2 p-4 rounded-[20px] bg-bg2 border border-border" aria-live="polite">
      <span class="text-sm font-medium truncate">{job.file_name ?? 'Upload'}</span>
      {#if running}
        <div
          class="h-2 rounded-full bg-bg3 overflow-hidden"
          role="progressbar"
          aria-label="Import progress"
          aria-valuemin="0"
          aria-valuemax="100"
          aria-valuenow={pct ?? undefined}
        >
          <div class="h-full bg-blue {pct === null ? 'w-1/3 animate-pulse' : ''}" style={pct === null ? '' : `width: ${pct}%`}></div>
        </div>
      {/if}
      <p class="m-0 text-[13px] {job.status === 'failed' ? 'text-red' : 'text-text1'}">{statusLine(job)}</p>
      {#if running}
        <p class="m-0 text-xs text-text2">You can leave this page; the import keeps going.</p>
      {/if}
    </section>
  {/if}

  {#if history.filter((h) => h.id !== job?.id && !isActive(h)).length}
    <section class="flex flex-col gap-2 px-1">
      <h2 class="m-0 text-xs uppercase tracking-wide text-text2">Earlier imports</h2>
      {#each history.filter((h) => h.id !== job?.id && !isActive(h)) as h (h.id)}
        <div class="flex flex-col gap-0.5 p-3 rounded-[14px] bg-bg2 border border-border">
          <span class="text-[13px] font-medium truncate">{h.file_name ?? 'Upload'}</span>
          <span class="text-xs {h.status === 'failed' ? 'text-red' : 'text-text2'}">{statusLine(h)}</span>
        </div>
      {/each}
    </section>
  {/if}
</div>
