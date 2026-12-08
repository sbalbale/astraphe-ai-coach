/**
 * Listbox typeahead: the option to move to for the typed text. A repeated single letter
 * cycles through the options starting with it ("r", "r" → Run, then Row); a longer string
 * matches from the current option on. -1 when nothing matches.
 */
export function typeaheadIndex(labels: string[], typed: string, current: number): number {
  const q = typed.toLowerCase();
  if (!q || !labels.length) return -1;
  const repeated = q.length > 1 && [...q].every((c) => c === q[0]);
  const needle = repeated ? q[0] : q;
  // A fresh single letter or a repeat looks past the current option; a longer prefix may stay on it.
  const start = needle.length === 1 ? current + 1 : Math.max(current, 0);
  for (let k = 0; k < labels.length; k++) {
    const i = (((start + k) % labels.length) + labels.length) % labels.length;
    if (labels[i].toLowerCase().startsWith(needle)) return i;
  }
  return -1;
}
