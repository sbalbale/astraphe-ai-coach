import { describe, expect, it } from 'vitest';
import { seriesLacksBasis, summaryBasis, summaryFitsCard } from './summaryBasis';

// AST-33, 2027-01-01: the Today card showed Readiness "No data" with Recovery, HRV and Sleep
// "--" (its biometrics series hadn't loaded) while the AI summary below quoted recovery 76,
// HRV 77 and sleep score 40 from the 2027-01-01 row the server had.
describe('summaryBasis', () => {
  it('reads the recovery row a fresh summary quotes', () => {
    expect(summaryBasis({ content: 'x', recovery_date: '2027-01-01' })).toBe('2027-01-01');
    expect(summaryBasis({ content: 'x', fallback: true, recovery_date: null })).toBeNull();
  });

  it('is unknown for stale cached text, an older server, or junk', () => {
    expect(summaryBasis({ content: 'x', stale: true, recovery_date: null })).toBeUndefined();
    expect(summaryBasis({ content: 'x', stale: true, recovery_date: '2027-01-01' })).toBeUndefined();
    expect(summaryBasis({ content: 'x', cached: true })).toBeUndefined();
    expect(summaryBasis({ content: 'x', recovery_date: 'yesterday' })).toBeUndefined();
    expect(summaryBasis(null)).toBeUndefined();
  });
});

describe('summaryFitsCard', () => {
  it('withholds a summary quoting last night when the card has no recovery row (the bug)', () => {
    expect(summaryFitsCard('2027-01-01', null)).toBe(false);
  });

  it('withholds a summary quoting a newer row than the card reads', () => {
    expect(summaryFitsCard('2027-01-01', '2026-12-31')).toBe(false);
  });

  it('shows a summary quoting the row the card reads', () => {
    expect(summaryFitsCard('2027-01-01', '2027-01-01')).toBe(true);
  });

  it('shows a summary that quotes no recovery numbers, whatever the card has', () => {
    expect(summaryFitsCard(null, null)).toBe(true);
    expect(summaryFitsCard(null, '2027-01-01')).toBe(true);
  });

  it('shows a summary of unknown basis only beside a card with recovery numbers', () => {
    expect(summaryFitsCard(undefined, null)).toBe(false);
    expect(summaryFitsCard(undefined, '2027-01-01')).toBe(true);
  });
});

describe('seriesLacksBasis', () => {
  const series = [
    { date: '2026-12-31', recovery_score: 82 },
    { date: '2027-01-01', recovery_score: null, readiness_score: null }
  ];

  it('is true when the summary quotes a row the series lacks (the app is behind the server)', () => {
    expect(seriesLacksBasis('2027-01-01', series)).toBe(true);
    expect(seriesLacksBasis('2027-01-02', series)).toBe(true);
  });

  it('is false when the series has the row, or there is nothing to compare', () => {
    expect(seriesLacksBasis('2026-12-31', series)).toBe(false);
    expect(seriesLacksBasis(null, series)).toBe(false);
    expect(seriesLacksBasis(undefined, series)).toBe(false);
    // No series at all: still loading or failed, which the card shows on its own.
    expect(seriesLacksBasis('2027-01-01', null)).toBe(false);
  });
});
