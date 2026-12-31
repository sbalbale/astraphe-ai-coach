import { describe, expect, it } from 'vitest';
import {
  localToday,
  personalInfoPatch,
  profileErrorDetail,
  roundBody,
  trainingSettingsPatch,
  validatePersonalInfo,
  validateTrainingAnchors,
  type PersonalInfoForm,
  type TrainingSettingsForm
} from './profileValidation';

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

describe('required fields', () => {
  it("says a required field can't be emptied", () => {
    const e = validatePersonalInfo({ ...base, weightKg: NaN, heightCm: null, gender: '', required: { dob: true, gender: true, height: true, weight: true } });
    expect(e).toMatchObject({ dob: "Can't be empty", gender: "Can't be empty", height: "Can't be empty", weight: "Can't be empty" });
    const imp = validatePersonalInfo({ ...base, units: 'imperial', heightFt: '', weightLb: NaN, required: { height: true, weight: true } });
    expect(imp).toMatchObject({ height: "Can't be empty", weight: "Can't be empty" });
  });
  it('skips the name when there is no name field', () => {
    expect(validatePersonalInfo({ units: 'metric', dob: '1990-01-01', today: '2026-12-07' })).toEqual({});
  });
  it('formats today in local time', () => {
    expect(localToday(new Date(2026, 0, 5, 23, 30))).toBe('2026-01-05');
  });
});

describe('profileErrorDetail', () => {
  it('turns a pydantic list into field messages', () => {
    expect(
      profileErrorDetail([
        { loc: ['body', 'max_hr'], type: 'less_than_equal', ctx: { le: 250 }, msg: 'x' },
        { loc: ['body', 'date_of_birth'], type: 'date_from_datetime_parsing', msg: 'x' }
      ])
    ).toBe('Max HR should be 250 or less. Date of birth isn\'t a valid date.');
    expect(profileErrorDetail([{ loc: ['body', 'gender'], type: 'weird', msg: 'x' }])).toBe('Check gender.');
  });
  it('keeps a readable sentence and drops unhelpful ones', () => {
    expect(profileErrorDetail("gender must be 'male' or 'female'")).toBe("gender must be 'male' or 'female'");
    expect(profileErrorDetail('Internal error')).toBeUndefined();
    expect(profileErrorDetail(undefined)).toBeUndefined();
  });
});

describe('personalInfoPatch', () => {
  const before: PersonalInfoForm = {
    name: 'Sean', dob: '1990-01-01', gender: 'male', units: 'imperial',
    weightKg: 84.0, heightCm: 185.4, weightLb: 185, heightFt: 6, heightIn: 1
  };
  it('sends only what changed (a name change records no weigh-in)', () => {
    expect(personalInfoPatch(before, { ...before, name: 'Sean S' })).toEqual({ display_name: 'Sean S' });
    expect(personalInfoPatch(before, { ...before })).toEqual({});
  });
  it('sends weight and height without float noise', () => {
    const out = personalInfoPatch(before, { ...before, weightLb: 150, heightIn: 2 });
    expect(out).toEqual({ weight_kg: 68.04, height_cm: 188 });
  });
  it('compares metric values directly', () => {
    const m: PersonalInfoForm = { ...before, units: 'metric', weightKg: 80, heightCm: 180 };
    expect(personalInfoPatch(m, { ...m, weightKg: 80.1 })).toEqual({ weight_kg: 80.1 });
    expect(personalInfoPatch(m, { ...m, heightCm: 181.26 })).toEqual({ height_cm: 181.3 });
  });
  it('sends a cleared gender as null', () => {
    expect(personalInfoPatch(before, { ...before, gender: '' })).toEqual({ gender: null });
  });
});

describe('roundBody', () => {
  it('rounds to the column precision', () => {
    expect(roundBody(68.03885550000001, 172.72000000000003)).toEqual({ weight_kg: 68.04, height_cm: 172.7 });
  });
});

describe('trainingSettingsPatch', () => {
  const before: TrainingSettingsForm = {
    sport: 'run', units: 'metric', timeFormat: '24h', hrZoneMethod: 'lthr',
    maxHR: 190, thresholdHR: 170, ftp: 280, pace: '4:30', restingHR: 48, restingMeasured: true
  };
  it('sends nothing when nothing changed', () => {
    expect(trainingSettingsPatch(before, { ...before })).toEqual({});
  });
  it('sends only the changed fields', () => {
    expect(trainingSettingsPatch(before, { ...before, sport: 'bike', ftp: 300 })).toEqual({ sport_focus: ['bike'], ftp_watts: 300 });
  });
  it('sends null for an emptied anchor', () => {
    expect(trainingSettingsPatch(before, { ...before, ftp: null, maxHR: null, thresholdHR: null, pace: ' ' })).toEqual({
      ftp_watts: null, max_hr: null, threshold_hr: null, threshold_pace: null
    });
  });
  it('leaves a measured resting HR alone when emptied, clears an entered one', () => {
    expect(trainingSettingsPatch(before, { ...before, restingHR: null })).toEqual({});
    const manual = { ...before, restingMeasured: false };
    expect(trainingSettingsPatch(manual, { ...manual, restingHR: null })).toEqual({ resting_hr: null });
    expect(trainingSettingsPatch(manual, { ...manual, restingHR: 50 })).toEqual({ resting_hr: 50 });
  });
});

describe('isGender', () => {
  it("accepts the stored values, including 'unspecified' (Prefer not to say)", async () => {
    const { isGender, GENDERS } = await import('./profileValidation');
    expect(GENDERS).toEqual(['male', 'female', 'unspecified']);
    for (const g of GENDERS) expect(isGender(g)).toBe(true);
    for (const g of ['', null, undefined, 'Male', 'other', 1]) expect(isGender(g)).toBe(false);
  });
});
