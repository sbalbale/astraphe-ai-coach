<script lang="ts">
  import '../app.css';
  import '$lib/fonts';
  import { onMount, untrack } from 'svelte';
  import { installGlobalHandlers } from '$lib/clientLog';
  import { initKeyboard } from '$lib/keyboard';
  import { page } from '$app/stores';
  import { afterNavigate, beforeNavigate, goto } from '$app/navigation';
  import { initOverlayHistory, overlayAfterNavigate, overlayBeforeNavigate } from '$lib/actions/historyOverlay.svelte';
  import { createScrollRestorer } from '$lib/scrollRestore';
  import NoticeHost from '$lib/components/NoticeHost.svelte';
  import { resolve } from '$app/paths';
  import { installInAppLinkInterceptor, navTo, recordHistoryEntry } from '$lib/nav';
  import { safeRedirectPath, signInPathFor } from '$lib/utils/safeRedirect';
  import WideNav from '$lib/components/WideNav.svelte';
  import CommandPalette from '$lib/components/CommandPalette.svelte';
  import { viewport } from '$lib/stores/viewport.svelte';
  import { commandPalette } from '$lib/stores/commandPalette.svelte';
  import { WIDE_NAV } from '$lib/wideNav';
  import BottomNav from '$lib/components/BottomNav.svelte';
  import { format } from 'date-fns';
  import { pageHeader } from '$lib/stores/pageHeader.svelte';
  import { garminHeader } from '$lib/stores/garminHeader.svelte';
  import GarminAttribution from '$lib/components/GarminAttribution.svelte';
  import { isProfileComplete } from '$lib/utils/profile';
  import DatePicker from '$lib/components/DatePicker.svelte';
  import { subtabsFor, titleFor } from '$lib/navTabs';
  import ConfirmHost from '$lib/components/ConfirmHost.svelte';
  import { analysisNavEpoch } from '$lib/analysisNavEpoch.svelte';
  import { authStore } from '$lib/stores/authStore.svelte';
  import { athleteStore } from '$lib/stores/athleteStore.svelte';
  import { clearUserScopedState, syncUserScope } from '$lib/stores/userSession';
  import { connectDeepLinkPath } from '$lib/utils/providerConnect';
  import { authLinkForwardPath, authLinkTarget, sessionFromAuthLink } from '$lib/authDeepLink';
  import { NOTIFICATION_OPEN_MESSAGE } from '$lib/utils/coachThreads';
  import { safeNotificationPath } from '$lib/services/pushNotifications';
  import PushPrimer from '$lib/components/notifications/PushPrimer.svelte';
  import { enablePushFromPrimer, shouldShowPushPrimer, snoozePushPrimer } from '$lib/pushPrimer';
  import { enablePushMessage } from '$lib/utils/notificationUi';
  import { notice } from '$lib/notice.svelte';
  import { consentStore } from '$lib/stores/consentStore.svelte';
  import { clearPendingConsent, markIneligible, onConsentSignal } from '$lib/consent';

  /** The element that scrolls the page (the window never does): see lib/scrollRestore. */
  let scroller = $state<HTMLElement | null>(null);
  const scroll = createScrollRestorer(() => scroller);

  beforeNavigate((nav) => {
    overlayBeforeNavigate(nav);
    scroll.before(nav);
  });

  afterNavigate((nav) => {
    analysisNavEpoch.bump();
    overlayAfterNavigate(nav);
    scroll.after(nav);
    if (nav.to) recordHistoryEntry(nav.to.url);
  });

  /** Same pathname but ?workout_id= — plain <a href="/training"> may not navigate; force list view. */
  function onTrainingTabClick(e: MouseEvent) {
    if (
      $page.url.pathname === '/training' &&
      $page.url.searchParams.has('workout_id')
    ) {
      e.preventDefault();
      goto(resolve('/training'), { keepFocus: true, noScroll: true });
    }
  }

  const props = $props();
  
  let innerWidth = $state(0);
  $effect.pre(() => {
    viewport.width = innerWidth;
  });
  let wide = $derived(viewport.wide);
  // The palette only exists on wide layouts: don't let it reappear after a resize round trip.
  $effect(() => {
    if (!wide) commandPalette.hide();
  });
  let pushInitialized = false;
  // Push permission hasn't been asked on this device yet: explain before the OS prompt.
  let pushPrimerOpen = $state(false);
  let pushPrimerBusy = $state(false);

  function dismissPushPrimer() {
    snoozePushPrimer();
    pushPrimerOpen = false;
  }

  async function enablePushPrimer() {
    pushPrimerBusy = true;
    try {
      const message = enablePushMessage(await enablePushFromPrimer());
      if (message) notice.error(message);
    } catch {
      notice.error(enablePushMessage('failed') ?? "Couldn't turn on push.");
    } finally {
      pushPrimerBusy = false;
      pushPrimerOpen = false;
    }
  }
  // Plain (non-reactive) so writing it never re-runs the effect that reads it.
  let lastUserId: string | null = null;
  
  let isAuthRoute = $derived($page.url.pathname.startsWith('/auth'));
  let isAuthFlowRoute = $derived(
    ['/auth/callback', '/auth/reset-password', '/auth/account-deleted'].includes($page.url.pathname)
  );
  let isOnboardingRoute = $derived($page.url.pathname === '/onboarding');
  /** The blocking consent screen, and the pages it links to (left alone by the consent gate). */
  let isConsentRoute = $derived($page.url.pathname === '/consent');
  let consentGateExempt = $derived(isConsentRoute || $page.url.pathname === '/profile/delete-account');
  // The MCP OAuth consent screen: needs to render standalone (no Sidebar/BottomNav) and,
  // for a logged-out visitor, must NOT be redirected to /auth/signin the way every other
  // route is below — that redirect drops the ?authorization_id= query param, permanently
  // losing the pending OAuth request. See mobile/src/routes/oauth/consent/+page.svelte
  // and docs/MCP_SERVER.md.
  let isOAuthRoute = $derived($page.url.pathname.startsWith('/oauth/'));
  let isNoShellRoute = $derived(isAuthRoute || isOnboardingRoute || isOAuthRoute || isConsentRoute);
  /**
   * Workout detail (map hero), Me pages and Upgrade draw their own header, so the page header
   * steps aside. Matched on the route, not the path, so a 404 under /profile keeps its title.
   */
  let hidePageHeader = $derived(
    ($page.url.pathname === '/training' && $page.url.searchParams.has('workout_id')) ||
      !!$page.route.id?.startsWith('/profile') ||
      $page.route.id === '/upgrade' ||
      $page.url.pathname === '/readiness'
  );
  let mobileSubtabs = $derived(subtabsFor($page.url.pathname));
  /** Wide layouts: pages with their own header (workout detail, Me, Readiness, Coach, …) opt out. */
  let showWideHeader = $derived(!hidePageHeader && !pageHeader.hideOnWide && $page.url.pathname !== '/chat');
  let mobileEyebrow = $derived($page.url.pathname === '/dashboard' ? format(new Date(), 'EEE dd MMM') : pageHeader.eyebrow);
  let wideEyebrow = $derived(
    pageHeader.wideEyebrow ||
      pageHeader.eyebrow ||
      ($page.url.pathname === '/dashboard' ? format(new Date(), 'EEEE d MMMM') : '')
  );

  /** Wide layouts: Cmd/Ctrl+K opens the palette; 1-5 jump to a section when not typing. */
  function onGlobalKey(e: KeyboardEvent) {
    if (!wide || isNoShellRoute || !authStore.user) return;
    if ((e.metaKey || e.ctrlKey) && (e.key === 'k' || e.key === 'K')) {
      e.preventDefault();
      // Not over a modal (a confirm, Log activity, …): the palette would open on top of it and a
      // pick would leave it on the next page. The palette's own dialog can still close itself.
      if (!commandPalette.open && document.querySelector('[role="dialog"][aria-modal="true"]')) return;
      commandPalette.toggle();
      return;
    }
    if (commandPalette.open || e.metaKey || e.ctrlKey || e.altKey || e.repeat) return;
    const t = e.target as HTMLElement | null;
    if (t && (t.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(t.tagName))) return;
    if (document.querySelector('[role="dialog"][aria-modal="true"]')) return;
    const item = WIDE_NAV.find((n) => n.key === e.key);
    if (item) {
      e.preventDefault();
      navTo(item.href);
    }
  }
  let headerTitle = $derived(titleFor($page.url.pathname));
  let avatarInitials = $derived.by(() => {
    const name: string =
      athleteStore.profile?.display_name || authStore.user?.user_metadata?.full_name || '';
    const parts = name.trim().split(/\s+/).filter(Boolean);
    if (parts.length === 0) return 'A';
    return ((parts[0][0] ?? '') + (parts.length > 1 ? parts[parts.length - 1][0] : '')).toUpperCase();
  });
  /** Logo header already adds bottom spacing; skip duplicate top pad on these pages. */
  const mobileTightContentTopRoutes = ['/profile', '/plan'];
  let hasMobileTightContentTop = $derived(mobileTightContentTopRoutes.includes($page.url.pathname));

  /** Under the minimum age (the server has deleted the account): sign out, generic screen. */
  async function handleNotEligible() {
    markIneligible();
    clearPendingConsent();
    consentStore.reset();
    await authStore.signOut().catch(() => {});
    await goto('/auth/signup', { replaceState: true });
  }

  onMount(() => {
    // Send uncaught errors and API 5xx responses to the backend log (POST /v1/client-log).
    installGlobalHandlers();
    // A gated request answered 403 consent_required / not_eligible (lib/consent.ts).
    const offConsent = onConsentSignal((signal) => {
      if (signal === 'not_eligible') {
        void handleNotEligible();
        return;
      }
      // Re-read: a withdrawal (Privacy settings) only gates the feature, it doesn't block.
      void consentStore.refresh().then(() => {
        if (consentStore.status?.blocking?.length && !consentGateExempt) {
          void goto(`/consent?next=${encodeURIComponent($page.url.pathname + $page.url.search)}`, { replaceState: true });
        }
      });
    });
    // On-screen keyboard: lift the page above it, no focus zoom, tap outside to close it.
    const removeKeyboard = initKeyboard();
    // Remove the HTML-only pre-load indicator once Svelte has mounted
    document.getElementById('pre-load')?.remove();
    // A reload with a modal or sheet open left its Back entry behind: drop it.
    initOverlayHistory();

    const removeLinkInterceptor = installInAppLinkInterceptor();

    // A notification tapped while the app is open: the service worker posts the page to open
    // (navigating the window from the worker didn't work on phones).
    const onWorkerMessage = (e: MessageEvent) => {
      if (e.data?.type !== NOTIFICATION_OPEN_MESSAGE) return;
      void goto(safeNotificationPath(e.data.url)).catch(() => {});
    };
    navigator.serviceWorker?.addEventListener('message', onWorkerMessage);

    // Dynamic import so a Capacitor bridge error can't crash the layout
    let cleanup: (() => void) | null = null;
    import('@capacitor/app')
      .then(({ App }) =>
        App.addListener('appUrlOpen', async ({ url }) => {
          try {
            // Provider connect return (astraphe://connected?provider=..&result=.. or &error=..).
            // The connections page finishes it, but only listens while it's open: on a cold
            // start, or from another screen, open it with the result in the query.
            const connectPath = connectDeepLinkPath(url);
            if (connectPath) {
              if (location.pathname === '/profile/connections') return; // its own listener has it
              void import('@capacitor/browser').then(({ Browser }) => Browser.close()).catch(() => {});
              await goto(connectPath, { replaceState: true });
              return;
            }
            const parsed = new URL(url);
            const target = authLinkTarget(parsed);
            if (!target) return;
            if (parsed.searchParams.get('code')) {
              // PKCE: exchange the code here: supabase-js only reads the URL when it
              // starts, so a link that opens the running app never signed in (the callback
              // said "Link expired", reset sat on "Verifying link…").
              await sessionFromAuthLink(parsed).catch(() => false);
              await goto(target, { replaceState: true });
              return;
            }
            // token_hash / fragment-token links: never applied here. The auth screen shows
            // whose account the link is for before it signs this device in.
            const dest = authLinkForwardPath(parsed, target);
            // Already on that screen: reload it so it reads the new link.
            if (location.pathname === target) location.replace(dest);
            else await goto(dest, { replaceState: true });
          } catch {
            // Malformed URL — ignore
          }
        })
      )
      .then((handle) => { cleanup = () => handle.remove(); })
      .catch(() => { /* Not in Capacitor context */ });

    // Pick up tier changes (trial ended, premium approved) when the user comes back to the app.
    const onVisible = () => {
      if (document.visibilityState === 'visible') void authStore.refreshUser({ minIntervalMs: 5 * 60_000 });
    };
    document.addEventListener('visibilitychange', onVisible);

    return () => {
      document.removeEventListener('visibilitychange', onVisible);
      removeKeyboard();
      removeLinkInterceptor();
      navigator.serviceWorker?.removeEventListener('message', onWorkerMessage);
      offConsent();
      cleanup?.();
    };
  });

  // Apple Health (iOS only, read only): HealthKit has no server API, so the app reads new
  // samples when Apple Health is linked and the app comes to the front (at most hourly).
  const healthKitLinked = $derived(
    !!authStore.user && athleteStore.syncStatus?.integrations?.healthkit?.connected === true
  );
  $effect(() => {
    if (!healthKitLinked) return;
    const run = () => {
      if (document.visibilityState !== 'visible') return;
      import('$lib/integrations/health')
        .then(({ HealthIntegration }) => HealthIntegration.syncIfDue(true))
        .catch(() => {});
    };
    run();
    document.addEventListener('visibilitychange', run);
    return () => document.removeEventListener('visibilitychange', run);
  });

  const profileComplete = $derived(isProfileComplete(athleteStore.profile));

  $effect(() => {
    if (authStore.loading) return;

    // Signed out: everything except /auth/* and /oauth/* requires signin. /oauth/consent
    // handles its own sign-in prompt (preserving ?authorization_id=) rather than being
    // bounced to /auth/signin here, which would drop it.
    const uid = authStore.user?.id ?? null;
    if (uid !== lastUserId) {
      // Sign-out or a different account on this device: forget the previous user's
      // data and register push for the new one.
      // syncUserScope also catches a previous user whose session ended outside the app
      // (revoked, expired, signed out in another tab): their cached data is still stored.
      if (!syncUserScope(uid) && lastUserId !== null) clearUserScopedState();
      consentStore.reset();
      lastUserId = uid;
      pushInitialized = false;
      pushPrimerOpen = false;
    }

    if (!authStore.user) {
      // Keep the page they asked for, so sign-in can bring them back to it.
      if (!isAuthRoute && !isOAuthRoute) {
        goto(signInPathFor($page.url.pathname, $page.url.search), { replaceState: true });
      }
      return;
    }

    // Signed in: ensure profile loads before deciding redirects.
    athleteStore.fetchAll();
    if (athleteStore.loading || !athleteStore.initialLoadDone) return;

    // Register push token once per session — dynamic import keeps Capacitor out of the main bundle
    if (!pushInitialized) {
      pushInitialized = true;
      const forUser = uid;
      import('$lib/services/pushNotifications')
        .then(({ initPushNotifications }) => initPushNotifications())
        .then((result) => {
          // Never the OS prompt on its own: offer the explainer when it hasn't been asked.
          if (forUser === lastUserId && shouldShowPushPrimer(result)) pushPrimerOpen = true;
        })
        .catch(() => {});
    }

    // Consent gate: until the current Terms and permissions are agreed to (and the age is
    // known), the consent screen comes first. Answered once per app open; the server
    // enforces the same on every gated request.
    untrack(() => void consentStore.ensure(uid));
    if (consentStore.status?.blocking?.length && !consentGateExempt && !isAuthFlowRoute && !isOAuthRoute) {
      const here = isAuthRoute || isOnboardingRoute ? '' : $page.url.pathname + $page.url.search;
      goto(here ? `/consent?next=${encodeURIComponent(here)}` : '/consent', { replaceState: true });
      return;
    }

    const complete = profileComplete;
    // Only a profile that loaded can say the account isn't set up. When the profile request
    // failed (prod: a sign-in whose first requests went out without a token got 401s), the
    // profile is empty, and that used to send set-up accounts to onboarding.
    const needsOnboarding = athleteStore.profile != null && !complete;

    // Signed in but on an auth route: onboarding until profile is complete, then home.
    // Exempt callback/reset-password so email deep-link flows can complete.
    if (isAuthRoute && !isAuthFlowRoute) {
      const back = safeRedirectPath($page.url.searchParams.get('redirect'), $page.url.origin);
      goto(needsOnboarding ? '/onboarding' : back, { replaceState: true });
      return;
    }

    // Onboarding is optional; if the profile is complete, leave the onboarding screen.
    if (complete && isOnboardingRoute) {
      goto('/dashboard', { replaceState: true });
      return;
    }
  });
