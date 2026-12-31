import { describe, expect, it } from 'vitest';
import { DEFAULT_PRIVACY_SETTINGS, mergePrivacySettings } from './privacySettings';

describe('mergePrivacySettings', () => {
  it('defaults: details hidden on the lock screen, coach memory on, no marketing', () => {
    expect(mergePrivacySettings(null)).toEqual(DEFAULT_PRIVACY_SETTINGS);
    expect(DEFAULT_PRIVACY_SETTINGS).toEqual({ marketing: false, lock_screen_details: false, memory_extraction: true });
  });

  it('drops the retired share_data flag, even when stored as true', () => {
    const out = mergePrivacySettings({ share_data: true, marketing: true });
    expect(out).not.toHaveProperty('share_data');
    expect(out.marketing).toBe(true);
  });

  it('keeps stored booleans and unknown keys, ignores bad values for known keys', () => {
    const out = mergePrivacySettings({ lock_screen_details: 'yes', memory_extraction: false, future_flag: 1 });
    expect(out.lock_screen_details).toBe(false);
    expect(out.memory_extraction).toBe(false);
    expect(out.future_flag).toBe(1);
  });

  it('ignores non-object input', () => {
    expect(mergePrivacySettings([true])).toEqual(DEFAULT_PRIVACY_SETTINGS);
    expect(mergePrivacySettings('x')).toEqual(DEFAULT_PRIVACY_SETTINGS);
  });
});
