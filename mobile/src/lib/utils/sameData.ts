/**
 * Structural equality for JSON-shaped API data (objects, arrays, primitives), with an early
 * exit at the first difference. Used to keep a store field's identity when a refresh brings
 * back exactly what is already there, so every `$derived` reading it doesn't recompute.
 *
 * Workout rows have no `updated_at`, and an edit (title, RPE, recomputed strain) keeps the id
 * and start time, so a length + newest-id fingerprint would miss real changes. Comparing the
 * rows themselves is still cheap: no allocation, ~30 primitive compares per row, and it stops
 * at the first mismatch — far less than re-running the views or re-serialising the cache.
 */
export function sameData(a: unknown, b: unknown, depth = 0): boolean {
  if (Object.is(a, b)) return true;
  if (depth > 32) return false;
  if (typeof a !== 'object' || typeof b !== 'object' || a === null || b === null) return false;
  const aArr = Array.isArray(a);
  if (aArr !== Array.isArray(b)) return false;
  if (aArr) {
    const x = a as unknown[];
    const y = b as unknown[];
    if (x.length !== y.length) return false;
    for (let i = 0; i < x.length; i++) if (!sameData(x[i], y[i], depth + 1)) return false;
    return true;
  }
  // Plain (JSON) objects only: a Date, Map or Set has no own enumerable keys, so two
  // different ones would otherwise compare equal.
  if (!isPlain(a) || !isPlain(b)) return false;
  const x = a as Record<string, unknown>;
  const y = b as Record<string, unknown>;
  let n = 0;
  for (const k in x) {
    if (!Object.prototype.hasOwnProperty.call(x, k)) continue;
    n++;
    if (!Object.prototype.hasOwnProperty.call(y, k) || !sameData(x[k], y[k], depth + 1)) return false;
  }
  for (const k in y) if (Object.prototype.hasOwnProperty.call(y, k)) n--;
  return n === 0;
}

function isPlain(v: object): boolean {
  const proto = Object.getPrototypeOf(v);
  return proto === Object.prototype || proto === null;
}
