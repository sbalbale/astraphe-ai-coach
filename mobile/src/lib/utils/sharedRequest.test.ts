import { describe, expect, it, vi } from 'vitest';
import { sharedRequest } from './sharedRequest';

describe('sharedRequest', () => {
  it('sends one request for callers that ask while it is in flight', async () => {
    const map = new Map<string, Promise<number>>();
    let resolve!: (v: number) => void;
    const run = vi.fn(() => new Promise<number>((r) => (resolve = r)));
    const a = sharedRequest(map, 'k', run);
    const b = sharedRequest(map, 'k', run);
    expect(a).toBe(b);
    resolve(7);
    expect(await a).toBe(7);
    expect(await b).toBe(7);
    expect(run).toHaveBeenCalledTimes(1);
  });

  it('asks again once the request has settled, also after a failure', async () => {
    const map = new Map<string, Promise<number>>();
    const fail = vi.fn(() => Promise.reject(new Error('x')));
    await expect(sharedRequest(map, 'k', fail)).rejects.toThrow('x');
    expect(map.size).toBe(0);
    const ok = vi.fn(async () => 1);
    expect(await sharedRequest(map, 'k', ok)).toBe(1);
    expect(ok).toHaveBeenCalledTimes(1);
  });

  it('keeps keys apart', async () => {
    const map = new Map<string, Promise<string>>();
    const run = vi.fn(async () => 'v');
    await Promise.all([sharedRequest(map, 'a', run), sharedRequest(map, 'b', run)]);
    expect(run).toHaveBeenCalledTimes(2);
  });
});
