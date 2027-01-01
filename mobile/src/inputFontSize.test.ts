/**
 * iOS zooms the page in when a field with text smaller than 16px gets focus, and the app's
 * web view can't be pinched back out (Capacitor turns pinch-zoom off). Every field that
 * brings up a keyboard uses 16px or more. This reads the components' source: each <input>
 * and <textarea> (and the class constants they use) must not set a smaller text size.
 */
import { readdirSync, readFileSync } from 'node:fs';
import { join, relative } from 'node:path';
import { describe, expect, it } from 'vitest';

const SRC = join(__dirname);
const NO_KEYBOARD = /\btype\s*=\s*["'](checkbox|radio|range|file|hidden|submit|button|color|image|reset)["']/;
// text-xs / text-sm and text-[Npx] below 16 (also text-[0.8rem] style rem sizes below 1).
const SMALL_TEXT = /(?:^|[\s"'`{])(?:[a-z-]+:)?text-(?:xs|sm|\[(?:(?:[0-9]|1[0-5])(?:\.\d+)?px|0?\.\d+rem)\])(?=$|[\s"'`}])/;

function svelteFiles(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true }).flatMap((d) => {
    const p = join(dir, d.name);
    if (d.isDirectory()) return svelteFiles(p);
    return d.name.endsWith('.svelte') ? [p] : [];
  });
}

/** `const name = '...'` / "..." / `...` in the file: the class strings fields refer to. */
function classConstants(src: string): Map<string, string> {
  const out = new Map<string, string>();
  for (const m of src.matchAll(/const\s+(\w+)\s*=\s*(?:\n\s*)?(['"`])([\s\S]*?)\2\s*;/g)) out.set(m[1], m[3]);
  return out;
}

/** Each <input …> / <textarea …> opening tag, up to the first `>` outside braces. */
function fieldTags(src: string): Array<{ tag: string; line: number }> {
  const out: Array<{ tag: string; line: number }> = [];
  const re = /<(input|textarea)\b/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(src))) {
    let depth = 0;
    let i = m.index;
    for (; i < src.length; i++) {
      const c = src[i];
      if (c === '{') depth++;
      else if (c === '}') depth--;
      else if (c === '>' && depth === 0) break;
    }
    out.push({ tag: src.slice(m.index, i + 1), line: src.slice(0, m.index).split('\n').length });
  }
  return out;
}

/** The class text of a tag with `{name}` constants filled in. */
function resolvedClass(tag: string, consts: Map<string, string>): string {
  const attr = tag.match(/\bclass\s*=\s*(?:"([^"]*)"|\{([^}]*)\})/);
  if (!attr) return '';
  const raw = attr[1] ?? `{${attr[2]}}`;
  return raw.replace(/\{\s*(\w+)\s*\}/g, (_, name: string) => consts.get(name) ?? '');
}

describe('text fields are at least 16px (no iOS focus zoom)', () => {
  const files = svelteFiles(SRC).filter((f) => !f.includes('.test.'));

  it('finds the fields', () => {
    const total = files.reduce((n, f) => n + fieldTags(readFileSync(f, 'utf8')).length, 0);
    expect(total).toBeGreaterThan(50);
  });

  it('no field sets a text size under 16px', () => {
    const offenders: string[] = [];
    for (const file of files) {
      const src = readFileSync(file, 'utf8');
      const consts = classConstants(src);
      for (const { tag, line } of fieldTags(src)) {
        if (NO_KEYBOARD.test(tag)) continue;
        const cls = resolvedClass(tag, consts);
        if (SMALL_TEXT.test(cls)) offenders.push(`${relative(SRC, file)}:${line}`);
      }
    }
    expect(offenders).toEqual([]);
  });

  it('the check catches a small field', () => {
    const consts = classConstants("const field = 'p-2 text-sm text-text0';");
    expect(SMALL_TEXT.test(resolvedClass('<input class={field} />', consts))).toBe(true);
    expect(SMALL_TEXT.test(resolvedClass('<input class="h-9 text-[13px]" />', consts))).toBe(true);
    expect(SMALL_TEXT.test(resolvedClass('<input class="h-9 text-[16px] text-text0" />', consts))).toBe(false);
    expect(SMALL_TEXT.test(resolvedClass('<input class="text-base sm:text-[24px]" />', consts))).toBe(false);
  });
});
