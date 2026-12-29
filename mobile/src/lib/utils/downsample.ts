/**
 * Chart downsampling: min/max per x bucket.
 *
 * A 3-hour ride at 1 Hz is ~10,800 samples per stream, but a phone chart is ~350 px wide,
 * so drawing every sample puts tens of thousands of curve segments in the DOM for no visible
 * gain. Keeping each bucket's lowest and highest sample (in x order) draws the same envelope:
 * spikes and dips survive, and so do the series' global min and max.
 *
 * The functions return *indices* into the source arrays, so callers keep their full-resolution
 * data for lookups (hover, range statistics) and only the drawn path uses the subset.
 */

export type SeriesLike = ArrayLike<number | null | undefined>;

function isDefined(v: number | null | undefined): v is number {
  return v != null && Number.isFinite(v);
}

/** Every index 0..n-1. */
function allIndices(n: number): number[] {
  const out = new Array<number>(n);
  for (let i = 0; i < n; i++) out[i] = i;
  return out;
}

/**
 * Indices of the samples to draw, about `targetPoints` of them.
 *
 * - `x` must be non-decreasing (stream time); buckets are equal spans of x, not of index, so a
 *   pause in recording doesn't squeeze the rest of the ride into fewer buckets.
 * - Each bucket keeps, per series, its min and its max defined sample.
 * - Gaps (null / non-finite runs) at least one bucket wide keep their edges: the last defined
 *   sample before, the first and last undefined sample, and the first defined sample after, so
 *   `d3.line().defined()` breaks the line exactly where the full-resolution line breaks.
 *   Narrower gaps would be sub-pixel holes and are drawn through. Such gaps can add up to four
 *   samples each on top of the budget, and only where the data really has visible holes.
 * - The first and last index are always kept.
 * - `ys` holds one or more series indexed like `x`; several series give the union of their
 *   picks, so they share the same x samples. An empty list keeps only the endpoints (both
 *   of them, or the lone sample).
 * - When the input already has `targetPoints` samples or fewer, every index is returned. A
 *   `targetPoints` that is not a number (NaN) also returns every index: drawing everything is
 *   slow but never wrong. Below 4 it counts as 4.
 * - There is always at least one bucket, so the result can exceed a tiny target: up to
 *   `2 + 2 * ys.length` samples (plus gap edges) however small `targetPoints` is.
 *
 * The result is strictly increasing.
 */
export function minMaxDownsampleIndices(
  x: ArrayLike<number>,
  ys: SeriesLike[],
  targetPoints: number
): number[] {
  const n = x.length;
  if (n === 0) return [];
  if (ys.length === 0) return n === 1 ? [0] : [0, n - 1];
  if (Number.isNaN(targetPoints)) return allIndices(n);
  const target = Math.max(4, Math.floor(targetPoints));
  if (n <= target) return allIndices(n);

  // Each bucket emits up to two points per series (min and max); first and last are extra.
  const bucketCount = Math.max(1, Math.floor((target - 2) / (2 * ys.length)));
  const x0 = x[0];
  const span = x[n - 1] - x0;
  const byX = Number.isFinite(span) && span > 0;
  const bucketOf = (i: number): number =>
    byX ? Math.floor(((x[i] - x0) / span) * bucketCount) : Math.floor((i / (n - 1)) * bucketCount);
  /** Width of the hole a gap leaves between defined samples `a` and `b` (a may be -1, b may be n). */
  const holeWide = (a: number, b: number): boolean => {
    const from = a < 0 ? 0 : a;
    const to = b >= n ? n - 1 : b;
    return byX ? x[to] - x[from] >= span / bucketCount : to - from >= (n - 1) / bucketCount;
  };

  const picks: number[] = [0, n - 1];

  for (const y of ys) {
    // Bucket min / max.
    let bucket = 0;
    let lo = -1;
    let hi = -1;
    for (let i = 1; i < n - 1; i++) {
      let b = bucketOf(i);
      // Non-finite or out-of-order x stays in the current bucket, keeping buckets contiguous.
      if (!Number.isFinite(b) || b < bucket) b = bucket;
      if (b >= bucketCount) b = bucketCount - 1;
      if (b !== bucket) {
        if (lo >= 0) picks.push(lo, hi);
        lo = hi = -1;
        bucket = b;
      }
      const v = y[i];
      if (!isDefined(v)) continue;
      if (lo < 0 || v < (y[lo] as number)) lo = i;
      if (hi < 0 || v > (y[hi] as number)) hi = i;
    }
    if (lo >= 0) picks.push(lo, hi);

    // Visible gaps: keep both edges.
    let lastDefined = -1;
    let runStart = -1;
    for (let i = 0; i <= n; i++) {
      const defined = i < n && isDefined(y[i]);
      if (i < n && !defined) {
        if (runStart < 0) runStart = i;
        continue;
      }
      if (runStart >= 0) {
        if (holeWide(lastDefined, i)) {
          if (lastDefined >= 0) picks.push(lastDefined);
          picks.push(runStart, i - 1);
          if (i < n) picks.push(i);
        }
        runStart = -1;
      }
      lastDefined = i;
    }
  }

  picks.sort((a, b) => a - b);
  const out: number[] = [];
  for (const i of picks) {
    if (out.length === 0 || i !== out[out.length - 1]) out.push(i);
  }
  return out;
}

/** Width step that drawn-sample sets are keyed on, so 1-px layout jitter doesn't redo them. */
export const DOWNSAMPLE_WIDTH_STEP_PX = 32;

/**
 * Sample budget for a plot `widthPx` wide: about two samples per pixel, from the width
 * rounded up to {@link DOWNSAMPLE_WIDTH_STEP_PX}.
 */
export function downsampleTargetForWidth(widthPx: number): number {
  if (!Number.isFinite(widthPx) || widthPx <= 0) return DOWNSAMPLE_WIDTH_STEP_PX * 2;
  const w = Math.max(DOWNSAMPLE_WIDTH_STEP_PX, Math.ceil(widthPx / DOWNSAMPLE_WIDTH_STEP_PX) * DOWNSAMPLE_WIDTH_STEP_PX);
  return w * 2;
}
