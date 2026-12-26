/**
 * Request/byte count for waiting on a coach reply: the old loop (messages + progress
 * every 1.2 s, whole thread each time) vs startReplyPoller. Fixture: a 40-message
 * thread with two attached 50 KB documents. Run:
 *   pnpm vitest run src/lib/utils/coachReplyPoller.bench.test.ts
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { startReplyPoller, type ReplyProgressEvent } from './coachReplyPoller';

const DOC = 'x'.repeat(50 * 1024);
const thread = Array.from({ length: 40 }, (_, i) => ({
  id: `m${i}`,
  role: i % 2 ? 'ai' : 'user',
  content: `Message ${i} `.repeat(30),
  image_urls: [],
  attachments: i === 10 || i === 24 ? [{ name: `plan${i}.docx`, kind: 'docx', content: DOC }] : [],
  quick_replies: [],
  created_at: new Date(Date.UTC(2026, 0, 1, 0, i)).toISOString()
}));
const userMsg = { ...thread[0], id: 'u', role: 'user', attachments: [], created_at: '2026-01-02T00:00:00.000Z' };
const reply = { ...thread[1], id: 'r', created_at: '2026-01-02T00:00:30.000Z' };
const chip = (m: any) => ({ ...m, attachments: m.attachments.map((a: any) => ({ name: a.name, kind: a.kind })) });
const bytes = (v: unknown) => JSON.stringify(v).length;

type Stats = { requests: number; httpBytes: number; dbBytes: number };

function server(replyAtMs: number, start: number) {
  const stats: Stats = { requests: 0, httpBytes: 0, dbBytes: 0 };
  const rows = () => [...thread, userMsg, ...(Date.now() - start >= replyAtMs ? [reply] : [])];
  return {
    stats,
    /** before: raw attachments selected from the DB, stripped in the API */
    messagesOld() {
      const r = rows();
      stats.requests++;
      stats.dbBytes += bytes(r);
      const body = { status: 'success', messages: r.map(chip) };
      stats.httpBytes += bytes(body);
      return body;
    },
    /** after: name/kind projected in the DB, optional created_at cursor */
    messagesNew(after?: string | null) {
      const r = rows().filter((m) => !after || m.created_at > after).map(chip);
      stats.requests++;
      stats.dbBytes += bytes(r);
      const body = { status: 'success', messages: r };
      stats.httpBytes += bytes(body);
      return body;
    },
    progress(): ReplyProgressEvent[] {
      const done = Date.now() - start >= replyAtMs;
      const events = [{ status: 'started' }, { status: 'context_ready' }, { status: 'thinking', hop: 0 }, ...(done ? [{ status: 'done' }] : [])];
      stats.requests++;
      stats.httpBytes += bytes({ status: 'success', events });
      return events;
    }
  };
}

async function oldLoop(replyAtMs: number): Promise<Stats> {
  const s = server(replyAtMs, Date.now());
  const known = s.messagesOld().messages.length; // baseline after submit
  let done = false;
  const tick = async () => {
    const [res] = await Promise.all([s.messagesOld(), s.progress()]);
    if (res.messages.length > known) done = true;
    else setTimeout(tick, 1200);
  };
  setTimeout(tick, 1200);
  while (!done) await vi.advanceTimersByTimeAsync(100);
  return s.stats;
}

async function newLoop(replyAtMs: number): Promise<Stats> {
  const s = server(replyAtMs, Date.now());
  const shownAfter = thread[thread.length - 1].created_at;
  const base = s.messagesNew(shownAfter).messages;
  const after = base[base.length - 1].created_at;
  let done = false;
  startReplyPoller({
    waitMs: 180_000,
    visibility: null,
    isActive: () => true,
    fetchProgress: async () => s.progress(),
    checkReply: async () => s.messagesNew(after).messages.filter((m) => m.role !== 'user').at(-1) ?? null,
    onReply: () => (done = true),
    onProgress: () => {},
    onTimeout: () => (done = true)
  });
  while (!done) await vi.advanceTimersByTimeAsync(100);
  return s.stats;
}

describe('reply wait benchmark', () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  for (const waitS of [20, 90]) {
    it(`${waitS} s reply wait`, async () => {
      const before = await oldLoop(waitS * 1000);
      const after = await newLoop(waitS * 1000);
      console.log(`[bench] ${waitS}s wait  before ${JSON.stringify(before)}  after ${JSON.stringify(after)}`);
      expect(after.requests).toBeLessThan(before.requests);
      expect(after.httpBytes).toBeLessThan(before.httpBytes);
      expect(after.dbBytes).toBeLessThan(before.dbBytes);
    });
  }
});
