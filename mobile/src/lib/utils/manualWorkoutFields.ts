/** Which optional fields the manual activity form shows for a sport, and its title hint. */

const DISTANCE_SPORTS = new Set(['run', 'bike', 'swim', 'row', 'other']);
const POWER_SPORTS = new Set(['run', 'bike', 'row', 'other']);

/** Run, bike, swim, row and other (a hike, a paddle) cover distance; a lift doesn't. */
export function sportHasDistance(sport: string | null | undefined): boolean {
  return DISTANCE_SPORTS.has(String(sport ?? ''));
}

/** Watts from a power meter, an erg or a watch estimate (Garmin run power); other can be anything. */
export function sportHasPower(sport: string | null | undefined): boolean {
  return POWER_SPORTS.has(String(sport ?? ''));
}

const SESSION_NOUN: Record<string, string> = {
  run: 'run',
  bike: 'ride',
  swim: 'swim',
  row: 'row',
  strength: 'strength training',
  mobility: 'mobility session'
};

/** "Morning strength training", "Evening ride": the part of day from the start time ("HH:mm"). */
export function manualTitlePlaceholder(sport: string | null | undefined, startTime: string | null | undefined): string {
  const h = Number(/^(\d{1,2}):/.exec(String(startTime ?? ''))?.[1]);
  const part = !Number.isFinite(h) ? 'Morning' : h < 5 ? 'Night' : h < 12 ? 'Morning' : h < 17 ? 'Afternoon' : h < 21 ? 'Evening' : 'Night';
  return `${part} ${SESSION_NOUN[String(sport ?? '')] ?? 'workout'}`;
}