</script>

<svelte:window bind:innerWidth onkeydown={onGlobalKey} />

<!-- Keyboard / screen-reader users jump past the navigation to the page content. -->
<a
  href="#main-content"
  class="sr-only focus:not-sr-only focus:fixed focus:top-3 focus:left-3 focus:z-[100] focus:px-4 focus:py-2 focus:rounded-xl focus:bg-bg3 focus:text-text0 focus:border focus:border-blue"
  onclick={(e) => {
    const target = document.getElementById('main-content');
    if (!target) return;
    e.preventDefault();
    target.focus();
  }}
>Skip to content</a>

<!-- Show loading state briefly while checking auth -->
{#if authStore.loading}
  <div class="h-full flex items-center justify-center bg-bg0 text-text2 font-mono text-xs">
    Astraphe AI
  </div>
{:else if isNoShellRoute}
  <div bind:this={scroller} id="main-content" tabindex="-1" class="h-full bg-bg0 text-text0 font-sans overflow-y-auto outline-none">
    {@render props.children()}
  </div>
{:else}
  <div class="flex h-full overflow-hidden bg-bg0 text-text0 font-sans">
    {#if wide}
      <WideNav currentPath={$page.url.pathname} hasWorkoutParam={$page.url.searchParams.has('workout_id')} />
      <CommandPalette left={viewport.railCollapsed ? 92 : 264} />
    {/if}

    <div class="flex-1 flex flex-col overflow-hidden relative bg-bg0">
      {#if !wide && !hidePageHeader}
      <!-- Mobile Header: serif page title + avatar (Me) -->
      <!--
        The eyebrow carries the Garmin attribution beside the title (Garmin brand guidelines), so
        it takes its own full-width line and wraps rather than truncates or pushes the controls.
        Garmin is only ever appended to an eyebrow the page already has: it never adds a line of its
        own. Pages without an eyebrow put it in their card titles instead (GarminSuffix).
      -->
      <div class="px-5 pt-4 {mobileSubtabs ? 'pb-3' : 'pb-2'} flex flex-wrap gap-x-3 gap-y-1 {pageHeader.dateMax ? 'items-center' : 'items-end'} justify-between shrink-0">
        {#if mobileEyebrow}
          <span class="w-full font-mono text-[11px] text-text2 break-words" data-testid="page-eyebrow">{mobileEyebrow}{#if garminHeader.active}{' · '}<GarminAttribution device={garminHeader.device} />{/if}</span>
        {/if}
        <div class="flex-1 basis-0 min-w-0">
          <h1 class="font-display text-[36px] leading-none text-text0">{pageHeader.title || headerTitle}</h1>
        </div>
        {@render headerControls(false)}
        <!-- The design only shows the profile avatar on Today. -->
        {#if $page.url.pathname === '/dashboard'}
          <button
            type="button"
            class="w-11 h-11 rounded-full bg-blue-dim border border-blue/30 flex items-center justify-center text-sm font-semibold text-blue cursor-pointer"
            onclick={() => navTo('/profile')}
            aria-label="Your profile"
          >
            {avatarInitials}
          </button>
        {/if}
      </div>

      <!-- Sub-tabs for grouped tabs (Training: Log/Zones · Body: Recovery/Sleep/Strain) -->
      {#if mobileSubtabs}
        <nav
          aria-label="{headerTitle} views"
          class="mx-4 mb-1 grid gap-1 p-1 rounded-[14px] bg-bg2 border border-border shrink-0"
          style="grid-template-columns: repeat({mobileSubtabs.length}, minmax(0, 1fr));"
        >
          {#each mobileSubtabs as t (t.id)}
            <button
              type="button"
              class="h-9 rounded-[10px] text-[13px] font-medium border-none cursor-pointer transition-colors duration-200
              {$page.url.pathname === t.id ? 'bg-bg3 text-text0' : 'bg-transparent text-text2'}"
              onclick={(e) => {
                if (t.id === '/training') {
                  onTrainingTabClick(e);
                  if (!e.defaultPrevented && $page.url.pathname !== '/training') {
                    navTo('/training');
                  }
                } else {
                  navTo(t.id);
                }
              }}
              aria-current={$page.url.pathname === t.id ? 'page' : undefined}
            >
              {t.label}
            </button>
          {/each}
        </nav>
      {/if}
    {/if}

    {#if wide && showWideHeader}
      <!-- Wide header (design: 44 px serif title, 12 px mono eyebrow, controls on the right) -->
      <header class="relative z-20 px-10 pt-8 pb-6 flex justify-between items-end gap-6 shrink-0">
        <div class="flex flex-col gap-2 min-w-0">
          {#if wideEyebrow}
            <span class="font-mono text-[12px] text-text2 break-words" data-testid="page-eyebrow">{wideEyebrow}{#if garminHeader.active}{' · '}<GarminAttribution device={garminHeader.device} />{/if}</span>
          {/if}
          <h1 class="m-0 font-display font-normal text-[44px] leading-none text-text0 truncate">{pageHeader.wideTitle || pageHeader.title || headerTitle}</h1>
        </div>
        {@render headerControls(true)}
      </header>
    {/if}

    <div
      bind:this={scroller}
      id="main-content"
      tabindex="-1"
      class="flex-1 flex flex-col relative min-h-0 outline-none {$page.url.pathname === '/chat'
        ? 'overflow-hidden p-0'
        : wide
          ? showWideHeader
            ? 'overflow-y-auto px-10 pb-8 pt-0'
            : 'overflow-y-auto px-10 py-8'
          : hasMobileTightContentTop || hidePageHeader
            ? 'overflow-y-auto px-4 pb-3 pt-0'
            : 'overflow-y-auto p-3 px-4'}"
    >
      {#if wide && $page.url.pathname.startsWith('/profile')}
        <!-- Settings forms read best at a phone-like width rather than stretched across the
             screen; Notifications is a two-column layout (design: ~1040 px). -->
        <div class="w-full mx-auto {$page.url.pathname === '/profile/notifications' ? 'max-w-[1080px]' : 'max-w-[720px]'}">{@render props.children()}</div>
      {:else}
        {@render props.children()}
      {/if}
    </div>

      {#if !wide}
        <BottomNav currentPath={$page.url.pathname} />
      {/if}
    </div>
  </div>
{/if}

{#snippet headerControls(isWide: boolean)}
  {#if pageHeader.dateMax}
    <!-- Day stepper (‹ calendar · label ›) plus a Today shortcut (design: DateBar). -->
    <div class="flex items-center {isWide ? 'gap-2 w-[268px]' : 'gap-2'}">
      <div class="flex items-center border border-border bg-bg2 {isWide ? 'flex-1 h-10 rounded-xl' : 'h-11 rounded-[14px]'}">
        <button type="button" aria-label="Previous day" class="{isWide ? 'w-9 h-10' : 'w-9 h-[42px]'} border-0 bg-transparent text-text1 flex items-center justify-center cursor-pointer" onclick={pageHeader.prev}>
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true"><path d="m15 6-6 6 6 6"></path></svg>
        </button>
        <div class={isWide ? 'flex-1' : 'min-w-[84px]'}>
          <DatePicker bind:value={pageHeader.dateValue} max={pageHeader.dateMax} label={pageHeader.dateLabel} marked={pageHeader.dateMarks} hideChevron ariaLabel="Pick a date" buttonClass="{isWide ? 'h-10 w-full' : 'h-9'} px-1 justify-center gap-1.5 rounded-[10px] bg-transparent border-0 text-[13px] font-medium text-text0" align={isWide ? 'right' : 'center'} />
        </div>
        <button type="button" aria-label="Next day" disabled={!pageHeader.canNext} class="{isWide ? 'w-9 h-10' : 'w-9 h-[42px]'} border-0 bg-transparent flex items-center justify-center {pageHeader.canNext ? 'text-text1 cursor-pointer' : 'text-text2/40 cursor-not-allowed'}" onclick={pageHeader.next}>
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true"><path d="m9 6 6 6-6 6"></path></svg>
        </button>
      </div>
      <button type="button" disabled={!pageHeader.canNext} class="{isWide ? 'h-10 rounded-xl' : 'h-11 rounded-[14px]'} px-3 text-[13px] font-medium {pageHeader.canNext ? 'border-0 bg-blue text-on-accent cursor-pointer' : 'border border-border bg-transparent text-text2/60 cursor-default'}" onclick={pageHeader.today ?? undefined}>Today</button>
    </div>
  {:else if pageHeader.add}
    <button type="button" aria-label={pageHeader.addLabel} class="w-11 h-11 rounded-[14px] border-0 bg-blue text-on-accent flex items-center justify-center cursor-pointer" onclick={pageHeader.add}>
      <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true"><path d="M12 5v14M5 12h14"></path></svg>
    </button>
  {:else if pageHeader.actions.length}
    <div class="flex items-center gap-2">
      {#each pageHeader.actions as action (action.key)}
        <button
          type="button"
          aria-label={action.label}
          data-header-action={action.key}
          class="w-11 h-11 rounded-[14px] border border-border bg-transparent text-text0 flex items-center justify-center cursor-pointer"
          onclick={action.onclick}
        >
          {#if action.icon === 'history'}
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 12a9 9 0 1 0 3-6.7L3 8"></path><path d="M3 3v5h5M12 7v5l3 2"></path></svg>
          {:else}
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true"><path d="M12 5v14M5 12h14"></path></svg>
          {/if}
        </button>
      {/each}
    </div>
  {:else if pageHeader.segments.length}
    <div role="tablist" aria-label="Period" class="flex gap-0.5 p-1 {isWide ? 'h-10 rounded-xl' : 'h-11 rounded-[14px]'} bg-bg2 border border-border">
      {#each pageHeader.segments as seg (seg.value)}
        <button type="button" role="tab" aria-selected={pageHeader.segment === seg.value} class="px-4 border-0 rounded-[10px] text-[13px] font-medium cursor-pointer {pageHeader.segment === seg.value ? 'bg-bg3 text-text0' : 'bg-transparent text-text2'}" onclick={() => pageHeader.onSegment?.(seg.value)}>{seg.label}</button>
      {/each}
    </div>
  {/if}
{/snippet}

<ConfirmHost />
<NoticeHost />
<PushPrimer
  show={pushPrimerOpen && !!authStore.user && !isNoShellRoute}
  busy={pushPrimerBusy}
  onenable={enablePushPrimer}
  ondismiss={dismissPushPrimer}
/>
