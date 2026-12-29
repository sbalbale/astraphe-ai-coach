/**
 * Pure-text markdown helpers (no marked / KaTeX / DOMPurify), split out of coachMarkdown.ts
 * so routes that only need to split text (Plan) don't pull the renderer into their chunk.
 */

/** Cells between pipes (drops optional leading/trailing `|` segment). */
function splitPipeCells(line: string): string[] {
  let s = line.trim();
  if (s.startsWith('|')) s = s.slice(1);
  if (s.endsWith('|')) s = s.slice(0, -1);
  return s.split('|').map((c) => c.trim());
}

export function isGfmDelimiterRow(line: string): boolean {
  const t = line.trim();
  if (!t.includes('|')) return false;
  const cells = splitPipeCells(t);
  return cells.length >= 2 && cells.every((c) => /^:?-{3,}:?$/.test(c));
}

/** Row that can be table header/body cells (GFM pipe), not delimiter lines. */
function isLikelyPipeDataRow(line: string): boolean {
  const t = line.trim();
  if (!t || !t.includes('|')) return false;
  if (isGfmDelimiterRow(t)) return false;
  const cells = splitPipeCells(t);
  return cells.length >= 2;
}

/**
 * Unescape literal `\\n` / `\\r` sequences (common when tool JSON double-encodes newlines).
 */
export function normalizeMarkdownSource(src: string): string {
  return (src ?? '').replace(/\\r\\n/g, '\n').replace(/\\n/g, '\n').replace(/\\r/g, '\r');
}

/**
 * First GFM pipe table | block | delimiter | rows… in markdown; remainder is text outside the table.
 * Used so UI can split “prescription table” vs “coach notes”.
 */
export function extractFirstGfmPipeTable(src: string): { tableMarkdown: string | null; remainder: string } {
  const text = normalizeMarkdownSource(src ?? '');
  const normalized = text.replace(/\r\n/g, '\n');
  const lines = normalized.split('\n');
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    const next = lines[i + 1];
    if (next !== undefined && isLikelyPipeDataRow(line) && isGfmDelimiterRow(next)) {
      const start = i;
      let j = i + 2;
      while (j < lines.length) {
        const L = lines[j];
        if (L.trim() === '') break;
        if (!isLikelyPipeDataRow(L)) break;
        j++;
      }
      const tableLines = lines.slice(start, j);
      const tableMarkdown = tableLines.join('\n').trimEnd();
      const before = lines.slice(0, start).join('\n').trimEnd();
      const after = lines.slice(j).join('\n').trimStart();
      const parts: string[] = [];
      if (before) parts.push(before);
      if (after) parts.push(after);
      const remainder = parts.join('\n\n').trim();
      return {
        tableMarkdown: tableMarkdown || null,
        remainder
      };
    }
    i++;
  }
  return { tableMarkdown: null, remainder: text.trim() };
}
