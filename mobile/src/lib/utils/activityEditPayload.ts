/**
 * PATCH body for the Edit activity form: only the fields the user changed.
 *
 * The form works in whole minutes, so sending every field back would round a device
 * workout's start time and duration (and so its TSS) by up to ±30 s. Timing fields are
 * only sent when the date, start time or duration changed, and then keep the original
 * seconds wherever the user didn't touch them.
 */

export type EditTiming = {
  /** Form start (local date + HH:MM, seconds zero). */
  startedAt: Date;
  /** Form duration in whole minutes, as seconds. */
  durationSecs: number;
  dateChanged: boolean;
  timeChanged: boolean;
  durationChanged: boolean;
};

export type EditOriginal = {
  started_at?: string | null;
  duration_seconds?: number | null;
};

export type EditField = { key: string; value: unknown; changed: boolean };

export function buildEditPayload(original: EditOriginal, timing: EditTiming, fields: EditField[]): Record<string, unknown> {
  const payload: Record<string, unknown> = {};
  for (const f of fields) {
    if (f.changed) payload[f.key] = f.value === '' ? null : f.value;
  }

  const { dateChanged, timeChanged, durationChanged } = timing;
  if (!dateChanged && !timeChanged && !durationChanged) return payload;

  const origStart = original.started_at ? new Date(original.started_at) : null;
  const origStartOk = origStart != null && !Number.isNaN(origStart.getTime());
  const origSecs = Number(original.duration_seconds);
  const origSecsOk = Number.isFinite(origSecs) && origSecs > 0;

  let start: Date;
  if (!dateChanged && !timeChanged && origStartOk) {
    start = origStart;
  } else if (!timeChanged && origStartOk) {
    // Only the date moved: keep the seconds within the minute.
    start = new Date(timing.startedAt.getTime() + (origStart.getTime() % 60_000 + 60_000) % 60_000);
  } else {
    start = timing.startedAt;
  }
  const secs = !durationChanged && origSecsOk ? origSecs : timing.durationSecs;

  payload.started_at = start.toISOString();
  payload.ended_at = new Date(start.getTime() + secs * 1000).toISOString();
  payload.duration_seconds = secs;
  return payload;
}
