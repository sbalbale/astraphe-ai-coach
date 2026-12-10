import { beforeEach, describe, expect, it } from 'vitest';
import { setCacheOwner } from '$lib/stores/cacheOwner';
import { clearAllRpeDismissals, dismissRpePrompt, loadRpeDismissals, rpePromptQueue } from './rpePrompt';

/** A local-time ISO string, so the device-local day is the one written. */
function at(day: string, hhmm: string): string {
  return new Date(`${day}T${hhmm}:00`).toISOString();
}

const TODAY = '2026-12-08';

describe('rpePromptQueue', () => {
  const workouts = [
    { id: 'late', title: 'Evening run', started_at: at(TODAY, '18:00'), rpe: null },
    { id: 'early', title: 'Morning swim', started_at: at(TODAY, '06:30') },
    { id: 'rated', title: 'Lift', started_at: at(TODAY, '12:00'), rpe: 6, rpe_source: 'user' },
    { id: 'vendor', title: 'Ride', started_at: at(TODAY, '13:00'), rpe: 7, rpe_source: 'vendor' },
    { id: 'yesterday', title: 'Long ride', started_at: at('2026-12-07', '23:30') },
    { id: 'detected', title: null, started_at: at(TODAY, '15:00'), detected: true }
  ];

  it("lists today's unrated workouts, oldest first", () => {
    expect(rpePromptQueue(workouts, TODAY).map((w) => w.id)).toEqual(['early', 'late']);
  });

  it('skips dismissed workouts', () => {
    expect(rpePromptQueue(workouts, TODAY, ['early']).map((w) => w.id)).toEqual(['late']);
    expect(rpePromptQueue(workouts, TODAY, ['early', 'late'])).toEqual([]);
  });

  it('treats an out-of-range or zero rpe as missing', () => {
    const w = [{ id: 'a', started_at: at(TODAY, '09:00'), rpe: 0 }];
    expect(rpePromptQueue(w, TODAY).map((x) => x.id)).toEqual(['a']);
  });

  it('handles no workouts and rows without an id or start', () => {
    expect(rpePromptQueue(undefined, TODAY)).toEqual([]);
    expect(rpePromptQueue([{ started_at: at(TODAY, '09:00') }, { id: 'x' }], TODAY)).toEqual([]);
  });

  it('matches numeric ids against stored string dismissals', () => {
    const w = [{ id: 42, started_at: at(TODAY, '09:00') }];
    expect(rpePromptQueue(w, TODAY, ['42'])).toEqual([]);
  });
});

describe('dismissals', () => {
  beforeEach(() => {
    localStorage.clear();
    setCacheOwner('user-a');
  });

  it('remembers a dismissal for the signed-in user', () => {
    dismissRpePrompt('w1', 1000);
    expect(Object.keys(loadRpeDismissals(2000))).toEqual(['w1']);
    dismissRpePrompt('w2', 1500);
    expect(Object.keys(loadRpeDismissals(2000)).sort()).toEqual(['w1', 'w2']);
  });

  it('keeps each user separate', () => {
    dismissRpePrompt('w1', 1000);
    setCacheOwner('user-b');
    expect(loadRpeDismissals(2000)).toEqual({});
    dismissRpePrompt('w2', 1000);
    expect(Object.keys(loadRpeDismissals(2000))).toEqual(['w2']);
    setCacheOwner('user-a');
    expect(Object.keys(loadRpeDismissals(2000))).toEqual(['w1']);
  });

  it('stores nothing while the user is unknown', () => {
    setCacheOwner(null);
    expect(dismissRpePrompt('w1', 1000)).toEqual({});
    expect(Object.keys(localStorage).filter((k) => k.startsWith('astraphe:rpe-prompt-dismissed:'))).toEqual([]);
  });

  it('forgets dismissals after a few days', () => {
    dismissRpePrompt('old', 0);
    const later = 4 * 24 * 60 * 60 * 1000;
    expect(loadRpeDismissals(later)).toEqual({});
    dismissRpePrompt('new', later);
    expect(Object.keys(loadRpeDismissals(later))).toEqual(['new']);
  });

  it('ignores corrupt storage', () => {
    localStorage.setItem('astraphe:rpe-prompt-dismissed:user-a', 'not json');
    expect(loadRpeDismissals()).toEqual({});
    localStorage.setItem('astraphe:rpe-prompt-dismissed:user-a', '["w1"]');
    expect(loadRpeDismissals()).toEqual({});
  });

  it('clearAll removes every user', () => {
    dismissRpePrompt('w1');
    setCacheOwner('user-b');
    dismissRpePrompt('w2');
    clearAllRpeDismissals();
    expect(Object.keys(localStorage).filter((k) => k.startsWith('astraphe:rpe-prompt-dismissed:'))).toEqual([]);
  });

  it('skips a workout whose effort the user cleared', () => {
    const today = '2026-12-08';
    const w = { id: 'c1', started_at: '2026-12-08T09:00:00', sport: 'run', rpe: null, rpe_source: 'user' };
    expect(rpePromptQueue([w], today)).toEqual([]);
  });
});
