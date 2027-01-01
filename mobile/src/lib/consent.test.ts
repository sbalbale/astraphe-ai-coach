import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  EMPTY_CHECKS,
  INELIGIBLE_LOCK_MS,
  checkResponseForConsentSignal,
  clearPendingConsent,
  consentFormProblems,
  consentSignalFromBody,
  isIneligibleLocked,
  kindsFromChecks,
  markIneligible,
  onConsentSignal,
  readPendingConsent,
  savePendingConsent,
  type ConsentChecks
} from './consent';
import { ageBand, ageOn, latestToday } from './utils/profileValidation';
import { apiErrorFrom } from './apiError';
import { fetchWithRetry } from './fetchRetry';
import { LEGAL_URLS } from './legalLinks';

const TODAY = '2026-12-31';
const ALL: ConsentChecks = { termsPrivacy: true, healthData: true, aiProcessing: true, usResident: true, parental: false };

function memoryStorage(): Storage {
  const m = new Map<string, string>();
  return {
    get length() {
      return m.size;
    },
    clear: () => m.clear(),
    getItem: (k) => (m.has(k) ? m.get(k)! : null),
    key: (i) => [...m.keys()][i] ?? null,
    removeItem: (k) => void m.delete(k),
    setItem: (k, v) => void m.set(k, String(v))
  };
}

beforeEach(() => {
  vi.stubGlobal('localStorage', memoryStorage());
});
afterEach(() => {
  vi.unstubAllGlobals();
});

describe('age', () => {
  it('counts whole years, birthday included', () => {
    expect(ageOn('2013-12-31', TODAY)).toBe(13);
    expect(ageOn('2014-01-01', TODAY)).toBe(12);
    expect(ageOn('bad', TODAY)).toBeNull();
  });

  it('uses the latest date anywhere (UTC+14), like the server', () => {
    expect(latestToday(Date.parse('2026-12-31T09:59:00Z'))).toBe('2026-12-31');
    expect(latestToday(Date.parse('2026-12-31T10:00:00Z'))).toBe('2027-01-01');
  });

  it('bands', () => {
    expect(ageBand('2014-01-01', TODAY)).toBe('under_minimum');
    expect(ageBand('2013-12-31', TODAY)).toBe('minor');
    expect(ageBand('2008-12-31', TODAY)).toBe('adult');
    expect(ageBand('2009-01-01', TODAY)).toBe('minor');
    expect(ageBand('2027-01-01', TODAY)).toBeNull();
    expect(ageBand('', TODAY)).toBeNull();
  });
});

describe('consentFormProblems (signup)', () => {
  it('needs a date of birth and every box, none pre-ticked', () => {
    const r = consentFormProblems({ dob: '', checks: { ...EMPTY_CHECKS } }, TODAY);
    expect(r.ineligible).toBe(false);
    expect(Object.keys(r.errors).sort()).toEqual(['aiProcessing', 'dob', 'healthData', 'termsPrivacy', 'usResident']);
  });

  it('passes for an adult with every box', () => {
    const r = consentFormProblems({ dob: '1990-01-01', checks: ALL }, TODAY);
    expect(r.errors).toEqual({});
    expect(r.band).toBe('adult');
  });

  it('under 13 is ineligible with no message naming the age', () => {
    const r = consentFormProblems({ dob: '2015-06-01', checks: ALL }, TODAY);
    expect(r.ineligible).toBe(true);
    expect(r.errors).toEqual({});
  });

  it('13-17 needs the parent or guardian box', () => {
    const r = consentFormProblems({ dob: '2011-01-01', checks: ALL }, TODAY);
    expect(r.band).toBe('minor');
    expect(Object.keys(r.errors)).toEqual(['parental']);
    expect(consentFormProblems({ dob: '2011-01-01', checks: { ...ALL, parental: true } }, TODAY).errors).toEqual({});
  });

  it('rejects a future date', () => {
    expect(consentFormProblems({ dob: '2027-02-01', checks: ALL }, TODAY).errors.dob).toBeTruthy();
  });

  it('re-consent only checks what is still needed', () => {
    const r = consentFormProblems(
      { dob: '', askDob: false, needed: ['terms', 'privacy'], checks: { ...EMPTY_CHECKS, termsPrivacy: true } },
      TODAY
    );
    expect(r.errors).toEqual({});
  });
});

