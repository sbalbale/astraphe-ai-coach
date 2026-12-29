/**
 * Scheduler for waiting on an async coach reply (see pollForCoachReply in
 * routes/chat/+page.svelte).
 *
 * Each tick asks only for the reply's live progress (cheap: Redis-only on the
 * server). The message list is fetched when progress says the reply is done,
 * every Nth tick as a safety net (progress is best-effort), when the page comes
 * back into view, and once more at the deadline before giving up. Ticks start
 * at 1.2 s and slow to 4 s after the first 20 s, and stop while the page is
 * hidden: the server pushes the reply to a phone that isn't watching.
 */

export const POLL_FAST_MS = 1200;
export const POLL_SLOW_MS = 4000;
/** How long ticks stay fast before slowing down. */
export const POLL_FAST_FOR_MS = 20_000;
/** Fetch messages at least every this many ticks, even without a "done" event. */
export const MESSAGES_EVERY_N_TICKS = 5;

export type ReplyProgressEvent = { status: string; tool?: string; hop?: number; at?: number };

/** Delay before the next tick, `elapsedMs` into the wait. */
export function pollDelayMs(elapsedMs: number): number {
  return elapsedMs < POLL_FAST_FOR_MS ? POLL_FAST_MS : POLL_SLOW_MS;
}

/** Whether tick number `tick` (1-based) should also fetch the message list. */
export function shouldFetchMessages(tick: number, events: ReplyProgressEvent[], force = false): boolean {
  return force || tick % MESSAGES_EVERY_N_TICKS === 0 || events.some((e) => e.status === 'done');
}

type VisibilityTarget = {
  hidden: boolean;
  addEventListener(type: 'visibilitychange', fn: () => void): void;
  removeEventListener(type: 'visibilitychange', fn: () => void): void;
};

export type ReplyPollerOptions<R> = {
  /** Total wait (wall clock) before onTimeout. */
  waitMs: number;
  fetchProgress: () => Promise<ReplyProgressEvent[]>;
  /** The reply once it has landed, else null. Called only on message ticks. */
  checkReply: () => Promise<R | null>;
  /** Progress while the reply is still pending (only called with a non-empty list). */
  onProgress: (events: ReplyProgressEvent[]) => void;
  /** The reply landed; `events` is the last non-empty progress seen ([] if none). */
  onReply: (reply: R, events: ReplyProgressEvent[]) => void;
  onTimeout: () => void;
  /** False once this wait was superseded (new poll, navigation): the loop stops silently. */
  isActive: () => boolean;
  /** Defaults to `document` in the browser; null disables visibility pausing. */
  visibility?: VisibilityTarget | null;
  now?: () => number;
  onError?: (e: unknown) => void;
};

export function startReplyPoller<R>(opts: ReplyPollerOptions<R>): { stop: () => void } {
  const now = opts.now ?? (() => Date.now());
  const vis: VisibilityTarget | null =
    opts.visibility !== undefined ? opts.visibility : typeof document !== 'undefined' ? document : null;
  const start = now();
  let tick = 0;
  let lastEvents: ReplyProgressEvent[] = [];
  let timer: ReturnType<typeof setTimeout> | null = null;
  let paused = false;
  let running = false;
  let stopped = false;
  /** The page was hidden while a tick was in flight; showing it again should re-check at once. */
  let hiddenWhileRunning = false;
  let resumePending = false;

  const stop = () => {
    if (stopped) return;
    stopped = true;
    if (timer) clearTimeout(timer);
    timer = null;
    vis?.removeEventListener('visibilitychange', onVisibility);
  };

  const schedule = () => {
    if (stopped) return;
    if (vis?.hidden) {
      paused = true;
      return;
    }
    timer = setTimeout(() => {
      timer = null;
      void run(false);
    }, pollDelayMs(now() - start));
  };

  async function run(forceMessages: boolean) {
    if (stopped || running) return;
    if (!opts.isActive()) return stop();
    running = true;
    hiddenWhileRunning = false;
    resumePending = false;
    tick += 1;
    let timedOut = false;
    try {
      let events: ReplyProgressEvent[] = [];
      try {
        events = await opts.fetchProgress();
      } catch (e) {
        // A transient hiccup: keep waiting, and still make any message check that's due.
        opts.onError?.(e);
      }
      if (stopped || !opts.isActive()) return stop();
      // Measured after the request: a slow (or frozen-in-background) one may outlast the deadline.
      timedOut = now() - start >= opts.waitMs;
      if (events.length) lastEvents = events;
      if (shouldFetchMessages(tick, events, forceMessages || timedOut)) {
        let reply: R | null = null;
        try {
          reply = await opts.checkReply();
        } catch (e) {
          opts.onError?.(e);
        }
        if (stopped || !opts.isActive()) return stop();
        if (reply != null) {
          stop();
          opts.onReply(reply, lastEvents);
          return;
        }
      }
      if (events.length) opts.onProgress(events);
    } finally {
      running = false;
    }
    if (timedOut) {
      stop();
      opts.onTimeout();
      return;
    }
    if (resumePending && !vis?.hidden) {
      // Shown again while that tick was in flight: check for the reply now, not a tick later.
      resumePending = false;
      void run(true);
      return;
    }
    schedule();
  }

  function onVisibility() {
    if (stopped) return;
    if (!opts.isActive()) return stop();
    if (vis?.hidden) {
      if (timer) {
        clearTimeout(timer);
        timer = null;
        paused = true;
      } else if (running) {
        hiddenWhileRunning = true;
      }
      return;
    }
    if (running) {
      if (hiddenWhileRunning) resumePending = true;
      return;
    }
    if (paused) {
      paused = false;
      // Back in view after missing ticks: check for the reply straight away.
      void run(true);
    }
  }

  vis?.addEventListener('visibilitychange', onVisibility);
  schedule();
  return { stop };
}

/**
 * Where the server's message list stood before the reply could have landed.
 * `after`/`afterId` are the created_at and id of an anchor row: only rows created at
 * or after it, other than the anchor itself, are fetched (no row sharing its
 * timestamp is skipped). When unknown, `knownCount` is the row count (the whole
 * list is fetched and a longer one means the reply arrived).
 */
export type ReplyBaseline = { after?: string | null; afterId?: string | null; knownCount: number };

type Row = { id?: unknown; role?: unknown; created_at?: unknown };

/**
 * Baseline for a reply wait from the server's rows. The cursor is the athlete's latest
 * message, not simply the last row, so the reply is never behind it. A reply that
 * already landed after that message (a fast error reply) comes back as `landed`, to
 * show straight away.
 */
export function replyBaseline<T extends Row>(
  rows: T[],
  previous?: { after: string; afterId?: string | null } | null
): { baseline: ReplyBaseline; landed: T | null } {
  let i = rows.length - 1;
  while (i >= 0 && rows[i]?.role !== 'user') i--;
  const fromPrevious = previous ? { after: previous.after, afterId: previous.afterId ?? null, knownCount: 0 } : null;
  if (i < 0) {
    // No athlete message in view: keep the earlier cursor rather than jumping past an AI row.
    return { baseline: fromPrevious ?? { knownCount: rows.length }, landed: null };
  }
  const anchor = rows[i];
  const later = rows.slice(i + 1).filter((m) => m?.role !== 'user');
  const landed = later.length ? later[later.length - 1] : null;
  const baseline: ReplyBaseline = anchor.created_at
    ? { after: String(anchor.created_at), afterId: anchor.id != null ? String(anchor.id) : null, knownCount: 0 }
    : (fromPrevious ?? { knownCount: i + 1 });
  return { baseline, landed };
}
