<script lang="ts">
  import { onMount } from 'svelte';
  import SubpageHeader from '$lib/components/SubpageHeader.svelte';
  import ToggleSwitch from '$lib/components/ToggleSwitch.svelte';
  import { confirm } from '$lib/confirm';
  import { supabase } from '$lib/supabase';
  import { authStore } from '$lib/stores/authStore.svelte';
  import {
    loadConnectedApps,
    revokeConnectedApp,
    saveShareSettings,
    type ConnectedApp,
    type ConnectedAppsClient,
    type ShareKey,
  } from '$lib/connectedAiApps';

  const client = supabase as unknown as ConnectedAppsClient;
  const ENV_VERIFIED = import.meta.env.VITE_VERIFIED_OAUTH_CLIENTS;

  let status = $state<'loading' | 'ready' | 'error'>('loading');
  let apps = $state<ConnectedApp[]>([]);
  let garminApproved = $state(false);
  let settingsLoaded = $state(false);
  let busy = $state<string | null>(null);
  let message = $state<string | null>(null);

  async function load() {
    status = 'loading';
    try {
      const state = await loadConnectedApps(client, ENV_VERIFIED);
      apps = state.apps;
      garminApproved = state.garminApproved;
      settingsLoaded = state.settingsLoaded;
      status = 'ready';
    } catch {
      status = 'error';
    }
  }

  onMount(load);

  const SHARE_ROWS: { key: ShareKey; title: string; desc: string }[] = [
    {
      key: 'share_whoop',
      title: 'WHOOP data',
      desc: 'Workouts, sleep, recovery and HRV that came from WHOOP.',
    },
    {
      key: 'share_garmin',
      title: 'Garmin data',
      desc: 'Workouts and health data that came from Garmin.',
    },
    {
      key: 'share_memories',
      title: 'Coach memory',
      desc: 'Notes the coach saved about you, such as goals, races and injuries.',
    },
  ];

  async function toggle(app: ConnectedApp, key: ShareKey) {
    const userId = authStore.user?.id;
    if (!userId || busy || !settingsLoaded) return;
    if (key === 'share_garmin' && !garminApproved && !app.settings.share_garmin) return;
    const next = { ...app.settings, [key]: !app.settings[key] };
    busy = app.clientId;
    message = null;
    try {
      await saveShareSettings(client, userId, app.clientId, next);
      app.settings = next;
    } catch {
      message = "Couldn't save that change. Check your connection and try again.";
    } finally {
      busy = null;
    }
  }

  async function revoke(app: ConnectedApp) {
    const userId = authStore.user?.id;
    if (!userId || busy) return;
    const ok = await confirm({
      title: `Disconnect ${app.name}?`,
      message: `${app.name} loses access to your Astraphe AI data right away. To use it again you'll have to reconnect it from the app.`,
      confirmText: 'Disconnect',
      confirmTone: 'danger',
    });
    if (!ok) return;
    busy = app.clientId;
    message = null;
    try {
      await revokeConnectedApp(client, userId, app.clientId);
      apps = apps.filter((a) => a.clientId !== app.clientId);
      message = `${app.name} was disconnected.`;
    } catch {
      message = "Couldn't disconnect that app. Check your connection and try again.";
    } finally {
      busy = null;
    }
  }

  function formatDate(iso: string | null): string {
    if (!iso) return '';
    const d = new Date(iso);
    return Number.isNaN(d.getTime()) ? '' : d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
  }
</script>

<svelte:head><title>Connected AI apps · Astraphe AI</title></svelte:head>

<div class="flex flex-col gap-4 pb-6">
  <SubpageHeader title="Connected AI apps" />

  <p class="m-0 text-[13px] leading-[1.45] text-text2">
    AI apps you connected to Astraphe AI (for example Claude, through Astraphe AI's MCP server) can read your
    workouts, plans, training load, zones and daily health data. Choose below what else each app may
    see. Your coach chats and any Strava data are never shared with connected apps.
  </p>

  {#if message}
    <p role="status" class="m-0 px-4 py-3 rounded-[14px] bg-bg2 border border-border text-[13px] text-text0">{message}</p>
  {/if}

  {#if status === 'loading'}
    <p class="m-0 text-sm text-text2">Loading…</p>
  {:else if status === 'error'}
    <section class="flex flex-col gap-3 p-5 rounded-[24px] bg-bg2 border border-border">
      <p class="m-0 text-sm text-text0">Couldn't load your connected apps.</p>
      <button type="button" class="h-11 rounded-[14px] border border-border bg-transparent text-sm text-text0 cursor-pointer" onclick={load}>
        Try again
      </button>
    </section>
  {:else if apps.length === 0}
    <section class="p-5 rounded-[24px] bg-bg2 border border-border">
      <p class="m-0 text-sm text-text0">No AI apps are connected.</p>
    </section>
  {:else}
    {#if !settingsLoaded}
      <p role="alert" class="m-0 px-4 py-3 rounded-[14px] bg-red-dim border border-red/30 text-[13px] text-red">
        Couldn't load what each app may see, so these switches are locked. You can still disconnect an app.
      </p>
    {/if}
    {#each apps as app (app.clientId)}
      <section aria-label={app.name} class="bg-bg2 border border-border rounded-[24px] px-5 py-4 flex flex-col gap-1">
        <div class="flex items-center gap-2 flex-wrap">
          <span class="text-base font-medium break-words">{app.name}</span>
          {#if app.verified}
            <span class="font-mono text-[11px] px-2 py-0.5 rounded-full bg-blue/15 text-blue">Verified</span>
          {:else}
            <span class="font-mono text-[11px] px-2 py-0.5 rounded-full bg-red-dim text-red">Unverified</span>
          {/if}
        </div>
        {#if app.grantedAt}
          <span class="text-[13px] text-text2">Connected {formatDate(app.grantedAt)}</span>
        {/if}
        {#if !app.verified}
          <span class="text-[13px] leading-[1.4] text-text2">Astraphe AI hasn't reviewed this app. Anyone can register an app with any name.</span>
        {/if}

        <div class="flex flex-col mt-2">
          {#each SHARE_ROWS as row (row.key)}
            {@const garminLocked = row.key === 'share_garmin' && !garminApproved}
            <div class="flex items-center gap-4 py-3 border-t border-border">
              <div class="flex-1 min-w-0 flex flex-col gap-0.5">
                <span class="text-sm font-medium">{row.title}</span>
                <span class="text-[13px] leading-[1.4] text-text2">
                  {garminLocked ? "Not available yet: Garmin hasn't approved sharing with AI apps." : row.desc}
                </span>
              </div>
              <ToggleSwitch
                label={`Share ${row.title} with ${app.name}`}
                checked={app.settings[row.key] && !garminLocked}
                disabled={busy !== null || !settingsLoaded || (garminLocked && !app.settings[row.key])}
                onchange={() => toggle(app, row.key)}
              />
            </div>
          {/each}
          <div class="flex items-center gap-4 py-3 border-t border-border">
            <div class="flex-1 min-w-0 flex flex-col gap-0.5">
              <span class="text-sm font-medium">Strava data and coach chats</span>
              <span class="text-[13px] leading-[1.4] text-text2">Never shared with connected apps.</span>
            </div>
          </div>
        </div>

        <button
          type="button"
          class="mt-2 h-11 rounded-[14px] border border-red/70 bg-transparent text-red text-sm font-medium cursor-pointer disabled:opacity-50"
          disabled={busy !== null}
          onclick={() => revoke(app)}
        >
          {busy === app.clientId ? 'Working…' : 'Disconnect'}
        </button>
      </section>
    {/each}
  {/if}
</div>