describe('kindsFromChecks', () => {
  it('maps the boxes (Terms box grants terms and privacy)', () => {
    expect(kindsFromChecks(ALL, 'adult')).toEqual(['terms', 'privacy', 'health_data', 'ai_processing', 'us_resident']);
  });

  it('parental consent only for minors', () => {
    expect(kindsFromChecks({ ...ALL, parental: true }, 'adult')).not.toContain('parental_consent');
    expect(kindsFromChecks({ ...ALL, parental: true }, 'minor')).toContain('parental_consent');
  });
});

describe('not-eligible lock', () => {
  it('locks for a day', () => {
    const now = 1_000_000;
    expect(isIneligibleLocked(now)).toBe(false);
    markIneligible(now);
    expect(isIneligibleLocked(now + 1000)).toBe(true);
    expect(isIneligibleLocked(now + INELIGIBLE_LOCK_MS + 1)).toBe(false);
  });
});

describe('pending signup consent', () => {
  it('is read back for the same address only', () => {
    savePendingConsent({ email: 'A@Example.com ', dob: '1990-01-01', kinds: ['terms'] }, 1000);
    expect(readPendingConsent('a@example.com', 2000)?.kinds).toEqual(['terms']);
    expect(readPendingConsent('b@example.com', 2000)).toBeNull();
    expect(readPendingConsent('a@example.com', 1000 + 8 * 24 * 3600 * 1000)).toBeNull();
    clearPendingConsent();
    expect(readPendingConsent('a@example.com', 2000)).toBeNull();
  });
});

describe('server signals', () => {
  it('reads the code from a FastAPI body', () => {
    expect(consentSignalFromBody({ detail: { code: 'consent_required', missing: ['terms'] } })).toBe('consent_required');
    expect(consentSignalFromBody({ detail: { code: 'not_eligible' } })).toBe('not_eligible');
    expect(consentSignalFromBody({ detail: 'Premium membership required' })).toBeNull();
    expect(consentSignalFromBody(null)).toBeNull();
  });

  it('a 403 consent_required through fetchWithRetry notifies listeners', async () => {
    const seen: string[] = [];
    const off = onConsentSignal((s) => seen.push(s));
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(JSON.stringify({ detail: { code: 'consent_required', missing: ['terms'] } }), { status: 403 }))
    );
    const res = await fetchWithRetry('/v1/coach/message', { method: 'POST' });
    // The caller can still read the body.
    expect((await res.json()).detail.code).toBe('consent_required');
    await vi.waitFor(() => expect(seen).toEqual(['consent_required']));
    off();
  });

  it('ignores other 403s', async () => {
    const seen: string[] = [];
    const off = onConsentSignal((s) => seen.push(s));
    await checkResponseForConsentSignal(new Response(JSON.stringify({ detail: 'nope' }), { status: 403 }));
    await checkResponseForConsentSignal(new Response('not json', { status: 403 }));
    expect(seen).toEqual([]);
    off();
  });

  it('apiErrorFrom keeps the code and message of a structured detail', async () => {
    const err = await apiErrorFrom(
      new Response(JSON.stringify({ detail: { code: 'not_eligible', message: "Sorry, you're not eligible to use Astraphe AI." } }), { status: 403 })
    );
    expect(err.code).toBe('not_eligible');
    expect(err.message).toBe("Sorry, you're not eligible to use Astraphe AI.");
  });
});

describe('legal links', () => {
  it('point at astrapheai.com', () => {
    for (const url of Object.values(LEGAL_URLS)) expect(url.startsWith('https://astrapheai.com/')).toBe(true);
  });
});
