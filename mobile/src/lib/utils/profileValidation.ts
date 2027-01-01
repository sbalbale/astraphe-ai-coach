/**
 * Range checks for the Profile forms (Personal info, Training settings). Each returns a
 * map of field id → message; an empty map means the form can be saved. Empty optional
 * fields are fine (they are left alone on save); a value that is entered must be sensible.
 */
import { ftInToCm, lbToKg, type Units } from './units';
import { readableDetail } from '../apiError';

export type FieldErrors = Record<string, string>;

/** null / undefined / '' / NaN all mean "not entered". */
function entered(v: unknown): v is number {
  return typeof v === 'number' && Number.isFinite(v);
}

function num(v: unknown): number {
  if (typeof v === 'number') return v;
  if (typeof v === 'string' && v.trim() !== '') return Number(v);
  return NaN;
}

export const NAME_MAX = 80;
export const LIMITS = {
  heightCm: [100, 250],
  heightFt: [3, 8],
  heightIn: [0, 11],
  weightKg: [30, 300],
  weightLb: [66, 660],
  ftp: [50, 600],
  lthr: [100, 220],
  maxHr: [120, 230],
  restingHr: [30, 120]
} as const;

function outOf(v: number, [lo, hi]: readonly [number, number]): boolean {
  return v < lo || v > hi;
}

