/**
 * The app is dark-only. On iOS that has to be said natively as well as in CSS: without it the
 * status bar follows the phone's light mode (dark clock on the dark app), native checkboxes
 * and pickers render bright white, and WKWebView shows white behind the page on launch and
 * on rubber-band overscroll.
 */
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const read = (rel: string) => readFileSync(fileURLToPath(new URL(rel, import.meta.url)), 'utf8');

describe('iOS dark chrome', () => {
  it('forces the dark interface style, so the status bar content is light', () => {
    const plist = read('../ios/App/App/Info.plist');
    expect(plist).toMatch(/<key>UIUserInterfaceStyle<\/key>\s*<string>Dark<\/string>/);
  });

  it('paints the web view with the app background', () => {
    const bg0 = read('./app.css').match(/--bg0:\s*(#[0-9A-Fa-f]{6})/)?.[1];
    expect(bg0).toBeTruthy();
    expect(read('../capacitor.config.ts')).toContain(`backgroundColor: '${bg0}'`);
  });

  it('declares a dark color scheme for native form controls', () => {
    expect(read('./app.html')).toMatch(/<meta name="color-scheme" content="dark"/);
    expect(read('./app.css').replace(/\/\*[\s\S]*?\*\//g, '')).toMatch(/:root\s*\{[^}]*color-scheme:\s*dark/);
  });
});

describe('iPhone orientation', () => {
  it('is portrait only on iPhone (landscape switched to the desktop sidebar layout at 402pt tall)', () => {
    const plist = read('../ios/App/App/Info.plist');
    const phone = plist.match(/<key>UISupportedInterfaceOrientations<\/key>\s*<array>([\s\S]*?)<\/array>/)?.[1] ?? '';
    expect(phone).toContain('UIInterfaceOrientationPortrait');
    expect(phone).not.toMatch(/Landscape/);
    // iPad keeps every orientation.
    expect(plist).toMatch(/UISupportedInterfaceOrientations~ipad<\/key>\s*<array>[\s\S]*?Landscape/);
  });
});
