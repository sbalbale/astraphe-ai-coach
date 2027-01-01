/**
 * Which biometrics row the Today AI summary quotes, and whether it may sit beside the
 * readiness card.
 *
 * The card reads the app's own biometrics series (GET /v1/biometrics); the summary is written
 * server-side from a separate read of the same table. When the series hadn't loaded (a failed
 * or slow request) or was older than the server's data, the card said "No data" while the
 * summary quoted last night's recovery, HRV and sleep (AST-33). The server now names the row
 * its summary quotes (`analysis.recovery_date`), and the summary is shown only beside a card
 * that reads that same row.
 *
 * - a date (yyyy-MM-dd): the summary quotes that day's row.
 * - null: it quotes no recovery numbers (no row, or only a stale one).
 * - undefined: unknown (cached text from an older context, or an older server).
 */
export type SummaryBasis = string | null | undefined;

/** The basis from a dashboard-summary response's `analysis`. */
export function summaryBasis(analysis: unknown): SummaryBasis {
  if (!analysis || typeof analysis !== 'object') return undefined;
  const a = analysis as Record<string, unknown>;
  // Stale cached text was written from an older context: whatever row it quotes, the
  // server can't say.
  if (a.stale === true || !('recovery_date' in a)) return undefined;
  const d = a.recovery_date;
  if (d === null) return null;
  return typeof d === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(d) ? d : undefined;
}

/**
 * May the summary be shown beside a readiness card reading `cardDate`'s row (null: the card
 * has no recovery row, it shows "--")? Never when the summary may quote numbers the card
 * doesn't have.
 */
export function summaryFitsCard(basis: SummaryBasis, cardDate: string | null): boolean {
  if (basis === null) return true;
  // Unknown: it may quote recovery numbers, so only beside a card that has some.
  if (basis === undefined) return cardDate !== null;
  return basis === cardDate;
}

/**
 * The summary quotes a row the loaded series doesn't have (with a recovery score): the
 * server has newer data than the app, so the series should be refreshed.
 */
export function seriesLacksBasis(
  basis: SummaryBasis,
  series: Array<{ date?: unknown; recovery_score?: unknown; readiness_score?: unknown }> | null | undefined
): boolean {
  if (typeof basis !== 'string' || !series) return false;
  return !series.some(
    (r) =>
      typeof r?.date === 'string' &&
      r.date.slice(0, 10) === basis &&
      [r.recovery_score, r.readiness_score].some((v) => typeof v === 'number' && Number.isFinite(v) && v > 0)
  );
}