/** Today as yyyy-mm-dd in the device's time zone (the date pickers' max for a birth date). */
export function localToday(d = new Date()): string {
  const p = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

export const CANT_BE_EMPTY = "Can't be empty";

/** Stored values of athletes.gender (CHECK constraint). 'unspecified' ("Prefer not to say")
 *  uses a neutral heart-rate load constant; the column may also be null (never set). */
export const GENDERS = ['male', 'female', 'unspecified'] as const;
export type Gender = (typeof GENDERS)[number];
export function isGender(v: unknown): v is Gender {
  return typeof v === 'string' && (GENDERS as readonly string[]).includes(v);
}

/**
 * Age rules (the backend has the same in app/models/consent.py): under 13 can't use
 * Astraphe AI, 13-17 needs a parent or guardian's consent. Never show the cutoff to the user.
 */
export const MINIMUM_AGE = 13;
export const ADULT_AGE = 18;
export type AgeBand = 'under_minimum' | 'minor' | 'adult';

/**
 * The latest calendar date anywhere (UTC+14), as the server uses for age checks
 * (app/models/consent.py latest_today), so the app and the server agree on a birthday.
 */
export function latestToday(now: number = Date.now()): string {
  return new Date(now + 14 * 3600 * 1000).toISOString().slice(0, 10);
}

/** Whole years from dob to today (both YYYY-MM-DD), or null when either isn't a date. */
export function ageOn(dob: string, today: string = localToday()): number | null {
  const re = /^(\d{4})-(\d{2})-(\d{2})$/;
  const b = re.exec(dob ?? '');
  const t = re.exec(today ?? '');
  if (!b || !t) return null;
  let years = Number(t[1]) - Number(b[1]);
  if (t[2] + t[3] < b[2] + b[3]) years -= 1;
  return years;
}

/** under_minimum / minor / adult, or null without a usable date of birth. */
export function ageBand(dob: string, today: string = localToday()): AgeBand | null {
  const age = ageOn(dob, today);
  if (age == null || dob > today) return null;
  if (age < MINIMUM_AGE) return 'under_minimum';
  if (age < ADULT_AGE) return 'minor';
  return 'adult';
}


/**
 * Fields the profile needs for its maths (age and sex for heart-rate estimates and TRIMP,
 * height and weight for W/kg and calories). Onboarding asks for all of them; Personal info
 * won't empty one that's set (gender has "Prefer not to say" instead). Optional training
 * anchors (FTP, max HR, threshold HR and pace, resting HR) can be cleared instead: the app
 * then goes back to its estimate or the wearable's value.
 */
export type RequiredProfileFields = Partial<Record<'dob' | 'gender' | 'height' | 'weight', boolean>>;

export type PersonalInfoInput = {
  /** Checked when given (onboarding has no name field). */
  name?: string;
  units: Units;
  /** yyyy-mm-dd or '' */
  dob: string;
  gender?: string;
  heightCm?: number | string | null;
  heightFt?: number | string | null;
  heightIn?: number | string | null;
  weightKg?: number | string | null;
  weightLb?: number | string | null;
  /** Fields that must have a value ("Can't be empty"). */
  required?: RequiredProfileFields;
  /** For the date-of-birth check; defaults to today. */
  today?: string;
};

export function validatePersonalInfo(i: PersonalInfoInput): FieldErrors {
  const e: FieldErrors = {};
  if (i.name !== undefined) {
    const name = (i.name ?? '').trim();
    if (!name) e.name = 'Enter your name';
    else if (name.length > NAME_MAX) e.name = `Keep it under ${NAME_MAX} characters`;
  }

  const req = i.required ?? {};
  if (req.dob && !i.dob) e.dob = CANT_BE_EMPTY;
  if (req.gender && !i.gender) e.gender = CANT_BE_EMPTY;
  if (i.units === 'imperial') {
    if (req.height && !entered(num(i.heightFt))) e.height = CANT_BE_EMPTY;
    if (req.weight && !entered(num(i.weightLb))) e.weight = CANT_BE_EMPTY;
  } else {
    if (req.height && !entered(num(i.heightCm))) e.height = CANT_BE_EMPTY;
    if (req.weight && !entered(num(i.weightKg))) e.weight = CANT_BE_EMPTY;
  }

  if (i.dob) {
    const today = i.today ?? localToday();
    if (!/^\d{4}-\d{2}-\d{2}$/.test(i.dob)) e.dob = 'Use the date picker to set it';
    else if (i.dob > today) e.dob = "Date of birth can't be in the future";
    else if (Number(today.slice(0, 4)) - Number(i.dob.slice(0, 4)) > 110) e.dob = 'Check the year';
  }

  if (i.units === 'imperial') {
    const ft = num(i.heightFt);
    const inch = num(i.heightIn);
    if (entered(ft) || entered(inch)) {
      if (!entered(ft) || outOf(ft, LIMITS.heightFt) || !Number.isInteger(ft)) e.height = 'Height should be 3 to 8 ft';
      else if (entered(inch) && (outOf(inch, LIMITS.heightIn) || inch < 0)) e.height = 'Inches should be 0 to 11';
    }
    const lb = num(i.weightLb);
    if (entered(lb) && outOf(lb, LIMITS.weightLb)) e.weight = 'Weight should be 66 to 660 lb';
  } else {
    const cm = num(i.heightCm);
    if (entered(cm) && outOf(cm, LIMITS.heightCm)) e.height = 'Height should be 100 to 250 cm';
    const kg = num(i.weightKg);
    if (entered(kg) && outOf(kg, LIMITS.weightKg)) e.weight = 'Weight should be 30 to 300 kg';
  }
  return e;
}

export type TrainingAnchorsInput = {
  ftp?: number | string | null;
  lthr?: number | string | null;
  maxHr?: number | string | null;
  restingHr?: number | string | null;
};

export function validateTrainingAnchors(i: TrainingAnchorsInput): FieldErrors {
  const e: FieldErrors = {};
  const ftp = num(i.ftp);
  const lthr = num(i.lthr);
  const maxHr = num(i.maxHr);
  const rest = num(i.restingHr);

  if (entered(ftp) && outOf(ftp, LIMITS.ftp)) e.ftp = 'FTP should be 50 to 600 W';
  if (entered(lthr) && outOf(lthr, LIMITS.lthr)) e.lthr = 'Threshold HR should be 100 to 220 bpm';
  if (entered(maxHr) && outOf(maxHr, LIMITS.maxHr)) e.maxhr = 'Max HR should be 120 to 230 bpm';
  if (entered(rest) && outOf(rest, LIMITS.restingHr)) e.restinghr = 'Resting HR should be 30 to 120 bpm';

  // Only compare values that are each in range, so one field gets one message.
  if (!e.lthr && !e.maxhr && entered(lthr) && entered(maxHr) && lthr >= maxHr) {
    e.lthr = 'Threshold HR should be below max HR';
  }
  if (!e.restinghr && !e.lthr && entered(rest) && entered(lthr) && rest >= lthr) {
    e.restinghr = 'Resting HR should be below threshold HR';
  } else if (!e.restinghr && !e.maxhr && entered(rest) && entered(maxHr) && rest >= maxHr) {
    e.restinghr = 'Resting HR should be below max HR';
  }
  return e;
}

const FIELD_LABELS: Record<string, string> = {
  display_name: 'Name',
  date_of_birth: 'Date of birth',
  gender: 'Gender',
  weight_kg: 'Weight',
  height_cm: 'Height',
  ftp_watts: 'FTP',
  max_hr: 'Max HR',
  resting_hr: 'Resting HR',
  threshold_hr: 'Threshold HR',
  threshold_pace: 'Threshold pace',
  sport_focus: 'Main sport',
  measurement_units: 'Units',
  time_format: 'Time format',
  hr_zone_method: 'Zone method'
};

type PydanticIssue = { loc?: unknown[]; msg?: unknown; type?: unknown; ctx?: Record<string, unknown> };

function issueMessage(i: PydanticIssue): string {
  const field = [...(Array.isArray(i.loc) ? i.loc : [])].reverse().find((x) => typeof x === 'string' && x !== 'body') as string | undefined;
  const label = (field && FIELD_LABELS[field]) || 'One of the values';
  const ctx = i.ctx ?? {};
  switch (i.type) {
    case 'less_than_equal':
    case 'less_than':
      return `${label} should be ${ctx.le ?? ctx.lt} or less`;
    case 'greater_than_equal':
    case 'greater_than':
      return `${label} should be ${ctx.ge ?? ctx.gt} or more`;
    case 'string_too_long':
      return `${label} is too long`;
    case 'date_parsing':
    case 'date_from_datetime_parsing':
    case 'date_type':
      return `${label} isn't a valid date`;
    case 'int_parsing':
    case 'int_from_float':
    case 'float_parsing':
      return `${label} should be a number`;
    default:
      return `Check ${label === 'One of the values' ? 'the values you entered' : label.toLowerCase().replace(/\bhr\b/, 'HR').replace(/\bftp\b/, 'FTP')}`;
  }
}

/**
 * A readable message from a failed profile save's `detail`: the backend's own sentence
 * when it sent one, or one line per field for a 422 validation list (pydantic's
 * `[{loc: ['body', 'weight_kg'], type: 'less_than_equal', ctx: {le: 350}}]` →
 * "Weight should be 350 or less"). undefined when there's nothing useful to show.
 */
export function profileErrorDetail(detail: unknown): string | undefined {
  if (Array.isArray(detail)) {
    const lines = [...new Set(detail.filter((d) => d && typeof d === 'object').map((d) => issueMessage(d as PydanticIssue)))];
    return lines.length ? `${lines.slice(0, 3).join('. ')}.` : undefined;
  }
  return readableDetail(detail);
}

export type PersonalInfoForm = {
  name: string;
  dob: string;
  gender: string;
  units: Units;
  weightKg: number | string | null;
  heightCm: number | string | null;
  weightLb: number | string | null;
  heightFt: number | string | null;
  heightIn: number | string | null;
};

function same(a: unknown, b: unknown): boolean {
  const x = num(a);
  const y = num(b);
  return (!entered(x) && !entered(y)) || x === y;
}

const round = (v: number, places: number) => Math.round(v * 10 ** places) / 10 ** places;

/**
 * The PATCH body for Personal info: only the fields that changed since the form loaded.
 * Weight and height used to be sent on every save (converted back from the rounded
 * imperial values), which recorded a new weigh-in whenever the name changed. Weight is
 * sent to 0.01 kg and height to 0.1 cm (the columns' precision), never with float noise.
 * An emptied required field never gets here (validatePersonalInfo stops it); an emptied
 * gender is sent as null.
 */
export function personalInfoPatch(before: PersonalInfoForm, now: PersonalInfoForm): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  if (now.name.trim() !== before.name.trim()) out.display_name = now.name.trim();
  if (now.dob !== before.dob && now.dob) out.date_of_birth = now.dob;
  if (now.gender !== before.gender) out.gender = now.gender || null;

  const imperial = now.units === 'imperial';
  const weightChanged = imperial ? !same(now.weightLb, before.weightLb) : !same(now.weightKg, before.weightKg);
  const kg = imperial ? lbToKg(num(now.weightLb)) : num(now.weightKg);
  if (weightChanged && entered(kg) && kg > 0) out.weight_kg = round(kg, 2);

  const heightChanged = imperial
    ? !same(now.heightFt, before.heightFt) || !same(now.heightIn, before.heightIn)
    : !same(now.heightCm, before.heightCm);
  const cm = imperial ? (entered(num(now.heightFt)) ? ftInToCm(num(now.heightFt), num(now.heightIn) || 0) : NaN) : num(now.heightCm);
  if (heightChanged && entered(cm) && cm > 0) out.height_cm = round(cm, 1);
  return out;
}

