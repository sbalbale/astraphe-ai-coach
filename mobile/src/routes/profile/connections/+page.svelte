<script lang="ts">
  import { App } from '@capacitor/app';
  import { Browser } from '@capacitor/browser';
  import { Capacitor } from '@capacitor/core';
  import SubpageHeader from '$lib/components/SubpageHeader.svelte';
  import { confirm } from '$lib/confirm';
  import Modal from '$lib/components/Modal.svelte';
  import { goto } from '$app/navigation';
  import { page } from '$app/stores';
  import { athleteStore } from '$lib/stores/athleteStore.svelte';
  import { api } from '$lib/api';
  import { getAuthHeaders } from '$lib/apiAuth';
  import {
    completeProviderConnect,
    connectErrorMessage,
    isConnectFailure,
    parseConnectDeepLink,
    parseConnectReturn,
    visibleConnectApps,
    type ConnectReturn
  } from '$lib/utils/providerConnect';
  import LoadErrorCard from '$lib/components/dashboard/LoadErrorCard.svelte';
  import GarminAttribution from '$lib/components/GarminAttribution.svelte';
  import { LEGAL_URLS } from '$lib/legalLinks';
  import {
    GARMIN_AI_STATEMENT,
    GARMIN_DATA_USED,
    GARMIN_DISCONNECT_NOTE,
    GARMIN_UNOFFICIAL_WARNING,
    garminConnectMode,
    garminPermissionLabels,
    garminUnlinkMessage,
    garminUnlinkResult,
    lastPushLabel,
    type GarminConnectionInfo
  } from '$lib/utils/garminConnect';
  import { garminConnection } from '$lib/stores/garminConnection.svelte';
  import { clearProviderDataCaches } from '$lib/stores/userSession';
  import { notice } from '$lib/notice.svelte';
  import { onMount } from 'svelte';
  import { connectBadge, unlinkDeletedData, unlinkMessage, type ConnectableAppId } from '$lib/utils/connectionAvailability';
  // The HealthKit plugin itself loads only when Apple Health is connected (iOS).
  import { forgetHealthKitDevice, isHealthKitAvailable } from '$lib/integrations/healthSyncState';
  import AppleHealthConsent from '$lib/components/AppleHealthConsent.svelte';

  const API_URL = import.meta.env.VITE_API_URL || 'http://localhost:8000';

  let syncing = $state('');
  let showIntervalsModal = $state(false);
  let intervalsAthleteId = $state('');
  let intervalsApiKey = $state('');
  let intervalsError = $state('');
  const intervalsFormReady = $derived(intervalsAthleteId.trim().length > 0 && intervalsApiKey.trim().length > 0);


  let showGarminModal = $state(false);
  let garminStep = $state<'credentials' | 'mfa'>('credentials');
  let garminUsername = $state('');
  let garminPassword = $state('');
  let garminMfaCode = $state('');
  let garminStateToken = $state('');
  let garminError = $state('');
  const garminCredentialsReady = $derived(
    garminUsername.trim().length > 0 && garminPassword.trim().length > 0
  );
  const garminMfaReady = $derived(garminMfaCode.trim().length > 0);

  // Official Garmin (OAuth2 PKCE): consent first, then Garmin's own consent page.
  // null until loaded. A failed load keeps the last value (or null) rather than reading as
  // "not offered", so a network blip never shows "Soon" or the wrong unlink warning.
  let garminInfo = $state<GarminConnectionInfo | null>(null);
  const garminMode = $derived(garminConnectMode(garminInfo));
  let showGarminConsent = $state(false);
  let garminConsentChecked = $state(false);

  async function loadGarminInfo(): Promise<GarminConnectionInfo | null> {
    // Shared with the screens that attribute Garmin data ("Garmin [device model]").
    const info = await garminConnection.load({ force: true });
    if (info) garminInfo = info;
    return info;
  }
  // Show the shared answer at once when another screen already loaded it.
  if (garminConnection.info) garminInfo = garminConnection.info;

  function openGarminConsent() {
    garminConsentChecked = false;
    showGarminConsent = true;
  }

  function closeGarminConsent() {
    if (syncing === 'garmin') return;
    showGarminConsent = false;
  }

  async function continueToGarmin() {
    if (!garminConsentChecked || syncing) return;
    syncing = 'garmin';
    connectError = '';
    try {
      await openOAuthAuthorize('garmin', { consent: 'true' });
      showGarminConsent = false;
    } catch (e) {
      connectError = e instanceof Error && e.message ? e.message : 'Something went wrong. Please try again.';
      showGarminConsent = false;
    } finally {
      syncing = '';
    }
  }

  // Apple Health (iOS only): Astraphe AI's explainer first (guideline 5.1.3), then iOS's own
  // permission sheet, then the backend records the link and the first sync runs.
  const onIos = isHealthKitAvailable();
  let showHealthConsent = $state(false);

  function closeHealthConsent() {
    if (syncing === 'apple') return;
    showHealthConsent = false;
  }

  async function continueToAppleHealth() {
    if (syncing) return;
    syncing = 'apple';
    connectError = '';
    try {
      const { connectAppleHealth } = await import('$lib/integrations/health');
      const { syncError } = await connectAppleHealth();
      showHealthConsent = false;
      if (syncError) connectError = syncError;
      athleteStore.applySyncStatus(await api.getSyncStatus(), { connected: true });
    } catch (e) {
      connectError = e instanceof Error && e.message ? e.message : 'Something went wrong. Please try again.';
      showHealthConsent = false;
    } finally {
      syncing = '';
    }
  }

  function useGarminPasswordInstead() {
    showGarminConsent = false;
    showGarminModal = true;
    garminStep = 'credentials';
    garminError = '';
  }

  /** Legal pages: the system browser on native, a new tab on the web. */
  function openLegal(event: MouseEvent, url: string) {
    if (!Capacitor.isNativePlatform()) return;
    event.preventDefault();
    void Browser.open({ url });
  }

  const integrations = $derived({
    apple: athleteStore.syncStatus?.integrations?.healthkit || { connected: false },
    garmin: athleteStore.syncStatus?.integrations?.garmin || { connected: false },
    whoop: athleteStore.syncStatus?.integrations?.whoop || { connected: false },
    strava: athleteStore.syncStatus?.integrations?.strava || { connected: false },
    intervals_icu: athleteStore.syncStatus?.integrations?.intervals_icu || { connected: false }
  });


  async function refreshSyncAfterOAuth() {
    // A provider was just linked and starts backfilling: refresh workouts/biometrics now too.
    athleteStore.applySyncStatus(await api.getSyncStatus(), { connected: true });
  }

  // The OAuth callback only parks the provider tokens; this signed-in account finishes
  // the link, and the backend refuses it if another account started the connect.
  const completedResults = new Set<string>();
  async function finishOAuthConnect(ret: ConnectReturn) {
    if (isConnectFailure(ret)) {
      // Cancelled, expired or failed on the provider's side: nothing to complete.
      connectError = connectErrorMessage(ret);
      return;
    }
    if (completedResults.has(ret.result)) return;
    completedResults.add(ret.result);
    syncing = ret.provider;
    connectError = '';
    try {
      const outcome = await completeProviderConnect(API_URL, ret, await getAuthHeaders());
      if (!outcome.ok) connectError = outcome.message;
      await refreshSyncAfterOAuth();
      if (ret.provider === 'garmin') await loadGarminInfo();
    } finally {
      syncing = '';
    }
  }

  // Fresh status on open. Without any status (none cached and the request failed) the rows
  // would all read "Connect", inviting the user to link an app that is already linked, so
  // show a load error with Retry instead.
  let statusState = $state<'loading' | 'ready' | 'error'>('loading');
  async function loadStatus() {
    statusState = 'loading';
    try {
      athleteStore.applySyncStatus(await api.getSyncStatusOrThrow());
      statusState = 'ready';
    } catch {
      statusState = 'error';
    }
  }
  onMount(() => {
    void loadStatus();
    void loadGarminInfo();
  });
  /** Rows are shown when the status is known (fresh, or cached while a refresh runs). */
  const statusKnown = $derived(athleteStore.syncStatus != null);

  async function onAppUrlOpen(event: { url: string }) {
    const ret = parseConnectDeepLink(event.url);
    if (!ret) return;
    void Browser.close().catch(() => {});
    await finishOAuthConnect(ret);
  }

  $effect(() => {
    const sub = App.addListener('appUrlOpen', onAppUrlOpen);
    return () => {
      void sub.then((h) => h.remove());
    };
  });

  $effect(() => {
    const ret = parseConnectReturn($page.url.searchParams);
    if (!ret) return;
    // Drop the one-time code from the address bar and history right away.
    void goto('/profile/connections', { replaceState: true });
    void finishOAuthConnect(ret);
  });

  async function openOAuthAuthorize(
    providerPath: 'whoop' | 'strava' | 'garmin',
    extra: Record<string, string> = {}
  ) {
    const isNative = Capacitor.isNativePlatform();
    const params = new URLSearchParams({ json_url: 'true', ...extra });
    if (!isNative) {
      params.set('web_return', `${window.location.origin}/profile/connections`);
    }

    const headers = await getAuthHeaders();
    const res = await fetch(
      `${API_URL}/v1/sync/oauth/${providerPath}/authorize?${params}`,
      { headers }
    );
    if (!res.ok) {
      const detail = (await res.json().catch(() => ({}))) as { detail?: string };
      throw new Error(detail.detail || `Couldn't start the connection (${res.status}).`);
    }
    const { url } = (await res.json()) as { url: string };
    if (!url) return;

    if (isNative) {
      await Browser.open({ url });
    } else {
      window.location.href = url;
    }
  }

  function closeGarminModal() {
    if (syncing === 'garmin') return;
    showGarminModal = false;
    garminStep = 'credentials';
    garminError = '';
    garminPassword = '';
    garminMfaCode = '';
    garminStateToken = '';
  }

  async function refreshAfterConnect() {
    athleteStore.applySyncStatus(await api.getSyncStatus(), { connected: true });
    await loadGarminInfo();
  }

  async function submitIntervalsIcu(event: SubmitEvent) {
    event.preventDefault();
    if (!intervalsFormReady || syncing) return;
    syncing = 'intervals_icu';
    intervalsError = '';
    const result = await api.connectIntervalsIcu({
      intervals_athlete_id: intervalsAthleteId.trim(),
      api_key: intervalsApiKey.trim(),
      days: 90
    });
    if (result?.status === 'success') {
      await refreshAfterConnect();
      showIntervalsModal = false;
      intervalsApiKey = '';
    } else {
      intervalsError = 'Connection failed';
    }
    syncing = '';
  }

  async function submitGarminCredentials(event: SubmitEvent) {
    event.preventDefault();
    if (!garminCredentialsReady || syncing) return;
    syncing = 'garmin';
    garminError = '';
    const result = await api.connectGarmin({
      username: garminUsername.trim(),
      password: garminPassword,
      days: 90
    });
    if (result?.mfa_required && result?.state_token) {
      garminStateToken = result.state_token;
      garminStep = 'mfa';
      garminPassword = '';
      syncing = '';
      return;
    }
    if (result?.status === 'success') {
      await refreshAfterConnect();
      showGarminModal = false;
      garminStep = 'credentials';
      garminError = '';
      garminUsername = '';
      garminPassword = '';
      garminMfaCode = '';
      garminStateToken = '';
    } else {
      garminError =
        typeof result?.detail === 'string' ? result.detail : 'Connection failed';
    }
    syncing = '';
  }

  async function submitGarminMfa(event: SubmitEvent) {
    event.preventDefault();
    if (!garminMfaReady || syncing || !garminStateToken) return;
    syncing = 'garmin';
    garminError = '';
    const result = await api.connectGarminMfa({
      state_token: garminStateToken,
      mfa_code: garminMfaCode.trim(),
      days: 90
    });
    if (result?.status === 'success') {
      await refreshAfterConnect();
      showGarminModal = false;
      garminStep = 'credentials';
      garminError = '';
      garminUsername = '';
      garminPassword = '';
      garminMfaCode = '';
      garminStateToken = '';
    } else {
      garminError =
        typeof result?.detail === 'string' ? result.detail : 'MFA verification failed';
    }
    syncing = '';
  }

  // Shown above the list. Errors used to only reach the console, and an exception
  // left `syncing` set, disabling every Connect/Unlink button until reload.
  let connectError = $state('');

  async function toggleIntegration(id: string) {
    if (syncing) return;
    syncing = id;
    connectError = '';
    try {
      await runToggle(id);
    } catch (e) {
      connectError = e instanceof Error && e.message ? e.message : 'Something went wrong. Please try again.';
    } finally {
      syncing = '';
    }
  }

  /** Unlink, and drop the app's cached copies when the server deleted the provider's data. */
  async function unlinkProvider(provider: string): Promise<Record<string, any>> {
    const res = await athleteStore.unlinkIntegration(provider);
    if (unlinkDeletedData(provider, res)) clearProviderDataCaches();
    return res;
  }

  async function runToggle(id: string) {
    if (id === 'apple') {
      if (integrations.apple.connected) {
        await unlinkProvider('healthkit');
        forgetHealthKitDevice();
      } else if (onIos) {
        showHealthConsent = true;
      }
    } else if (id === 'whoop') {
      if (integrations.whoop.connected) {
        await unlinkProvider('whoop');
      } else {
        await openOAuthAuthorize('whoop');
      }
    } else if (id === 'strava') {
      if (integrations.strava.connected) {
        await unlinkProvider('strava');
      } else {
        await openOAuthAuthorize('strava');
      }
    } else if (id === 'intervals_icu') {
      if (integrations.intervals_icu.connected) {
        await unlinkProvider('intervals_icu');
      } else {
        showIntervalsModal = true;
      }
    } else if (id === 'garmin') {
      if (integrations.garmin.connected || garminReconnect) {
        const official = garminInfo?.auth_method === 'oauth2';
        const res = await unlinkProvider('garmin');
        if (official) notice.info(garminUnlinkResult(res, garminInfo?.credential_login_enabled === true));
        await loadGarminInfo();
        return;
      }
      const mode = garminInfo ? garminMode : garminConnectMode(await loadGarminInfo());
      if (!garminInfo) {
        throw new Error("Couldn't load Garmin connection options. Check your connection and try again.");
      } else if (mode === 'official' || mode === 'choice') {
        openGarminConsent();
      } else if (mode === 'credential') {
        showGarminModal = true;
        garminStep = 'credentials';
        garminError = '';
      } else {
        throw new Error("Garmin isn't available on this server yet.");
      }
    }
  }

  /**
   * A password-login link while that login is switched off: it no longer syncs, so it isn't
   * shown as connected. "Reconnect with Garmin" runs the official connect (the same consent
   * flow as a first connect); linking replaces the old row.
   */
  const garminReconnect = $derived(
    (integrations.garmin as { needs_reconnect?: boolean }).needs_reconnect === true || garminInfo?.needs_reconnect === true
  );
  const garminLastPush = $derived(garminInfo?.auth_method === 'oauth2' ? lastPushLabel(garminInfo.last_push_at) : null);

  async function reconnectGarmin() {
    if (syncing) return;
    connectError = '';
    const info = garminInfo ?? (await loadGarminInfo());
    if (!info) {
      connectError = "Couldn't load Garmin connection options. Check your connection and try again.";
    } else if (info.official_available) {
      openGarminConsent();
    } else {
      connectError = "Garmin isn't available on this server yet.";
    }
  }

  type AppId = ConnectableAppId;
  const APPS: { id: AppId; name: string; mono: string; desc: string }[] = [
    { id: 'whoop', name: 'WHOOP', mono: 'WH', desc: 'Recovery & HRV · sleep' },
    { id: 'garmin', name: 'Garmin Connect', mono: 'GC', desc: 'Wearables & training log' },
    { id: 'strava', name: 'Strava', mono: 'ST', desc: 'Activities & routes' },
    { id: 'apple', name: 'Apple Health', mono: 'AH', desc: 'Sleep, heart & workouts · read only' }
  ];
  // The iOS app hides rows that can't be connected there (App Store guideline 2.1): any
  // row connectBadge() would badge ("Soon" / "Not available" / "iPhone app") unless linked.
  const shownApps = $derived(
    visibleConnectApps(
      APPS,
      new Set(
        APPS.filter(
          (a) => connectBadge(a.id, false, (integrations[a.id] as { available?: boolean }).available, onIos) !== null
        ).map((a) => a.id)
      ),
      (id) => integrations[id].connected,
      Capacitor.isNativePlatform()
    )
  );

  const field =
    'w-full h-12 px-3.5 bg-bg0 border border-border rounded-[14px] text-[16px] text-text0 outline-none focus:border-blue';

  async function unlinkApp(id: string, name: string) {
    // Unless the connection is known to be the unofficial session, warn about the purge
    // (the server deletes Garmin data for official connections).
    const garminOfficial = id === 'garmin' && garminInfo?.auth_method !== 'credential' && !garminReconnect;
    const ok = await confirm({
      title: `Unlink ${name}?`,
      message: garminOfficial
        ? garminUnlinkMessage(garminInfo?.credential_login_enabled === true)
        : unlinkMessage(id, name),
      confirmText: 'Unlink',
      cancelText: 'Cancel',
      confirmTone: 'danger'
    });
    if (ok) await toggleIntegration(id);
  }
