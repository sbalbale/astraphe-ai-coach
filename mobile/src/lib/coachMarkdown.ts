import DOMPurify from 'dompurify';
import { Marked } from 'marked';
import markedKatex from 'marked-katex-extension';
import 'katex/dist/katex.min.css';
import { externalLinkTargetAttr } from '$lib/utils/pwa';

/**
 * marked-katex-extension treats inline math as `$ … $` (often with spaces). Tight
 * delimiters like `$CTL - ATL$` fail unless we loosen the inner segment slightly.
 * Does not alter `$$ … $$` display blocks (even indices after split).
 */
export function normalizeTightInlineDollarMath(markdown: string): string {
  const parts = markdown.split('$$');
  for (let i = 0; i < parts.length; i += 2) {
    parts[i] = parts[i].replace(/\$(?!\s)((?:[^$\\]|\\.)+?)(?<!\s)\$/g, (_full, inner: string) => {
      if (!String(inner).trim()) return `$${inner}$`;
      return `$ ${inner} $`;
    });
  }
  return parts.join('$$');
}

function escapeHtmlAttr(value: string) {
  return value.replaceAll('&', '&amp;').replaceAll('"', '&quot;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
}

function escapeHtmlText(value: string) {
  return value.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
}

/** Display-only: straight quotes wrap reliably in narrow chat bubbles. */
export function normalizeTypographyForWrap(text: string): string {
  return text.replace(/[\u201C\u201D]/g, '"').replace(/[\u2018\u2019]/g, "'");
}

const LIST_ITEM_RE = /^\s*[*+-]\s+/;
/** Standalone bold line used as a section title, e.g. **Catch & Rotation (4x50m)** */
const STANDALONE_BOLD_HEADING_RE = /^\s*\*\*.+\*\*\s*$/;

function isListItemLine(line: string): boolean {
  return LIST_ITEM_RE.test(line);
}

function isStandaloneBoldHeading(line: string): boolean {
  return STANDALONE_BOLD_HEADING_RE.test(line.trim());
}

/** A line that GFM would read as a table row ("| a | b |"). */
function isPipeRow(line: string): boolean {
  return /^\s*\|/.test(line);
}

/**
 * Inserts blank lines so CommonMark closes lists before the next block.
 * Fixes models that omit \n\n between the last bullet and a **Section** heading,
 * and between a table and the text right under it (see below).
 */
export function normalizeMarkdownBlockStructure(markdown: string): string {
  const lines = (markdown ?? '').replace(/\r\n/g, '\n').split('\n');
  const out: string[] = [];
  let inFence = false;
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (/^\s*```/.test(line)) inFence = !inFence;
    const prev = out.length ? out[out.length - 1] : '';
    if (!inFence && line.trim() !== '') {
      // GFM keeps any line after a table as another row, so text written right under a
      // table (no blank line) became a row, and a second table after it merged into the
      // first. End the table at the first line that isn't a row.
      if (isPipeRow(prev) && !isPipeRow(line)) out.push('');
      // And give a table its own block when it follows text directly.
      else if (isPipeRow(line) && isGfmDelimiterRow(lines[i + 1] ?? '') && prev.trim() !== '' && !isPipeRow(prev)) out.push('');
    }
    if (isStandaloneBoldHeading(line)) {
      let j = out.length - 1;
      while (j >= 0 && out[j].trim() === '') j--;
      if (j >= 0 && isListItemLine(out[j])) {
        const hasBlankAfterList = out.slice(j + 1).some((l) => l.trim() === '');
        if (!hasBlankAfterList) {
          out.push('');
        }
      }
    }
    out.push(line);
  }
  return out.join('\n');
}

/**
 * marked sometimes pulls a trailing paragraph into the last tbody row when
 * the AI response has no blank line between the table and the footnote text.
 * This detects rows where the first <td> has long text and all other <td>s
 * are empty, removes them from the table, and re-inserts them as <p> tags
 * immediately after the </table>.
 */
function liftTablePostscripts(html: string): string {
  if (typeof document === 'undefined') return html; // SSR guard

  // Inert document: parsing here never runs handlers or fetches resources, unlike a
  // div created from the live `document` (where <img onerror> fires even detached).
  const doc = document.implementation.createHTMLDocument('');
  const tmp = doc.createElement('div');
  tmp.innerHTML = html;

  for (const table of Array.from(tmp.querySelectorAll('table'))) {
    const tbody = table.querySelector('tbody');
    if (!tbody) continue;

    const isMisplacedParagraph = (tr: Element): boolean => {
      const cells = Array.from(tr.querySelectorAll('td'));
      if (cells.length < 2) return false;
      const firstText = cells[0].textContent?.trim() ?? '';
      const restEmpty = cells.slice(1).every((td) => (td.textContent?.trim() ?? '') === '');
      return firstText.length > 40 && restEmpty;
    };

    const makeNote = (tr: Element): string => {
      const cells = Array.from(tr.querySelectorAll('td'));
      return `<p class="chat-table-note">${cells[0].innerHTML}</p>`;
    };

    // --- Lift from the TOP (insert before the table) ---
    const before: string[] = [];
    let rows = Array.from(tbody.querySelectorAll(':scope > tr'));
    for (const tr of rows) {
      if (isMisplacedParagraph(tr)) {
        before.push(makeNote(tr));
        tbody.removeChild(tr);
      } else {
        break; // stop at first real data row
      }
    }

    // --- Lift from the BOTTOM (insert after the table) ---
    const after: string[] = [];
    rows = Array.from(tbody.querySelectorAll(':scope > tr')); // re-query after top removals
    for (let i = rows.length - 1; i >= 0; i--) {
      const tr = rows[i];
      if (isMisplacedParagraph(tr)) {
        after.unshift(makeNote(tr));
        tbody.removeChild(tr);
      } else {
        break;
      }
    }

    // Insert "before" nodes before the table
    if (before.length > 0) {
      const frag = doc.createRange().createContextualFragment(before.join(''));
      table.parentNode?.insertBefore(frag, table);
    }

    // Insert "after" nodes after the table
    if (after.length > 0) {
      const frag = doc.createRange().createContextualFragment(after.join(''));
      table.parentNode?.insertBefore(frag, table.nextSibling);
    }
  }

  return tmp.innerHTML;
}

/** Cells between pipes (drops optional leading/trailing `|` segment). */
function splitPipeCells(line: string): string[] {
  let s = line.trim();
  if (s.startsWith('|')) s = s.slice(1);
  if (s.endsWith('|')) s = s.slice(0, -1);
  return s.split('|').map((c) => c.trim());
}

function isGfmDelimiterRow(line: string): boolean {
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

const coachMd = new Marked();

/**
 * Marker on the wrapper around KaTeX output for the current render. A fresh random value
 * per render, so text from the model can't forge it: only nodes inside it may keep
 * `style`, and KaTeX class names (`class` elsewhere could pull in app utility classes
 * such as `fixed inset-0`).
 */
const KATEX_MARK_ATTR = 'data-coach-math';
let katexMark = '';

function newKatexMark(): string {
  const bytes = new Uint8Array(12);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}

const katexExt = markedKatex({
  throwOnError: false,
  nonStandard: true
});
for (const ext of katexExt.extensions ?? []) {
  const render = (ext as { renderer?: (token: unknown) => string }).renderer;
  if (!render) continue;
  (ext as { renderer: (token: unknown) => string }).renderer = (token: unknown) =>
    `<span ${KATEX_MARK_ATTR}="${katexMark}">${render(token)}</span>`;
}
coachMd.use(katexExt);

function isSafeLinkHref(href: string): boolean {
  return /^(?:(?:https?|mailto|tel):|\/(?![/\\]))/i.test(href.trim());
}

const mdRenderer = new coachMd.Renderer();
// Coach output never loads images (a remote <img> would leak data in its URL with zero
// clicks). Image markdown becomes a plain link, or just its alt text.
mdRenderer.image = ({ href, text }: { href: string; text: string }) => {
  const label = escapeHtmlText(text || href || '');
  if (!href || !isSafeLinkHref(href)) return label;
  return `<a href="${escapeHtmlAttr(href)}"${externalLinkTargetAttr()} rel="noopener noreferrer">${label || escapeHtmlText(href)}</a>`;
};
// Task lists: plain text marker instead of an <input>.
mdRenderer.checkbox = ({ checked }: { checked: boolean }) => (checked ? '[x] ' : '[ ] ');
mdRenderer.link = (...args: unknown[]) => {
  const token = args[0] && typeof args[0] === 'object' ? (args[0] as Record<string, unknown>) : null;
  const href = (token?.href as string | undefined) ?? (args[0] as string);
  const title = (token?.title as string | undefined) ?? (args[1] as string | undefined);
  const text = (token?.text as string | undefined) ?? (args[2] as string | undefined);

  const safeHref = typeof href === 'string' ? href : '';
  const safeTitle = typeof title === 'string' ? title : undefined;
  const safeText = typeof text === 'string' ? escapeHtmlText(text) : escapeHtmlText(safeHref);
  const titleAttr = safeTitle ? ` title="${escapeHtmlAttr(safeTitle)}"` : '';
  return `<a href="${escapeHtmlAttr(safeHref)}"${titleAttr}${externalLinkTargetAttr()} rel="noopener noreferrer">${safeText}</a>`;
};

coachMd.setOptions({
  gfm: true,
  breaks: true,
  renderer: mdRenderer
});

const PURIFY_MATH: Parameters<typeof DOMPurify.sanitize>[1] = {
  USE_PROFILES: { html: true },
  ADD_TAGS: [
    'math',
    'annotation',
    'semantics',
    'mrow',
    'mi',
    'mn',
    'mo',
    'msup',
    'msub',
    'msubsup',
    'mfrac',
    'munder',
    'mover',
    'mtable',
    'mtr',
    'mtd',
    'mspace',
    'mtext',
    'menclose',
    'mstyle',
    'mpadded',
    'svg',
    'path',
    'line',
    'g',
    'defs',
    'use'
  ],
  ADD_ATTR: [
    'xmlns',
    'encoding',
    'displaystyle',
    'style',
    'class',
    'aria-hidden',
    'aria-label',
    'aria-describedby',
    'depth',
    'lspace',
    'rspace',
    'height',
    'width',
    'viewBox',
    'd',
    'stroke',
    'fill',
    'x',
    'y',
    'preserveAspectRatio',
    'xlink:href',
    'href',
    'version',
    'focusable',
    'xmlns:xlink',
    'stroke-width',
    'stroke-linecap',
    'stroke-linejoin',
    'fill-rule',
    'fill-opacity',
    'stroke-opacity',
    'marker-start',
    'marker-end',
    'transform',
    'text-anchor',
    'dominant-baseline'
  ]
};

const PURIFY_COACH: Parameters<typeof DOMPurify.sanitize>[1] = {
  ...PURIFY_MATH,
  // No protocol-relative `//host` (or `/\host`, which browsers read the same way).
  ALLOWED_URI_REGEXP: /^(?:(?:https?|mailto|tel):|\/(?![/\\]))/i,
  // Nothing that loads media, embeds a page, takes input, or wraps content in a block the
  // app doesn't style. Forbidden wrappers keep their text (KEEP_CONTENT).
  FORBID_TAGS: [
    'img', 'picture', 'source', 'video', 'audio', 'track', 'iframe', 'frame', 'embed', 'object',
    'image', 'feImage', 'foreignObject', 'section', 'aside', 'article', 'header', 'footer', 'nav',
    'main', 'dialog', 'form', 'input', 'button', 'textarea', 'select', 'option', 'style', 'link',
    'meta', 'base'
  ],
  FORBID_ATTR: ['srcset', 'poster', 'background', 'action', 'formaction', 'ping']
};

/** Classes our own markup adds outside KaTeX (marked's code blocks, the table lift). */
const SAFE_PLAIN_CLASS_RE = /^(?:language-[\w+#-]+|chat-table-note)$/;

/**
 * Even inside KaTeX, never a style that can pin content over the app or load something.
 * (KaTeX itself only emits relative/absolute positioning, sizes, margins and colours.)
 */
const UNSAFE_STYLE_RE = /fixed|sticky|z-index|url\s*\(|expression\s*\(|@import|image-set|\\/i;

let sanitizingCoach = false;

function insideKatexMark(node: Element): boolean {
  if (!katexMark) return false;
  const host = node.closest(`[${KATEX_MARK_ATTR}]`);
  return host?.getAttribute(KATEX_MARK_ATTR) === katexMark;
}

let hooksInstalled = false;
function installPurifyHooks() {
  if (hooksInstalled) return;
  hooksInstalled = true;
  DOMPurify.addHook('uponSanitizeAttribute', (node, data) => {
    if (!sanitizingCoach) return;
    const name = data.attrName;
    if (name === 'style') {
      // Only KaTeX's own markup (inside this render's mark) keeps inline styles.
      if (!insideKatexMark(node as Element) || UNSAFE_STYLE_RE.test(String(data.attrValue ?? ''))) {
        data.keepAttr = false;
      }
    } else if (name === 'class') {
      if (insideKatexMark(node as Element)) return;
      const kept = String(data.attrValue ?? '')
        .split(/\s+/)
        .filter((c) => SAFE_PLAIN_CLASS_RE.test(c));
      if (kept.length) data.attrValue = kept.join(' ');
      else data.keepAttr = false;
    } else if (name === KATEX_MARK_ATTR) {
      // A forged mark from the model text: drop it.
      if (String(data.attrValue ?? '') !== katexMark) data.keepAttr = false;
    }
  });
  // DOMPurify strips `target` by default, so re-add it to external links here.
  DOMPurify.addHook('afterSanitizeAttributes', (node) => {
    if (node.tagName !== 'A') return;
    const href = node.getAttribute('href') ?? '';
    if (/^https?:/i.test(href)) {
      if (externalLinkTargetAttr()) node.setAttribute('target', '_blank');
      node.setAttribute('rel', 'noopener noreferrer');
    }
  });
}

/**
 * Models sometimes answer in HTML (`<p>…</p>`, `<br>`, `<strong>`) or leave a `<thought>` block in.
 * A line starting with a block tag makes marked treat the whole paragraph as raw HTML: the
 * markdown inside is never parsed (literal `**`), DOMPurify drops the unknown tags, and the
 * browser collapses the line breaks, so lists end up as one run-on paragraph (or, after
 * `<br>` / `<thought>`, an empty bubble). Turn the common tags back into markdown first.
 * Fenced code blocks are left alone.
 */
export function htmlTagsToMarkdown(text: string): string {
  const parts = (text ?? '').split(/(```[\s\S]*?```)/);
  for (let i = 0; i < parts.length; i += 2) {
    parts[i] = parts[i]
      .replace(/<(thought|think|thinking)\b[^>]*>[\s\S]*?<\/\1\s*>/gi, '')
      .replace(/<\/?(thought|think|thinking)\b[^>]*>/gi, '')
      .replace(/<br\s*\/?>/gi, '\n')
      .replace(/<\/?(p|div|section|aside|article|header|footer)\b[^>]*>/gi, '\n\n')
      .replace(/<\/?(ul|ol)\b[^>]*>/gi, '\n')
      .replace(/<li\b[^>]*>/gi, '\n* ')
      .replace(/<\/li\s*>/gi, '')
      .replace(/<h[1-6]\b[^>]*>/gi, '\n\n**')
      .replace(/<\/h[1-6]\s*>/gi, '**\n\n')
      .replace(/<\/?(strong|b)\b[^>]*>/gi, '**')
      .replace(/<\/?(em|i)\b[^>]*>/gi, '*')
      .replace(/<\/?span\b[^>]*>/gi, '');
  }
  return parts.join('').replace(/\n{3,}/g, '\n\n').trim();
}

/**
 * Coach reply markdown → sanitized HTML (GFM + line breaks + KaTeX + safe links).
 * Untrusted text (LLM output can echo workout titles, documents, search results)
 * is sanitised before it is ever parsed into a DOM, and again after the
 * table post-processing.
 */
export function renderCoachMarkdownToSafeHtml(text: string): string {
  installPurifyHooks();
  const mark = newKatexMark();
  katexMark = mark;
  sanitizingCoach = true;
  try {
    const wrapped = normalizeTypographyForWrap(htmlTagsToMarkdown(text ?? ''));
    const structured = normalizeMarkdownBlockStructure(wrapped);
    const src = normalizeTightInlineDollarMath(structured);
    const html = coachMd.parse(src, { async: false }) as string;
    const clean = DOMPurify.sanitize(html, PURIFY_COACH) as string;
    const lifted = liftTablePostscripts(clean);
    const out = DOMPurify.sanitize(lifted, PURIFY_COACH) as string;
    return normalizeTypographyForWrap(out.replaceAll(` ${KATEX_MARK_ATTR}="${mark}"`, ''));
  } finally {
    sanitizingCoach = false;
    katexMark = '';
  }
}
