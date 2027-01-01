<script lang="ts">
  import { page } from '$app/stores';
  import { authStore } from '$lib/stores/authStore.svelte';
  import { ensureAuthSession } from '$lib/apiAuth';
  import AuthShell from '$lib/components/ui/AuthShell.svelte';
  import BrandMark from '$lib/components/ui/BrandMark.svelte';
  import Button from '$lib/components/ui/Button.svelte';
  import FormAlert from '$lib/components/ui/FormAlert.svelte';
  import Spinner from '$lib/components/ui/Spinner.svelte';
  import UiIcon from '$lib/components/ui/UiIcon.svelte';
  import { assessClientTrust, isSameRedirectTarget, parseVerifiedClients } from '$lib/utils/oauthClientTrust';
  import { supabase } from '$lib/supabase';
  import { loadVerifiedClients, recordApprovedConnection } from '$lib/connectedAiApps';

  /**
   * What an approved client can do. Its token is a user token, limited for connected apps
   * by RLS (supabase/migrations/20261231140000_mcp_data_source_controls.sql): no coach
   * chats, no Strava data, and WHOOP, Garmin and coach memory only after the user turns
   * them on for this app in Profile > Connected AI apps.
   */
  const ACCESS_ROWS = [
    {
      title: 'Read your training data',
      detail:
        'Workouts, routes, plans, training load, zones, your profile and daily health data such as sleep and heart rate.',
    },
    {
      title: 'Only what you choose from WHOOP, Garmin and coach memory',
      detail:
        "Off until you turn it on for this app in Profile > Connected AI apps. Your coach chats and Strava data are never shared.",
    },
  ];

  // Dynamic client registration is on, so the client name is self-chosen. Clients whose
  // client_id or exact redirect URI is on this list skip the extra confirmation; everyone
  // else gets an "Unverified app" warning (see $lib/utils/oauthClientTrust).
  // Built-in/env list first; the admin-curated public.mcp_verified_clients rows are merged
  // in when the request loads.
  let VERIFIED_CLIENTS = $state(parseVerifiedClients(import.meta.env.VITE_VERIFIED_OAUTH_CLIENTS));

  // GoTrue's OAuth Server redirects here (site_url + authorization_url_path from
  // supabase/config.toml's [auth.oauth_server]) with only an opaque authorization_id —
  // not the raw OAuth params. Fetch the actual pending request from GoTrue itself.
  // See docs/MCP_SERVER.md for the full contract (verified against a live local
  // Supabase instance — there is no supabase-js client helper for this yet).
  const SUPABASE_URL = import.meta.env.VITE_SUPABASE_URL;
  const SUPABASE_KEY = import.meta.env.VITE_SUPABASE_KEY || import.meta.env.VITE_SUPABASE_ANON_KEY;

  type AuthorizationDetails = {
    authorization_id: string;
    redirect_uri: string;
    client: { id: string; name: string };
    user: { id: string; email: string };
    scope: string;
  };

  // Opaque id from GoTrue. Validated before it goes into a request path: a crafted
  // value like "../../x" would otherwise send this user's token to another endpoint.
  const AUTHORIZATION_ID_RE = /^[A-Za-z0-9_-]{8,128}$/;
  let authorizationId = $derived.by(() => {
    const raw = $page.url.searchParams.get('authorization_id');
    return raw && AUTHORIZATION_ID_RE.test(raw) ? raw : null;
  });

  /** A fresh, valid access token (the stored one can be expired on this page). */
  async function accessToken(): Promise<string | null> {
    const session = await ensureAuthSession();
    return session?.access_token ?? null;
  }

  let status = $state<'loading' | 'ready' | 'submitting' | 'denied' | 'error' | 'missing_id'>('loading');
  /** Which button was pressed, for the in-progress label. */
  let pending = $state<'approve' | 'deny' | null>(null);
  let errorMsg = $state('');
  let details = $state<AuthorizationDetails | null>(null);
  /** "I trust <host>" checkbox: required before Allow for unverified clients. */
  let trustConfirmed = $state(false);
  let trust = $derived(details ? assessClientTrust(details.client, details.redirect_uri, VERIFIED_CLIENTS) : null);
  /** Self-chosen name, trimmed; blank names fall back to a neutral label. */
  let clientName = $derived(details?.client.name?.trim() || 'An app');
  let canApprove = $derived(
    !!trust && !trust.malformedRedirect && (!trust.requiresConfirmation || trustConfirmed) && status !== 'submitting'
  );

  const SCOPE_DESCRIPTIONS: Record<string, string> = {
    openid: 'confirm who you are',
    profile: 'see your name',
    email: 'see your email address',
  };

  function describeScope(scope: string): string {
    const parts = scope
      .split(' ')
      .filter(Boolean)
      .map((s) => SCOPE_DESCRIPTIONS[s] ?? s);
    return parts.length ? parts.join(', ') : 'access basic account info';
  }

  async function loadAuthorization() {
    if (!authorizationId) {
      status = 'missing_id';
      return;
    }
    if (!authStore.session?.access_token) return; // handled by the {#if} below — waiting on sign-in
    const token = await accessToken();
    if (!token) return;

    try {
      const res = await fetch(`${SUPABASE_URL}/auth/v1/oauth/authorizations/${encodeURIComponent(authorizationId)}`, {
        headers: { apikey: SUPABASE_KEY, Authorization: `Bearer ${token}` },
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.msg || `Request failed (${res.status})`);
      }
      VERIFIED_CLIENTS = await loadVerifiedClients(supabase, import.meta.env.VITE_VERIFIED_OAUTH_CLIENTS);
      details = await res.json();
      status = 'ready';
    } catch (e) {
      errorMsg = e instanceof Error ? e.message : 'Failed to load this request';
      status = 'error';
    }
  }

  async function respond(action: 'approve' | 'deny') {
    if (!authorizationId || status === 'submitting') return;
    if (action === 'approve' && !canApprove) return;
    // Set before any await so a double click can't send two consent POSTs.
    status = 'submitting';
    pending = action;
    const token = await accessToken();
    if (!token) {
      status = 'ready';
      pending = null;
      return;
    }

    try {
      const res = await fetch(
        `${SUPABASE_URL}/auth/v1/oauth/authorizations/${encodeURIComponent(authorizationId)}/consent`,
        {
          method: 'POST',
          headers: { apikey: SUPABASE_KEY, Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
          body: JSON.stringify({ action }),
        }
      );
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(body.msg || `Request failed (${res.status})`);
      }
      // Only follow a redirect to the destination this request declared, and never to a
      // dangerous scheme (isSameRedirectTarget refuses javascript:, data:, ...).
      const redirectOk =
        !!body.redirect_url && !trust?.malformedRedirect && isSameRedirectTarget(details?.redirect_uri, String(body.redirect_url));
      if (!redirectOk) {
        // A denial is already recorded server-side: just confirm it here instead of sending
        // the user anywhere.
        if (action === 'deny') {
          status = 'denied';
          return;
        }
        throw new Error('Unexpected redirect; the connection was not completed.');
      }
      if (action === 'approve' && details) {
        await recordApprovedConnection(supabase, details.user.id, details.client.id, details.redirect_uri);
      }
      window.location.href = new URL(String(body.redirect_url)).toString();
    } catch (e) {
      errorMsg = e instanceof Error ? e.message : 'Failed to submit your decision';
      status = 'error';
    }
  }

  // authStore hydrates asynchronously on app load; wait for it before deciding whether
  // to show the sign-in prompt or fetch the pending request. Same top-level $effect
  // idiom as +layout.svelte's own auth-gating effect. Reads authStore.session directly
  // (not a one-shot latch) so this correctly re-fires if session populates after loading
  // flips false, instead of getting stuck forever on a race between the two.
  $effect(() => {
    if (!authorizationId) {
      status = 'missing_id';
      return;
    }
    if (authStore.loading || !authStore.session) return;
    if (status !== 'loading') return; // already fetched (or failed) — don't refetch
    void loadAuthorization();
  });
