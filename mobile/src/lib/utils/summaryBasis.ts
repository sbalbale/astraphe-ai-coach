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
 * The basis of a dashboard-summary response, keeping a basis already known for the same
 * text: stale cached text the app saw fresh earlier (same words) still quotes the row it
 * quoted then.
 */
export function responseBasis(
  analysis: unknown,
  content: string,
  known: { content: string; basis: SummaryBasis } | null | undefined
): SummaryBasis {
  const basis = summaryBasis(analysis);
  if (basis !== undefined) return basis;
  return known && known.content === content ? known.basis : undefined;
}

/**
 * May the summary be shown beside a readiness card showing `cardDate`'s row (null: the card
 * shows no recovery numbers)? Never when the summary may quote numbers the card doesn't
 * show, so a summary of unknown basis is withheld too (the server regenerates it, and the
 * next load names its row).
 */
export function summaryFitsCard(basis: SummaryBasis, cardDate: string | null): boolean {
  if (basis === null) return true;
  if (basis === undefined) return false;
  return basis === cardDate;
}

/** A finite recovery score, as the server picks its row (a real 0 counts; null or '' don't). */
function hasRecoveryScore(v: unknown): boolean {
  if (v === null || v === undefined || (typeof v === 'string' && v.trim() === '')) return false;
  return Number.isFinite(Number(v));
}

/**
 * The summary quotes a row the loaded series doesn't have (with a recovery score): the
 * server has newer data than the app, so the series should be refreshed.
 */
export function seriesLacksBasis(
  basis: SummaryBasis,
  series: Array<{ date?: unknown; recovery_score?: unknown }> | null | undefined
): boolean {
  if (typeof basis !== 'string' || !series) return false;
  return !series.some(
    (r) => typeof r?.date === 'string' && r.date.slice(0, 10) === basis && hasRecoveryScore(r.recovery_score)
  );
}
