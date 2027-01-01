/**
 * The top safe-area inset (status bar, Dynamic Island) must be applied in every display mode:
 * the Capacitor iOS app is neither `display-mode: standalone` nor a browser tab, and a first
 * TestFlight build drew page headers under the Dynamic Island when the body padding only
 * applied to `html.pwa-standalone`. Screens that add a top gap of their own must not pad by
 * the inset again.
 */
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const read = (rel: string) => readFileSync(fileURLToPath(new URL(rel, import.meta.url)), 'utf8');
const css = read('./app.css').replace(/\/\*[\s\S]*?\*\//g, '');

/** The declarations of the rule whose selector is exactly `selector`. */
function rule(selector: string): string {
  const esc = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const m = css.match(new RegExp(`(?:^|[{}])\\s*${esc}\\s*\\{([^}]*)\\}`));
  expect(m, `no "${selector}" rule in app.css`).toBeTruthy();
  return m![1];
}

describe('safe-area insets', () => {
  it('pads the body by the top, left and right insets with no display-mode class', () => {
    const body = rule('body');
    expect(body).toMatch(/padding-top:\s*env\(safe-area-inset-top/);
    expect(body).toMatch(/padding-left:\s*env\(safe-area-inset-left/);
    expect(body).toMatch(/padding-right:\s*env\(safe-area-inset-right/);
    expect(css).not.toMatch(/\.pwa-standalone|\.native-app/);
  });

  it('leaves the bottom inset to BottomNav (the body pads only by the keyboard)', () => {
    expect(rule('body')).not.toMatch(/safe-area-inset-bottom/);
    expect(rule('body')).toMatch(/padding-bottom:\s*var\(--keyboard-inset,\s*0px\)/);
    expect(read('./lib/components/BottomNav.svelte')).toMatch(/env\(safe-area-inset-bottom/);
  });

  it('gives in-flow full screens the rest of their top gap, not the inset again', () => {
    expect(rule('.safe-top-gap')).toMatch(
      /padding-top:\s*max\(0px,\s*calc\(var\(--safe-top-gap,\s*24px\)\s*-\s*env\(safe-area-inset-top,\s*0px\)\)\)/
    );
    for (const file of ['./lib/components/ui/AuthShell.svelte', './routes/onboarding/+page.svelte']) {
      const src = read(file);
      expect(src, file).toContain('safe-top-gap');
      expect(src, file).not.toMatch(/padding-top:[^;"]*safe-area-inset-top/);
    }
  });
});
