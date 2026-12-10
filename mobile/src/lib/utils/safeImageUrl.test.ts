import { describe, expect, it } from 'vitest';
import { appStorageImageUrls, isAppStorageUrl } from './safeImageUrl';

const SB = 'https://abc.supabase.co';
const ok = `${SB}/storage/v1/object/sign/coach-uploads/coach/u/c/1.jpg?token=t`;

describe('isAppStorageUrl', () => {
  it('accepts signed storage URLs on the app Supabase host', () => {
    expect(isAppStorageUrl(ok, SB)).toBe(true);
  });
  it('refuses other hosts, schemes and paths', () => {
    for (const bad of [
      'javascript:alert(1)',
      'data:image/png;base64,AAAA',
      '//abc.supabase.co/storage/v1/object/x',
      'http://abc.supabase.co/storage/v1/object/x',
      'https://evil.example/storage/v1/object/x',
      'https://abc.supabase.co.evil.example/storage/v1/object/x',
      `${SB}/rest/v1/athletes`,
      '',
      null,
      42
    ]) {
      expect(isAppStorageUrl(bad, SB)).toBe(false);
    }
  });
  it('allows http for a local Supabase only', () => {
    expect(isAppStorageUrl('http://127.0.0.1:55321/storage/v1/object/sign/x', 'http://127.0.0.1:55321')).toBe(true);
    expect(isAppStorageUrl('http://127.0.0.1:9999/storage/v1/object/sign/x', 'http://127.0.0.1:55321')).toBe(false);
  });
  it('filters a list', () => {
    expect(appStorageImageUrls([ok, 'javascript:x'], SB)).toEqual([ok]);
    expect(appStorageImageUrls('nope', SB)).toEqual([]);
  });
});
