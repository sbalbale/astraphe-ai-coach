import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import ThirdPartyNotices from './ThirdPartyNotices.svelte';
import { filterNotices, loadNotices, type NoticePackage } from '$lib/thirdPartyNotices';

const PKGS: NoticePackage[] = [
  { name: 'katex', version: '0.16.45', license: 'MIT', repository: 'https://github.com/KaTeX/KaTeX', homepage: null, texts: [{ file: 'LICENSE', text: 'The MIT License (MIT)\nCopyright (c) 2013-2020 Khan Academy' }], notes: [] },
  { name: '@fontsource/inter', version: '6.0.2', license: 'OFL-1.1', repository: null, homepage: 'https://fontsource.org', texts: [{ file: 'LICENSE', text: 'SIL Open Font License, Version 1.1' }], notes: [] },
  { name: 'cap-health', version: '2.0.0', license: 'MPL-2.0', repository: 'https://github.com/x/y', homepage: null, texts: [], notes: ['Source code is available from https://github.com/x/y'] }
];

let mounted: ReturnType<typeof mount>[] = [];
function render(props: Record<string, unknown>) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  mounted.push(mount(ThirdPartyNotices, { target, props }));
  flushSync();
  return target;
}
async function settle() {
  for (let i = 0; i < 5; i++) {
    await Promise.resolve();
    flushSync();
  }
}
afterEach(() => {
  mounted.forEach((m) => unmount(m));
  mounted = [];
  document.body.innerHTML = '';
});

describe('ThirdPartyNotices', () => {
  it('lists every package with its license text, notes and source link', async () => {
    const el = render({ load: () => Promise.resolve(PKGS) });
    await settle();
    const text = el.textContent ?? '';
    expect(text).toContain('3 open-source packages');
    // No same-origin link to the .txt: the in-app link interceptor would navigate the WebView to it.
    expect(el.querySelector('a[href="/THIRD_PARTY_NOTICES.txt"]')).toBeNull();
    expect(text).toContain('katex');
    expect(text).toContain('Khan Academy');
    expect(text).toContain('SIL Open Font License');
    expect(text).toContain('Source code is available');
    expect(text).toContain('No license file is included in this package (license: MPL-2.0)');
    expect(el.querySelector('a[href="https://github.com/KaTeX/KaTeX"]')).not.toBeNull();
    expect(el.querySelector('a[href="https://fontsource.org"]')).not.toBeNull();
  });

  it('filters by package name or license', async () => {
    const el = render({ load: () => Promise.resolve(PKGS) });
    await settle();
    const input = el.querySelector('input[type="search"]') as HTMLInputElement;
    input.value = 'ofl';
    input.dispatchEvent(new Event('input'));
    flushSync();
    expect(el.querySelectorAll('li details')).toHaveLength(1);
    input.value = 'nothing-matches';
    input.dispatchEvent(new Event('input'));
    flushSync();
    expect(el.textContent).toContain('No packages match');
  });

  it('shows a message when the notices file is missing', async () => {
    const el = render({ load: () => Promise.reject(new Error('404')) });
    await settle();
    expect(el.querySelector('[role="alert"]')?.textContent).toContain("isn't available");
  });
});

describe('loadNotices / filterNotices', () => {
  it('fetches the generated JSON', async () => {
    const fetchFn = vi.fn(async () => new Response(JSON.stringify({ packages: PKGS }), { status: 200 }));
    await expect(loadNotices(fetchFn as unknown as typeof fetch)).resolves.toHaveLength(3);
    expect(fetchFn).toHaveBeenCalledWith('/third-party-notices.json', expect.anything());
  });

  it('rejects on HTTP errors and malformed files', async () => {
    await expect(loadNotices((async () => new Response('', { status: 404 })) as unknown as typeof fetch)).rejects.toThrow('404');
    await expect(loadNotices((async () => new Response('{}', { status: 200 })) as unknown as typeof fetch)).rejects.toThrow('malformed');
  });

  it('returns everything for a blank query', () => {
    expect(filterNotices(PKGS, '  ')).toHaveLength(3);
    expect(filterNotices(PKGS, 'KATEX').map((p) => p.name)).toEqual(['katex']);
  });
});