</script>

<svelte:head><title>Connected apps · Astraphe AI</title></svelte:head>

<div class="flex flex-col gap-3 pb-6">
  <SubpageHeader
    title="Connected apps"
    subtitle="Where Astraphe AI reads your training and body data. When two sources overlap, the more accurate sensor wins."
  />
  {#if connectError}
    <p role="alert" class="m-0 px-4 py-3 rounded-[14px] bg-red-dim border border-red/30 text-[13px] text-red">{connectError}</p>
  {/if}

  {#if !statusKnown}
    {#if statusState === 'error'}
      <LoadErrorCard title="Couldn't load your connected apps" compact onretry={loadStatus} />
    {:else}
      <p class="m-0 px-1 py-3 text-[13px] text-text2" role="status">Loading your connected apps…</p>
    {/if}
  {:else}
  {#each shownApps as app (app.id)}
    {@const connected = integrations[app.id].connected}
    {@const badge = connectBadge(app.id, connected, (integrations[app.id] as { available?: boolean }).available, onIos)}
    <div class="flex items-center gap-3 p-3.5 rounded-[20px] bg-bg2 border border-border">
      {#if app.id === 'garmin'}
        <!-- The official Garmin Connect app tile (Garmin brand guidelines), not a monogram. -->
        <img src="/garmin-connect-tile.png" alt="" aria-hidden="true" width="44" height="44" class="shrink-0 w-11 h-11 rounded-xl" />
      {:else}
        <span aria-hidden="true" class="shrink-0 w-11 h-11 rounded-xl bg-bg3 flex items-center justify-center font-mono text-[13px] text-text1">{app.mono}</span>
      {/if}
      <span class="flex-1 min-w-0 flex flex-col gap-0.5">
        <span class="text-base font-medium">{app.name}</span>
        <span class="text-[13px] leading-snug text-text2 line-clamp-2">{app.desc}</span>
        {#if app.id === 'garmin' && garminReconnect && !connected}
          <span class="text-[12px] text-amber" data-testid="garmin-reconnect-note">This Garmin connection has stopped syncing. Reconnect to keep receiving new data.</span>
        {:else if app.id === 'garmin' && connected && garminInfo?.connected}
          <span class="flex items-center gap-2 flex-wrap">
            <GarminAttribution class="text-[12px] text-text2" device={garminInfo.device_model} />
            {#if garminInfo.auth_method === 'credential'}
              <span class="text-[12px] text-amber">Unofficial sign-in</span>
            {:else if garminInfo.permissions.length}
              <span class="text-[12px] text-text2">{garminPermissionLabels(garminInfo.permissions).join(' · ')}</span>
            {/if}
          </span>
          {#if garminLastPush}<span class="text-[12px] text-text2" data-testid="garmin-last-push">{garminLastPush}</span>{/if}
        {/if}
      </span>
      {#if app.id === 'garmin' && garminReconnect && !connected}
        <span class="shrink-0 flex flex-col items-end gap-0.5">
          <button
            type="button"
            class="h-10 px-3.5 rounded-xl border border-border bg-transparent text-blue text-[13px] font-medium cursor-pointer disabled:opacity-50"
            disabled={syncing !== ''}
            onclick={reconnectGarmin}
          >{syncing === 'garmin' ? 'Opening Garmin…' : 'Reconnect with Garmin'}</button>
          <button
            type="button"
            aria-label="Unlink {app.name}"
            class="h-8 px-1 border-0 bg-transparent text-[12px] text-text2 underline cursor-pointer disabled:opacity-50"
            disabled={syncing !== ''}
            onclick={() => unlinkApp(app.id, app.name)}
          >Unlink</button>
        </span>
      {:else if badge || (app.id === 'garmin' && garminInfo != null && garminMode === 'unavailable' && !connected)}
        <span class="shrink-0 h-10 px-3 rounded-xl border border-border text-[13px] text-text2 flex items-center">{badge ?? 'Not available'}</span>
      {:else if connected}
        <button
          type="button"
          aria-label="Unlink {app.name}"
          class="shrink-0 h-10 px-2 flex items-center gap-1.5 border-0 bg-transparent text-[13px] text-green cursor-pointer disabled:opacity-50"
          disabled={syncing !== ''}
          onclick={() => unlinkApp(app.id, app.name)}
        >
          <span aria-hidden="true" class="w-1.5 h-1.5 rounded-full bg-green"></span>{syncing === app.id ? 'Unlinking…' : 'Connected'}
        </button>
      {:else}
        <button
          type="button"
          class="shrink-0 h-10 px-3.5 rounded-xl border border-border bg-transparent text-blue text-[13px] font-medium cursor-pointer disabled:opacity-50"
          disabled={syncing !== ''}
          onclick={() => toggleIntegration(app.id)}
        >{syncing === app.id ? 'Connecting…' : 'Connect'}</button>
      {/if}
    </div>
  {/each}

  <!-- Intervals.icu: credentials inline -->
  <div class="flex flex-col gap-3 p-4 rounded-[20px] bg-bg2 border {integrations.intervals_icu.connected ? 'border-border' : 'border-blue/25'}">
    <div class="flex items-center gap-3">
      <span aria-hidden="true" class="shrink-0 w-11 h-11 rounded-xl bg-blue-dim flex items-center justify-center font-mono text-[13px] text-blue">IC</span>
      <span class="flex-1 min-w-0 flex flex-col gap-0.5">
        <span class="text-base font-medium">Intervals.icu</span>
        <span class="text-[13px] leading-snug text-text2 line-clamp-2">Workouts & recovery · plan sync</span>
      </span>
      {#if integrations.intervals_icu.connected}
        <button
          type="button"
          aria-label="Unlink Intervals.icu"
          class="shrink-0 h-10 px-2 flex items-center gap-1.5 border-0 bg-transparent text-[13px] text-green cursor-pointer disabled:opacity-50"
          disabled={syncing !== ''}
          onclick={() => unlinkApp('intervals_icu', 'Intervals.icu')}
        >
          <span aria-hidden="true" class="w-1.5 h-1.5 rounded-full bg-green"></span>{syncing === 'intervals_icu' ? 'Unlinking…' : 'Connected'}
        </button>
      {/if}
    </div>
    {#if !integrations.intervals_icu.connected}
      <form class="flex flex-col gap-3" onsubmit={submitIntervalsIcu}>
        <div class="grid grid-cols-2 gap-2.5">
          <label class="flex flex-col gap-1.5">
            <span class="text-xs text-text2">Athlete ID</span>
            <input class={field} bind:value={intervalsAthleteId} placeholder="i12345" autocomplete="off" autocapitalize="none" autocorrect="off" spellcheck={false} enterkeyhint="next" />
          </label>
          <label class="flex flex-col gap-1.5">
            <span class="text-xs text-text2">API key</span>
            <input class={field} bind:value={intervalsApiKey} type="password" placeholder="••••••••" autocomplete="off" autocapitalize="none" autocorrect="off" spellcheck={false} enterkeyhint="go" />
          </label>
        </div>
        {#if intervalsError}<p class="m-0 text-xs text-red">{intervalsError}</p>{/if}
        <button
          type="submit"
          disabled={!intervalsFormReady || syncing === 'intervals_icu'}
          class="h-12 rounded-[14px] border-0 bg-blue text-[#0B1420] text-sm font-medium cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
        >{syncing === 'intervals_icu' ? 'Connecting…' : 'Connect Intervals.icu'}</button>
      </form>
    {/if}
  </div>
  {/if}

  <!-- History import: the official Garmin connection only sends new activities. -->
  <a
    href="/profile/connections/import"
    class="flex items-center gap-3 p-3.5 rounded-[20px] bg-bg2 border border-border no-underline text-text0"
  >
    <span aria-hidden="true" class="shrink-0 w-11 h-11 rounded-xl bg-bg3 flex items-center justify-center font-mono text-[13px] text-text1">↑</span>
    <span class="flex-1 min-w-0 flex flex-col gap-0.5">
      <span class="text-base font-medium">Import history</span>
      <span class="text-[13px] leading-snug text-text2 line-clamp-2">Garmin export (.zip), FIT or GPX files</span>
    </span>
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true" class="shrink-0 text-text2"><path d="m9 6 6 6-6 6"></path></svg>
  </a>
</div>

<!-- The unofficial password login exists only when this server enables it. -->
<Modal
  show={showGarminModal && garminInfo?.credential_login_enabled === true}
  title={garminStep === 'mfa' ? 'Garmin verification' : 'Garmin Connect'}
  onClose={closeGarminModal}
>
  {#if garminStep === 'credentials'}
    <form class="flex flex-col gap-4" onsubmit={submitGarminCredentials}>
      <p role="note" class="m-0 px-3 py-2.5 rounded-[12px] bg-red-dim border border-red/30 text-[12px] text-red leading-relaxed">
        {GARMIN_UNOFFICIAL_WARNING}
      </p>
      <p class="m-0 text-[13px] text-text1 leading-relaxed">
        Sign in with your Garmin account. Your password isn't stored — only a session token is kept.
        Changing your Garmin password ends that session.
      </p>
      <label class="flex flex-col gap-1.5">
        <span class="text-xs text-text2">Email or username</span>
        <input class={field} bind:value={garminUsername} type="text" inputmode="email" autocomplete="username" autocapitalize="none" autocorrect="off" spellcheck={false} enterkeyhint="next" />
      </label>
      <label class="flex flex-col gap-1.5">
        <span class="text-xs text-text2">Password</span>
        <input class={field} bind:value={garminPassword} type="password" autocomplete="current-password" enterkeyhint="go" />
      </label>
      {#if garminError}<p class="m-0 text-xs text-red">{garminError}</p>{/if}
      <div class="flex gap-2">
        <button type="button" class="flex-1 h-12 rounded-[14px] border border-border bg-transparent text-sm text-text0 cursor-pointer" onclick={closeGarminModal}>Cancel</button>
        <button
          type="submit"
          disabled={!garminCredentialsReady || syncing === 'garmin'}
          class="flex-1 h-12 rounded-[14px] border-0 bg-blue text-[#0B1420] text-sm font-medium cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
        >{syncing === 'garmin' ? 'Connecting…' : 'Connect'}</button>
      </div>
    </form>
  {:else}
    <form class="flex flex-col gap-4" onsubmit={submitGarminMfa}>
      <p class="m-0 text-[13px] text-text1 leading-relaxed">Enter the verification code from your Garmin MFA method to finish connecting.</p>
      <label class="flex flex-col gap-1.5">
        <span class="text-xs text-text2">Verification code</span>
        <input class="{field} font-mono" bind:value={garminMfaCode} inputmode="numeric" pattern="[0-9]*" autocomplete="one-time-code" enterkeyhint="done" />
      </label>
      {#if garminError}<p class="m-0 text-xs text-red">{garminError}</p>{/if}
      <div class="flex gap-2">
        <button type="button" class="flex-1 h-12 rounded-[14px] border border-border bg-transparent text-sm text-text0 cursor-pointer" onclick={closeGarminModal}>Cancel</button>
        <button
          type="submit"
          disabled={!garminMfaReady || syncing === 'garmin'}
          class="flex-1 h-12 rounded-[14px] border-0 bg-blue text-[#0B1420] text-sm font-medium cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
        >{syncing === 'garmin' ? 'Verifying…' : 'Verify'}</button>
      </div>
    </form>
  {/if}
</Modal>

<Modal show={showGarminConsent} title="Connect Garmin" onClose={closeGarminConsent}>
  <div class="flex flex-col gap-4" data-testid="garmin-consent">
    <p class="m-0 text-[13px] text-text1 leading-relaxed">
      Astraphe AI uses the official Garmin Connect API. After you continue, Garmin asks you which data to share.
      From then on, Garmin sends Astraphe AI new data as you sync your device. Past history isn't imported;
      you can add past workouts from a Garmin export with Import history.
    </p>
    <div class="flex flex-col gap-1.5">
      <span class="text-xs text-text2">What Astraphe AI receives from Garmin (only what you allow)</span>
      <ul class="m-0 pl-5 text-[13px] text-text1 leading-relaxed">
        {#each GARMIN_DATA_USED as item (item)}<li>{item}</li>{/each}
      </ul>
    </div>
    <p class="m-0 text-[13px] text-text1 leading-relaxed">
      {GARMIN_AI_STATEMENT}
      <a
        class="text-blue underline"
        href={LEGAL_URLS.aiTransparency}
        target="_blank"
        rel="noopener noreferrer"
        onclick={(e) => openLegal(e, LEGAL_URLS.aiTransparency)}
      >How Astraphe AI uses AI</a>
    </p>
    <p class="m-0 text-[12px] text-text2 leading-relaxed">{GARMIN_DISCONNECT_NOTE}</p>
    <label class="flex items-start gap-2.5 text-[13px] text-text0 leading-relaxed cursor-pointer">
      <input type="checkbox" class="mt-1" bind:checked={garminConsentChecked} />
      <span>I agree that Astraphe AI may receive this Garmin data and analyse it with its AI coach as described.</span>
    </label>
    <div class="flex gap-2">
      <button type="button" class="flex-1 h-12 rounded-[14px] border border-border bg-transparent text-sm text-text0 cursor-pointer" onclick={closeGarminConsent}>Cancel</button>
      <button
        type="button"
        disabled={!garminConsentChecked || syncing === 'garmin'}
        class="flex-1 h-12 rounded-[14px] border-0 bg-blue text-[#0B1420] text-sm font-medium cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed"
        onclick={continueToGarmin}
      >{syncing === 'garmin' ? 'Opening Garmin…' : 'Continue to Garmin'}</button>
    </div>
    {#if garminMode === 'choice'}
      <button
        type="button"
        class="self-start border-0 bg-transparent p-0 text-[12px] text-text2 underline cursor-pointer"
        onclick={useGarminPasswordInstead}
      >Sign in with Garmin password instead (unofficial)</button>
    {/if}
  </div>
</Modal>

<Modal show={showHealthConsent} title="Connect Apple Health" onClose={closeHealthConsent}>
  <AppleHealthConsent busy={syncing === 'apple'} onCancel={closeHealthConsent} onContinue={continueToAppleHealth} />
</Modal>
