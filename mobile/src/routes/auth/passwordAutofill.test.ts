/**
 * iCloud Keychain autofill: iOS only offers and saves the app.astrapheai.com login when each
 * auth form is a real <form> with a submit button, an email field marked `username`, and
 * password fields marked `current-password` / `new-password`. The app is tied to the site by
 * the webcredentials entitlement and static/.well-known/apple-app-site-association.
 */
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';

const root = join(import.meta.dirname, '..', '..', '..');
const read = (rel: string) => readFileSync(join(root, rel), 'utf8');

/** The attributes of every <TextField …> / <input …> opening tag inside the page's first <form>. */
function formFields(rel: string) {
  const src = read(rel);
  const form = src.match(/<form\b[\s\S]*?<\/form>/);
  if (!form) throw new Error(`${rel} has no <form>`);
  const fields = [...form[0].matchAll(/<(?:TextField|input)\b((?:[^>{]|\{[^}]*\})*)>/g)].map((m) => {
    const attrs: Record<string, string> = {};
    for (const a of m[1].matchAll(/([\w-]+)="([^"]*)"/g)) attrs[a[1]] = a[2];
    return attrs;
  });
  return { form: form[0], fields };
}

const byType = (fields: Record<string, string>[], type: string) => fields.filter((f) => f.type === type);

describe('auth forms carry Keychain autocomplete hints', () => {
  const cases: [string, string, string[]][] = [
    ['sign in', 'src/routes/auth/signin/+page.svelte', ['current-password']],
    ['sign up', 'src/routes/auth/signup/+page.svelte', ['new-password']],
    ['reset password', 'src/routes/auth/reset-password/+page.svelte', ['new-password', 'new-password']],
    ['change password', 'src/routes/profile/password/+page.svelte', ['current-password', 'new-password', 'new-password']]
  ];

  for (const [name, rel, passwords] of cases) {
    it(`${name}: username email, ${passwords.join(' + ')}, real submit`, () => {
      const { form, fields } = formFields(rel);
      expect(form).toMatch(/onsubmit=/);
      expect(form).toMatch(/type="submit"/);
      const emails = byType(fields, 'email');
      expect(emails).toHaveLength(1);
      expect(emails[0].autocomplete).toBe('username');
      expect(byType(fields, 'password').map((f) => f.autocomplete)).toEqual(passwords);
    });
  }

  it('forgot password: username email in a real form', () => {
    const { form, fields } = formFields('src/routes/auth/forgot-password/+page.svelte');
    expect(form).toMatch(/type="submit"/);
    expect(byType(fields, 'email').map((f) => f.autocomplete)).toEqual(['username']);
  });
});

describe('apple-app-site-association', () => {
  it('lists the iOS app for webcredentials', () => {
    const aasa = JSON.parse(read('static/.well-known/apple-app-site-association'));
    const pbx = read('ios/App/App.xcodeproj/project.pbxproj');
    const bundleId = pbx.match(/PRODUCT_BUNDLE_IDENTIFIER = ([\w.]+);/)![1];
    expect(aasa.webcredentials.apps).toEqual([`9V79UAL477.${bundleId}`]);
  });

  it('is served as JSON and survives the hosting ignore list', () => {
    const hosting = JSON.parse(read('firebase.json')).hosting;
    const rule = hosting.headers.find((h: { source: string }) => h.source === '/.well-known/apple-app-site-association');
    expect(rule.headers).toContainEqual({ key: 'Content-Type', value: 'application/json' });
    expect(hosting.ignore).not.toContain('**/.*');
  });

  it('the entitlements name the web app domain', () => {
    expect(read('ios/App/App/App.entitlements')).toContain('<string>webcredentials:app.astrapheai.com</string>');
  });
});
