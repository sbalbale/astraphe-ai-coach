import { describe, expect, it } from 'vitest';
import { validatePersonalInfo, validateTrainingAnchors } from './profileValidation';

const base = { name: 'Ana', units: 'metric' as const, dob: '', today: '2026-12-07' };

describe('validatePersonalInfo', () => {
  it('accepts a normal profile and empty optional fields', () => {
    expect(validatePersonalInfo({ ...base, heightCm: 172, weightKg: 64.5, dob: '1990-04-02' })).toEqual({});
    expect(validatePersonalInfo({ ...base, heightCm: NaN, weightKg: null })).toEqual({});
  });
  it('requires a name', () => {
    expect(validatePersonalInfo({ ...base, name: '   ' }).name).toBe('Enter your name');
    expect(validatePersonalInfo({ ...base, name: 'x'.repeat(81) }).name).toMatch(/under 80/);
  });
  it('rejects zero, negative and absurd metric values', () => {
    expect(validatePersonalInfo({ ...base, heightCm: 0 }).height).toBeDefined();
    expect(validatePersonalInfo({ ...base, weightKg: -5 }).weight).toBeDefined();
    expect(validatePersonalInfo({ ...base, weightKg: 4535 }).weight).toBeDefined();
  });
  it('checks imperial height and weight', () => {
    const imp = { ...base, units: 'imperial' as const };
    expect(validatePersonalInfo({ ...imp, heightFt: 0, heightIn: 1 }).height).toBeDefined();
    expect(validatePersonalInfo({ ...imp, heightFt: 5, heightIn: 14 }).height).toBe('Inches should be 0 to 11');
    expect(validatePersonalInfo({ ...imp, heightFt: 5, heightIn: 10, weightLb: 150 })).toEqual({});
    expect(validatePersonalInfo({ ...imp, weightLb: -5 }).weight).toBeDefined();
    expect(validatePersonalInfo({ ...imp, heightFt: '', heightIn: '' })).toEqual({});
  });
  it('rejects a birth date in the future', () => {
    expect(validatePersonalInfo({ ...base, dob: '2030-01-01' }).dob).toMatch(/future/);
  });
});

describe('validateTrainingAnchors', () => {
  it('accepts empty and sensible values', () => {
    expect(validateTrainingAnchors({})).toEqual({});
    expect(validateTrainingAnchors({ ftp: 250, lthr: 168, maxHr: 190, restingHr: 48 })).toEqual({});
  });
  it('flags out-of-range values instead of dropping them', () => {
    const e = validateTrainingAnchors({ ftp: -200, maxHr: 999, restingHr: 10, lthr: 300 });
    expect(Object.keys(e).sort()).toEqual(['ftp', 'lthr', 'maxhr', 'restinghr']);
  });
  it('keeps the heart rates in order', () => {
    expect(validateTrainingAnchors({ lthr: 195, maxHr: 190 }).lthr).toBe('Threshold HR should be below max HR');
    expect(validateTrainingAnchors({ restingHr: 110, lthr: 105 }).restinghr).toBe('Resting HR should be below threshold HR');
    expect(validateTrainingAnchors({ restingHr: 119, maxHr: 121 })).toEqual({});
  });
});
