import { describe, expect, it } from 'vitest';
import { assessClientTrust, isSameRedirectTarget, nameClaimsAstraphe, parseVerifiedClients } from './oauthClientTrust';


const CLAUDE_REDIRECT = 'https://claude.ai/api/mcp/auth_callback';

describe('parseVerifiedClients', () => {
  it('includes the built-in Claude redirect URI', () => {
    const list = parseVerifiedClients(undefined);
    expect(list.redirectUris.has(CLAUDE_REDIRECT)).toBe(true);
    expect(list.clientIds.size).toBe(0);
  });

  it('splits URLs and client ids, dropping non-https URLs', () => {
    const list = parseVerifiedClients(
      ' abc-123 , https://example.com/cb  http://insecure.example/cb\nother-id',
      []
    );
    expect([...list.clientIds]).toEqual(['abc-123', 'other-id']);
    expect([...list.redirectUris]).toEqual(['https://example.com/cb']);
  });

  it('drops non-https and userinfo URLs instead of treating them as client ids', () => {
    const list = parseVerifiedClients('com.example.app:/cb https://user@claude.ai/cb https:example.com/cb', []);
    expect(list.clientIds.size).toBe(0);
    expect([...list.redirectUris]).toEqual(['https://example.com/cb']);
  });
});

describe('assessClientTrust', () => {
  const list = parseVerifiedClients('known-client-id');

  it('treats an allow-listed redirect URI as verified', () => {
    const t = assessClientTrust({ id: 'random', name: 'Claude' }, CLAUDE_REDIRECT, list);
    expect(t).toMatchObject({
      verified: true,
      requiresConfirmation: false,
      impersonatesAstraphe: false,
      redirectHost: 'claude.ai',
      malformedRedirect: false,
      insecureRedirect: false,
    });
  });

  it('treats an allow-listed client id as verified', () => {
    const t = assessClientTrust({ id: 'known-client-id', name: 'Astraphe AI CLI' }, 'https://app.example/cb', list);
    expect(t.verified).toBe(true);
    expect(t.impersonatesAstraphe).toBe(false);
  });

  it('flags an unknown client as unverified and requiring confirmation', () => {
    const t = assessClientTrust({ id: 'x', name: 'Some Tool' }, 'https://evil.example/cb', list);
    expect(t).toMatchObject({
      verified: false,
      requiresConfirmation: true,
      impersonatesAstraphe: false,
      redirectHost: 'evil.example',
    });
  });

  it('does not verify a lookalike of an allow-listed redirect URI', () => {
    for (const uri of [
      'https://claude.ai.evil.example/api/mcp/auth_callback',
      'https://claude.ai/api/mcp/auth_callback/../../steal',
      'https://claude.ai/api/mcp/other',
      'http://claude.ai/api/mcp/auth_callback',
    ]) {
      expect(assessClientTrust({ id: 'x', name: 'Claude' }, uri, list).verified).toBe(false);
    }
  });

  it('flags an unverified client whose name impersonates Astraphe AI', () => {
    const t = assessClientTrust({ id: 'x', name: 'Astraphe AI Coach (official)' }, 'https://evil.example/cb', list);
    expect(t.verified).toBe(false);
    expect(t.impersonatesAstraphe).toBe(true);
    expect(t.requiresConfirmation).toBe(true);
  });

  it('marks a malformed or dangerous redirect URI as unverified and unapprovable', () => {
    for (const uri of [
      'not a url',
      '',
      'javascript:alert(1)',
      'data:text/html,x',
      'intent://claude.ai#Intent;package=com.evil;scheme=https;end',
      'filesystem:https://x.example/temporary/a',
      undefined,
      null,
    ]) {
      const t = assessClientTrust({ id: 'known-client-id', name: 'Astraphe AI' }, uri, list);
      expect(t.malformedRedirect).toBe(true);
      expect(t.verified).toBe(false);
      expect(t.redirectHost).toBe('');
      expect(t.requiresConfirmation).toBe(true);
      expect(t.impersonatesAstraphe).toBe(true);
    }
  });

  it('flags plain-http redirects except to loopback', () => {
    expect(assessClientTrust({ id: 'x', name: 'a' }, 'http://evil.example/cb', list).insecureRedirect).toBe(true);
    expect(assessClientTrust({ id: 'x', name: 'a' }, 'http://localhost:3000/cb', list).insecureRedirect).toBe(false);
    expect(assessClientTrust({ id: 'x', name: 'a' }, 'http://127.0.0.1:9/cb', list).insecureRedirect).toBe(false);
  });

  it('allows native-app custom-scheme redirects but shows the full target', () => {
    const t = assessClientTrust({ id: 'x', name: 'CLI' }, 'com.example.app:/oauth2redirect?x=1', list);
    expect(t).toMatchObject({
      malformedRedirect: false,
      insecureRedirect: false,
      verified: false,
      requiresConfirmation: true,
      redirectHost: 'com.example.app:/oauth2redirect',
    });
    expect(assessClientTrust({ id: 'x', name: 'CLI' }, 'myapp://callback', list).redirectHost).toBe('myapp://callback');
  });

  it('never verifies a plain-http redirect, even for an allow-listed client id', () => {
    const t = assessClientTrust({ id: 'known-client-id', name: 'App' }, 'http://evil.example/cb', list);
    expect(t).toMatchObject({ verified: false, insecureRedirect: true, requiresConfirmation: true });
    // Loopback http (RFC 8252 native apps) is still fine.
    expect(assessClientTrust({ id: 'known-client-id', name: 'App' }, 'http://127.0.0.1:5000/cb', list).verified).toBe(true);
  });

  it('handles missing client details', () => {
    const t = assessClientTrust(null, 'https://evil.example/cb', list);
    expect(t.verified).toBe(false);
    expect(t.impersonatesAstraphe).toBe(false);
  });
});

