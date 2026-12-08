import { afterEach, describe, expect, it, vi } from 'vitest';

vi.mock('$app/navigation', () => ({ afterNavigate: vi.fn(), beforeNavigate: vi.fn(), goto: vi.fn() }));

import { settleAt } from './unsavedChanges';

const at = (i: number) => history.replaceState({ 'sveltekit:history': i }, '');

afterEach(() => {
  vi.useRealTimers();
});

describe('settleAt', () => {
  it('waits for the entry and for history to stay still', async () => {
    vi.useFakeTimers();
    at(5);
    let done = false;
    void settleAt(4, { quietMs: 120 }).then(() => (done = true));
    await vi.advanceTimersByTimeAsync(200);
    expect(done).toBe(false); // not on entry 4 yet
    at(4);
    window.dispatchEvent(new PopStateEvent('popstate'));
    await vi.advanceTimersByTimeAsync(60);
    expect(done).toBe(false); // on 4, but a second quick Back may still be landing
    // The second Back passes through: history moves again.
    window.dispatchEvent(new PopStateEvent('popstate'));
    await vi.advanceTimersByTimeAsync(100);
    expect(done).toBe(false);
    await vi.advanceTimersByTimeAsync(60);
    expect(done).toBe(true);
  });

  it('gives up after the timeout', async () => {
    vi.useFakeTimers();
    at(9);
    let done = false;
    void settleAt(1, { timeoutMs: 300 }).then(() => (done = true));
    await vi.advanceTimersByTimeAsync(320);
    expect(done).toBe(true);
  });
});
