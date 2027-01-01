/**
 * Trust assessment for the OAuth consent screen (/oauth/consent).
 *
 * Dynamic client registration is on in production, so anyone can register an OAuth
 * client with any name ("Astraphe AI Coach", "Claude") and any redirect URI. GoTrue's
 * authorization details only give us `client: { id, name }` and `redirect_uri`, so the
 * name proves nothing. What matters is where the authorization code is sent: GoTrue
 * only redirects to a URI the client registered, and the client uses PKCE, so a code
 * sent to https://claude.ai/... is only useful to claude.ai, whoever registered it.
 *
 * A client counts as verified if its client_id or its exact redirect URI is on the
 * allow-list (built-in defaults plus VITE_VERIFIED_OAUTH_CLIENTS). Everything else is
 * shown as unverified and needs an extra explicit step before approval.
 */

/** Redirect URIs of clients we know. Exact match (after URL normalization). */
export const DEFAULT_VERIFIED_REDIRECT_URIS: readonly string[] = [
  // claude.ai / Claude Desktop connectors (docs/MCP_SERVER.md).
  'https://claude.ai/api/mcp/auth_callback',
];

export type VerifiedClientList = {
  clientIds: ReadonlySet<string>;
  redirectUris: ReadonlySet<string>;
};

/** Normalized form for comparing redirect URIs, or null if it isn't an absolute URL. */
function normalizeUrl(raw: string): string | null {
  try {
    const url = new URL(raw);
    return url.toString();
  } catch {
    return null;
  }
}

/**
 * Build the allow-list from a comma/whitespace-separated config string. Entries that
 * start with a URL scheme are redirect URIs (only https ones are kept); anything else is a
 * client_id.
 */
export function parseVerifiedClients(
  config: string | undefined,
  defaults: readonly string[] = DEFAULT_VERIFIED_REDIRECT_URIS
): VerifiedClientList {
  const clientIds = new Set<string>();
  const redirectUris = new Set<string>();
  const entries = [...defaults, ...(config ?? '').split(/[\s,]+/)];
  for (const entry of entries) {
    const value = entry.trim();
    if (!value) continue;
    if (/^[a-z][a-z0-9+.-]*:/i.test(value)) {
      const normalized = normalizeUrl(value);
      // Only plain https redirect URIs (no userinfo) can be allow-listed: anything else is
      // too easy to spoof.
      if (normalized && normalized.startsWith('https://') && !/^https:\/\/[^/]*@/.test(normalized)) {
        redirectUris.add(normalized);
      }
      continue;
    }
    clientIds.add(value);
  }
  return { clientIds, redirectUris };
}

export type ClientTrust = {
  /** On the allow-list (and not plain http): no extra warning or confirmation needed. */
  verified: boolean;
  /** Unverified and its name claims to be Astraphe AI: show the strongest warning. */
  impersonatesAstraphe: boolean;
  /**
   * What the user should check: the host (hostname[:port]) for http(s) redirects, or the
   * URI without query/fragment for native-app custom schemes (RFC 8252, e.g.
   * "com.example.app:/callback"). '' if malformed.
   */
  redirectHost: string;
  /** The redirect URI couldn't be parsed or uses a dangerous scheme. Approval should not be offered. */
  malformedRedirect: boolean;
  /** The code would travel over plain http to a non-loopback host. */
  insecureRedirect: boolean;
  /** The user must tick "I trust <redirectHost>" before Allow is enabled. */
  requiresConfirmation: boolean;
};

const LOOPBACK_HOST_RE = /^(localhost|127(\.\d{1,3}){3}|\[::1\])$/;
/** Schemes that can't be a legitimate OAuth redirect target. */
const DANGEROUS_SCHEMES = new Set([
  'javascript:',
  'data:',
  'vbscript:',
  'file:',
  'blob:',
  'about:',
  'filesystem:',
  // Android intent URLs route via the #Intent;package=... fragment, which we don't display.
  'intent:',
]);

/** Whether a URL uses a scheme that must never be navigated to from the consent page. */
export function isDangerousRedirect(url: URL): boolean {
  return DANGEROUS_SCHEMES.has(url.protocol);
}

// Common lookalikes for the letters of "astraphe" (Cyrillic/Greek homoglyphs, leetspeak).
const CONFUSABLES: Record<string, string> = {
  а: 'a', α: 'a', '4': 'a', '@': 'a',
  ѕ: 's', '5': 's', $: 's',
  т: 't', τ: 't', '7': 't',
  г: 'r',
  р: 'p', ρ: 'p',
  һ: 'h', н: 'h', η: 'h', հ: 'h',
  е: 'e', ε: 'e', '3': 'e',
};

/** Whether a self-chosen client name claims to be Astraphe AI, allowing for simple disguises. */
export function nameClaimsAstraphe(name: string | null | undefined): boolean {
  if (!name) return false;
  // NFKD (not NFKC) splits accented letters into base letter + combining mark, so "Ástraphé"
  // folds to "astraphe" once the marks are dropped below; it also folds full-width letters.
  const folded = [...name.normalize('NFKD').toLowerCase()]
    .map((ch) => CONFUSABLES[ch] ?? ch)
    .filter((ch) => /[a-z]/.test(ch)) // drops spaces, punctuation, combining marks, zero-width characters
    .join('');
  return folded.includes('astraphe');
}

/**
 * Whether the URL the consent API sent us back to matches the declared redirect URI
 * (same scheme, host and path; the query carries the code). Compares more than origin,
 * which is "null" for every custom scheme. Never true for a dangerous scheme (javascript:,
 * data:, ...), so the caller never navigates to one.
 */
export function isSameRedirectTarget(declared: string | null | undefined, actual: string): boolean {
  try {
    if (!declared) return false;
    const a = new URL(declared);
    const b = new URL(actual);
    if (isDangerousRedirect(a) || isDangerousRedirect(b)) return false;
    return (
      a.protocol === b.protocol &&
      a.username === b.username &&
      a.password === b.password &&
      a.host === b.host &&
      a.pathname === b.pathname
    );
  } catch {
    return false;
  }
}

export function assessClientTrust(
  client: { id?: string | null; name?: string | null } | null | undefined,
  redirectUri: string | null | undefined,
  verifiedList: VerifiedClientList
): ClientTrust {
  let parsed: URL | null = null;
  try {
    parsed = redirectUri ? new URL(redirectUri) : null;
  } catch {
    parsed = null;
  }
  const malformedRedirect = !parsed || DANGEROUS_SCHEMES.has(parsed.protocol);
  const isWeb = !!parsed && (parsed.protocol === 'https:' || parsed.protocol === 'http:');
  let redirectHost = '';
  if (parsed && !malformedRedirect) {
    redirectHost = isWeb ? parsed.host : `${parsed.protocol}${parsed.host ? '//' + parsed.host : ''}${parsed.pathname}`;
  }
  const insecureRedirect = !!parsed && parsed.protocol === 'http:' && !LOOPBACK_HOST_RE.test(parsed.hostname);

  const idVerified = !!client?.id && verifiedList.clientIds.has(client.id);
  const uriVerified = !malformedRedirect && verifiedList.redirectUris.has(parsed!.toString());
  // A plain-http redirect is never "verified", even for an allow-listed client_id.
  const verified = !malformedRedirect && !insecureRedirect && (idVerified || uriVerified);

  const impersonatesAstraphe = !verified && nameClaimsAstraphe(client?.name);

  return {
    verified,
    impersonatesAstraphe,
    redirectHost,
    malformedRedirect,
    insecureRedirect,
    requiresConfirmation: !verified,
  };
}
