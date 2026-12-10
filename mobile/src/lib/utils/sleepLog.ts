/**
 * Log sleep: turn "Night of" (the evening the night started) plus bedtime and wake clock times
 * into real instants. A bedtime before noon is after midnight, so it falls on the calendar day
 * after "Night of" (Night of Sun 6 Dec, bed 00:30 → Mon 7 Dec 00:30). The wake time is the next
 * time that clock reading comes round after bedtime.
 */
export const AFTER_MIDNIGHT_BEFORE_HOUR = 12;

export function sleepTimes(
  nightOf: string,
  bedtime: string,
  wakeTime: string
): { bedtimeDt: Date; wakeupDt: Date; durationMin: number } | null {
  const [by, bm, bd] = nightOf.split('-').map(Number);
  const [bh, bmin] = bedtime.split(':').map(Number);
  const [wh, wmin] = wakeTime.split(':').map(Number);
  if (![by, bm, bd, bh, bmin, wh, wmin].every(Number.isFinite)) return null;

  const bedDay = bh < AFTER_MIDNIGHT_BEFORE_HOUR ? bd + 1 : bd;
  const bedtimeDt = new Date(by, bm - 1, bedDay, bh, bmin, 0, 0);
  const sameDay = wh > bh || (wh === bh && wmin > bmin);
  const wakeupDt = new Date(by, bm - 1, sameDay ? bedDay : bedDay + 1, wh, wmin, 0, 0);
  const durationMin = Math.round((wakeupDt.getTime() - bedtimeDt.getTime()) / 60000);
  return { bedtimeDt, wakeupDt, durationMin };
}

/** Local calendar day (YYYY-MM-DD) of a date. */
export function localDayOf(d: Date): string {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}