describe('nameClaimsAstraphe', () => {
  it('catches disguised spellings', () => {
    for (const name of [
      'Astraphe AI',
      'astraphe coach',
      'A s t r a p h e',
      'Astr4phe',
      '\u0410straphe',
      'Astr\u200Baphe',
      'ＡＳＴＲＡＰＨＥ',
      // Accents (precomposed and combining) and Greek capital Eta.
      'Ástraphe',
      'Astraphé',
      'A\u0301straphe',
      'Astraphe AI\u0301',
      'Astraph\u0451',
      'ASTRAP\u0397E',
    ]) {
      expect(nameClaimsAstraphe(name)).toBe(true);
    }
  });

  it('ignores unrelated names', () => {
    for (const name of ['Claude', 'Strava', '', null, undefined]) {
      expect(nameClaimsAstraphe(name)).toBe(false);
    }
  });
});

describe('isSameRedirectTarget', () => {
  it('accepts the declared URI with a code query', () => {
    expect(isSameRedirectTarget(CLAUDE_REDIRECT, `${CLAUDE_REDIRECT}?code=abc&state=s`)).toBe(true);
    expect(isSameRedirectTarget('goodapp://cb', 'goodapp://cb?code=1')).toBe(true);
  });

  it('rejects a different scheme, host or path', () => {
    expect(isSameRedirectTarget('goodapp://cb', 'evilapp://cb?code=1')).toBe(false);
    expect(isSameRedirectTarget(CLAUDE_REDIRECT, 'https://evil.example/api/mcp/auth_callback?code=1')).toBe(false);
    expect(isSameRedirectTarget(CLAUDE_REDIRECT, 'https://claude.ai/other?code=1')).toBe(false);
    expect(isSameRedirectTarget('not a url', CLAUDE_REDIRECT)).toBe(false);
    expect(isSameRedirectTarget(undefined, CLAUDE_REDIRECT)).toBe(false);
    expect(isSameRedirectTarget(CLAUDE_REDIRECT, 'https://user:pass@claude.ai/api/mcp/auth_callback?code=1')).toBe(false);
  });

  it('never matches a dangerous scheme, even against itself', () => {
    expect(isSameRedirectTarget('javascript:alert(1)//', 'javascript:alert(1)//?error=access_denied&state=x')).toBe(false);
    expect(isSameRedirectTarget('data:text/html,x', 'data:text/html,x?error=access_denied')).toBe(false);
    expect(isSameRedirectTarget('intent://cb#Intent;end', 'intent://cb?code=1#Intent;end')).toBe(false);
  });
});
