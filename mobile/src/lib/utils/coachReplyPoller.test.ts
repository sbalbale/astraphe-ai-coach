import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  MESSAGES_EVERY_N_TICKS,
  POLL_FAST_MS,
  POLL_SLOW_MS,
  pollDelayMs,
  shouldFetchMessages,
  startReplyPoller,
  type ReplyProgressEvent
} from './coachReplyPoller';

class FakeVisibility {
  hidden = false;
  listeners = new Set<() => void>();
  addEventListener(_t: 'visibilitychange', fn: () => void) {
    this.listeners.add(fn);
  }
  removeEventListener(_t: 'visibilitychange', fn: () => void) {
    this.listeners.delete(fn);
  }
  set(hidden: boolean) {
    this.hidden = hidden;
    for (const fn of [...this.listeners]) fn();
  }
}

function setup(opts: {
  waitMs?: number;
  replyAt?: number; // ms after start when checkReply starts returning a reply
  doneAt?: number; // ms after start when progress includes "done"
  active?: () => boolean;
  failProgress?: boolean;
} = {}) {
  const start = Date.now();
  const vis = new FakeVisibility();
  const calls = { progress: 0, messages: 0 };
  const onReply = vi.fn();
  const onTimeout = vi.fn();
  const onProgress = vi.fn();
  const poller = startReplyPoller<{ id: string }>({
    waitMs: opts.waitMs ?? 180_000,
    visibility: vis,
    isActive: opts.active ?? (() => true),
    fetchProgress: async () => {
      calls.progress += 1;
      if (opts.failProgress) throw new Error('offline');
      const t = Date.now() - start;
      const events: ReplyProgressEvent[] = [{ status: 'started' }, { status: 'thinking' }];
      if (opts.doneAt != null && t >= opts.doneAt) events.push({ status: 'done' });
      return events;
    },
    checkReply: async () => {
      calls.messages += 1;
      return opts.replyAt != null && Date.now() - start >= opts.replyAt ? { id: 'r1' } : null;
    },
    onReply,
    onTimeout,
    onProgress
  });
  return { vis, calls, onReply, onTimeout, onProgress, poller };
}

describe('pollDelayMs / shouldFetchMessages', () => {
  it('backs off from 1.2 s to 4 s after 20 s', () => {
    expect(pollDelayMs(0)).toBe(POLL_FAST_MS);
    expect(pollDelayMs(19_999)).toBe(POLL_FAST_MS);
    expect(pollDelayMs(20_000)).toBe(POLL_SLOW_MS);
  });

  it('fetches messages on done, every Nth tick, or when forced', () => {
    expect(shouldFetchMessages(1, [{ status: 'thinking' }])).toBe(false);
    expect(shouldFetchMessages(MESSAGES_EVERY_N_TICKS, [])).toBe(true);
    expect(shouldFetchMessages(2, [{ status: 'done' }])).toBe(true);
    expect(shouldFetchMessages(2, [], true)).toBe(true);
  });
});

describe('startReplyPoller', () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it('polls only progress until "done", then fetches the reply once', async () => {
    const t = setup({ doneAt: 3000, replyAt: 3000 });
    await vi.advanceTimersByTimeAsync(POLL_FAST_MS * 2);
    expect(t.calls).toEqual({ progress: 2, messages: 0 });
    expect(t.onProgress).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(POLL_FAST_MS);
    expect(t.calls).toEqual({ progress: 3, messages: 1 });
    expect(t.onReply).toHaveBeenCalledWith({ id: 'r1' }, expect.arrayContaining([{ status: 'done' }]));
    await vi.advanceTimersByTimeAsync(60_000);
    expect(t.calls.progress).toBe(3); // stopped
    expect(t.vis.listeners.size).toBe(0);
  });

  it('checks messages every 5th tick as a safety net when progress never says done', async () => {
    const t = setup({ replyAt: 6000 });
    await vi.advanceTimersByTimeAsync(POLL_FAST_MS * 4);
    expect(t.calls.messages).toBe(0);
    await vi.advanceTimersByTimeAsync(POLL_FAST_MS);
    expect(t.calls.messages).toBe(1);
    expect(t.onReply).toHaveBeenCalledTimes(1);
  });

  it('slows to 4 s after 20 s', async () => {
    const t = setup();
    await vi.advanceTimersByTimeAsync(20_400); // 17 fast ticks
    const fast = t.calls.progress;
    expect(fast).toBe(17);
    await vi.advanceTimersByTimeAsync(POLL_SLOW_MS * 10);
    expect(t.calls.progress - fast).toBe(10);
    t.poller.stop();
  });

  it('times out after waitMs with one last message check', async () => {
    const t = setup({ waitMs: 10_000 });
    await vi.advanceTimersByTimeAsync(15_000);
    expect(t.onTimeout).toHaveBeenCalledTimes(1);
    expect(t.onReply).not.toHaveBeenCalled();
    // tick 5 (6.0 s) + the deadline tick (10.8 s)
    expect(t.calls.messages).toBe(2);
    expect(t.vis.listeners.size).toBe(0);
  });

  it('pauses while hidden and checks for the reply as soon as the page is visible again', async () => {
    const t = setup({ replyAt: 30_000 });
    await vi.advanceTimersByTimeAsync(POLL_FAST_MS);
    expect(t.calls.progress).toBe(1);
    t.vis.set(true);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(t.calls.progress).toBe(1);
    t.vis.set(false);
    await vi.advanceTimersByTimeAsync(0);
    expect(t.calls).toEqual({ progress: 2, messages: 1 });
    expect(t.onReply).toHaveBeenCalledTimes(1);
  });

  it('times out on return when the deadline passed while hidden', async () => {
    const t = setup({ waitMs: 5000 });
    t.vis.set(true);
    await vi.advanceTimersByTimeAsync(10_000);
    t.vis.set(false);
    await vi.advanceTimersByTimeAsync(0);
    expect(t.calls.messages).toBe(1);
    expect(t.onTimeout).toHaveBeenCalledTimes(1);
  });

  it('stops silently once superseded', async () => {
    let active = true;
    const t = setup({ active: () => active });
    await vi.advanceTimersByTimeAsync(POLL_FAST_MS);
    active = false;
    await vi.advanceTimersByTimeAsync(POLL_FAST_MS * 5);
    expect(t.calls.progress).toBe(1);
    expect(t.onTimeout).not.toHaveBeenCalled();
    expect(t.vis.listeners.size).toBe(0);
  });

  it('keeps polling through errors', async () => {
    const t = setup({ failProgress: true, waitMs: 5000 });
    await vi.advanceTimersByTimeAsync(POLL_FAST_MS * 3);
    expect(t.calls.progress).toBe(3);
    await vi.advanceTimersByTimeAsync(10_000);
    expect(t.onTimeout).toHaveBeenCalledTimes(1);
  });

  it('still makes the deadline message check when progress fails', async () => {
    const t = setup({ failProgress: true, waitMs: 5000, replyAt: 4000 });
    await vi.advanceTimersByTimeAsync(10_000);
    expect(t.onReply).toHaveBeenCalledWith({ id: 'r1' }, []);
    expect(t.onTimeout).not.toHaveBeenCalled();
  });
});
