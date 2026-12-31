// @vitest-environment node
import { describe, expect, it } from 'vitest';
import { collectPackages, renderText } from '../../scripts/generate-notices.mjs';

describe('generate-notices (against installed node_modules)', () => {
  const packages = collectPackages();
  const byName = (n: string) => packages.find((p) => p.name === n);

  it('covers production deps, bundled runtimes and fonts', () => {
    for (const n of ['katex', '@supabase/supabase-js', '@capacitor/core', 'maplibre-gl', 'svelte', '@sveltejs/kit', 'clsx', 'esm-env', 'devalue', '@fontsource/inter', '@fontsource/instrument-serif', '@fontsource/jetbrains-mono']) {
      expect(byName(n), n).toBeDefined();
    }
    expect(byName('@fontsource/inter')!.license).toBe('OFL-1.1');
    expect(byName('@fontsource/inter')!.texts[0].text).toContain('Open Font License');
    // Build tooling is not shipped.
    expect(byName('vite')).toBeUndefined();
    expect(byName('typescript')).toBeUndefined();
    expect(packages.filter((p) => p.name.startsWith('@types/'))).toEqual([]);
  });

  it('only links http(s) homepages', () => {
    for (const p of packages) if (p.homepage) expect(p.homepage).toMatch(/^https?:\/\//);
  });

  it('adds the Apache Cordova notice and license to @capacitor/ios', () => {
    const ios = byName('@capacitor/ios')!;
    expect(ios.notes.join('\n')).toContain('The Apache Software Foundation');
    expect(ios.texts.some((t) => t.text.includes('Apache License') && t.text.includes('Version 2.0'))).toBe(true);
  });

  it('gives MPL-2.0 packages a source-location note', () => {
    const mpl = packages.filter((p) => /MPL/.test(p.license));
    expect(mpl.length).toBeGreaterThan(0);
    for (const p of mpl) expect(p.notes.join('\n')).toMatch(/source code is available/i);
  });

  it('has a license text for every package', () => {
    expect(packages.filter((p) => p.texts.length === 0).map((p) => p.name)).toEqual([]);
  });

  it('renders a plain-text file', () => {
    const text = renderText(packages);
    expect(text.startsWith('THIRD-PARTY SOFTWARE NOTICES')).toBe(true);
    expect(text).toContain('katex ');
  });
});