</script>

{#if status === 'missing_id'}
  <AuthShell centered>
    <BrandMark size={56} class="mb-8" />
    <h1 class="font-display text-[36px] leading-[1.1] text-text0 mb-4">Connect to Astraphe AI</h1>
    <FormAlert>This link is missing its authorization request. Ask the app you're connecting to try again.</FormAlert>
  </AuthShell>
{:else if authStore.loading || (authStore.session && status === 'loading')}
  <AuthShell centered>
    <Spinner label="Loading" />
    <p class="text-[16px] text-text2 mt-6">{authStore.loading ? 'Checking your session…' : 'Loading request…'}</p>
  </AuthShell>
{:else if !authStore.session}
  <AuthShell brand title="Connect to Astraphe AI" subtitle="Sign in to Astraphe AI to approve this connection.">
    <a
      href={`/auth/signin?redirect=${encodeURIComponent($page.url.pathname + $page.url.search)}`}
      class="inline-flex items-center justify-center w-full h-14 rounded-[18px] bg-blue text-on-accent text-[16px] font-medium no-underline hover:bg-blue/90 transition-colors"
    >
      Sign in
    </a>
  </AuthShell>
{:else if status === 'denied'}
  <AuthShell centered>
    <BrandMark size={56} class="mb-8" />
    <h1 class="font-display text-[36px] leading-[1.1] text-text0 mb-4">Connection denied</h1>
    <FormAlert tone="info">The app was not given access. You can close this page.</FormAlert>
  </AuthShell>
{:else if status === 'error'}
  <AuthShell centered>
    <BrandMark size={56} class="mb-8" />
    <h1 class="font-display text-[36px] leading-[1.1] text-text0 mb-4">Couldn't connect</h1>
    <FormAlert>{errorMsg}</FormAlert>
  </AuthShell>
{:else if details}
  <AuthShell>
    <div class="flex items-center gap-4 mt-12 mb-8" aria-hidden="true">
      <div class="w-14 h-14 rounded-2xl bg-bg3 flex items-center justify-center font-mono text-[14px] text-text1">APP</div>
      <div class="w-10 border-t-2 border-dashed border-border"></div>
      <BrandMark size={56} />
    </div>

    {#if trust && (!trust.verified || trust.insecureRedirect)}
      <!-- One assertive region for every warning, so screen readers read them in order. -->
      <div
        id="consent-warning"
        role="alert"
        class="mb-6 px-4 py-3 border rounded-[14px] text-[14px] leading-relaxed text-text0 {trust.impersonatesAstraphe ||
        trust.malformedRedirect
          ? 'bg-red-dim border-red/60 border-2'
          : 'bg-red-dim border-red/30'}"
      >
        <p class="flex items-center gap-2 font-medium text-[16px] mb-1">
          <UiIcon name="alert" size={18} class="text-red shrink-0" />
          {#if trust.malformedRedirect}
            Invalid request
          {:else if trust.impersonatesAstraphe}
            Warning: this app is not Astraphe AI
          {:else if trust.verified}
            Insecure connection
          {:else}
            Unverified app
          {/if}
        </p>
        {#if trust.malformedRedirect}
          <p>This request has an invalid return address, so it can't be approved.</p>
        {:else if trust.impersonatesAstraphe}
          <p class="break-words">
            This app calls itself “{clientName}”, but it was registered by a third party, not by
            Astraphe AI. Astraphe AI never asks you to approve access for itself. If you didn't start this
            connection from an app you trust, deny it.
          </p>
        {:else if !trust.verified}
          <p>
            Astraphe AI hasn't verified this app. Anyone can register an app with any name, so check the
            address below rather than the name.
          </p>
        {/if}
        {#if trust.insecureRedirect}
          <p class="mt-1">The return address doesn't use HTTPS, so your access could be intercepted.</p>
        {/if}
      </div>
    {/if}

    <h1 class="font-display text-[40px] leading-[1.08] text-text0 mb-3">
      <span class="break-words">{clientName}</span> wants to connect to Astraphe AI
    </h1>
    <p class="text-[16px] text-text2 mb-6">Signed in as {details.user.email}</p>

    <div class="bg-bg2 border border-border rounded-card px-6 py-4 mb-6">
      <p class="font-mono text-[11px] text-text2 mb-1">Access will be sent to</p>
      <p class="font-mono text-[20px] text-text0 break-all">{trust?.redirectHost || 'an invalid address'}</p>
      <p class="text-[14px] text-text2 leading-relaxed mt-1">
        {#if trust?.verified}
          A known app address.
        {:else if trust?.malformedRedirect}
          This request can't be approved.
        {:else}
          This is the site that will get access, whatever the app's name says. Only continue if you
          recognise it and started this connection yourself.
        {/if}
      </p>
    </div>

    <section class="bg-bg2 border border-border rounded-card px-6 py-5">
      <p class="font-mono text-[11px] text-text2 pb-3 border-b border-border">If you allow it, it will be able to</p>
      <ul class="list-none m-0 p-0">
        {#each ACCESS_ROWS as row (row.title)}
          <li class="flex gap-4 py-4 border-b border-border">
            <UiIcon name="check" size={18} class="text-blue shrink-0 mt-1" />
            <div>
              <p class="text-[16px] font-medium text-text0">{row.title}</p>
              <p class="text-[14px] text-text2 leading-relaxed">{row.detail}</p>
            </div>
          </li>
        {/each}
        <li class="flex gap-4 pt-4">
          <UiIcon name="check" size={18} class="text-blue shrink-0 mt-1" />
          <div>
            <p class="text-[16px] font-medium text-text0">Know who you are</p>
            <p class="text-[14px] text-text2 leading-relaxed">It can {describeScope(details.scope)}.</p>
          </div>
        </li>
      </ul>
    </section>

    {#if trust?.requiresConfirmation && !trust.malformedRedirect}
      <label id="consent-confirm" class="flex items-start gap-3 mt-6 text-[16px] text-text0 cursor-pointer">
        <input
          type="checkbox"
          bind:checked={trustConfirmed}
          disabled={status === 'submitting'}
          class="mt-1 w-5 h-5 shrink-0 accent-blue"
        />
        <span>I trust <span class="font-mono break-all">{trust.redirectHost}</span> and want to give it read access to my data</span>
      </label>
    {/if}

    <div class="mt-auto pt-8 flex flex-col gap-3">
      <Button
        onclick={() => respond('approve')}
        disabled={!canApprove}
        describedby={trust?.malformedRedirect
          ? 'consent-warning'
          : trust?.requiresConfirmation && !trustConfirmed
            ? 'consent-confirm'
            : undefined}
      >
        {status === 'submitting' && pending === 'approve' ? 'Connecting…' : 'Allow access'}
      </Button>
      <Button variant="secondary" onclick={() => respond('deny')} disabled={status === 'submitting'}>
        {status === 'submitting' && pending === 'deny' ? 'Denying…' : 'Deny'}
      </Button>
    </div>
  </AuthShell>
{/if}
