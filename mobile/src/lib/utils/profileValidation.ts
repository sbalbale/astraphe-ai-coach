/**
 * Range checks for the Profile forms (Personal info, Training settings). Each returns a
 * map of field id → message; an empty map means the form can be saved. Empty optional
 * fields are fine (they are left alone on save); a value that is entered must be sensible.
 */
import type { Units } from './units';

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

export type PersonalInfoInput = {
  name: string;
  units: Units;
  /** yyyy-mm-dd or '' */
  dob: string;
  heightCm?: number | string | null;
  heightFt?: number | string | null;
  heightIn?: number | string | null;
  weightKg?: number | string | null;
  weightLb?: number | string | null;
  /** For the date-of-birth check; defaults to today. */
  today?: string;
};

export function validatePersonalInfo(i: PersonalInfoInput): FieldErrors {
  const e: FieldErrors = {};
  const name = (i.name ?? '').trim();
  if (!name) e.name = 'Enter your name';
  else if (name.length > NAME_MAX) e.name = `Keep it under ${NAME_MAX} characters`;

  if (i.dob) {
    const today = i.today ?? new Date().toISOString().slice(0, 10);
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