/** Weight and height for the onboarding save, without float noise (68.03885550000001 → 68.04). */
export function roundBody(weightKg: number, heightCm: number): { weight_kg: number; height_cm: number } {
  return { weight_kg: round(weightKg, 2), height_cm: round(heightCm, 1) };
}

export type TrainingSettingsForm = {
  sport: string;
  units: Units;
  timeFormat: string;
  hrZoneMethod: string;
  maxHR: number | string | null;
  thresholdHR: number | string | null;
  ftp: number | string | null;
  pace: string;
  restingHR: number | string | null;
  /** Resting HR follows the wearable (an empty field then just means "measured"). */
  restingMeasured?: boolean;
};

/**
 * The PATCH body for Training settings: only what changed since the form loaded. An
 * emptied anchor is sent as null, so it really clears (it used to say "Saved" and keep the
 * old value): max HR and threshold HR go back to the app's estimate, resting HR to the
 * wearable's measured value, FTP and threshold pace to unset. Unchanged anchors aren't
 * sent, so saving the sport doesn't mark an estimated max HR as entered, or re-score
 * workouts because the units were re-sent.
 */
export function trainingSettingsPatch(before: TrainingSettingsForm, now: TrainingSettingsForm): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  if (now.sport !== before.sport) out.sport_focus = [now.sport.toLowerCase()];
  if (now.units !== before.units) out.measurement_units = now.units;
  if (now.timeFormat !== before.timeFormat) out.time_format = now.timeFormat;
  if (now.hrZoneMethod !== before.hrZoneMethod) out.hr_zone_method = now.hrZoneMethod;

  const anchor = (key: string, a: unknown, b: unknown) => {
    const v = num(b);
    const had = num(a);
    if (entered(v) && v > 0) {
      if (v !== had) out[key] = v;
    } else if (entered(had) && had > 0) {
      out[key] = null;
    }
  };
  anchor('max_hr', before.maxHR, now.maxHR);
  anchor('threshold_hr', before.thresholdHR, now.thresholdHR);
  anchor('ftp_watts', before.ftp, now.ftp);

  const pace = now.pace.trim();
  if (pace !== before.pace.trim()) out.threshold_pace = pace || null;

  // Sending a resting HR marks it as entered, which stops it following the wearable.
  const rest = num(now.restingHR);
  const restBefore = num(before.restingHR);
  if (entered(rest) && rest > 0) {
    if (rest !== restBefore) out.resting_hr = rest;
  } else if (entered(restBefore) && !before.restingMeasured) {
    out.resting_hr = null;
  }
  return out;
}
