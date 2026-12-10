/**
 * One request per key while it is in flight: callers asking for the same key before it settles
 * share its promise. The promise is stored before anything is awaited, so an effect that re-runs
 * (a store refresh, a navigation epoch) while the request is out doesn't send it again. The entry
 * is dropped when it settles, so a later call (Retry, a new visit) asks the server afresh.
 */
export function sharedRequest<T>(inFlight: Map<string, Promise<T>>, key: string, run: () => Promise<T>): Promise<T> {
  const existing = inFlight.get(key);
  if (existing) return existing;
  const p: Promise<T> = run().finally(() => {
    if (inFlight.get(key) === p) inFlight.delete(key);
  });
  inFlight.set(key, p);
  return p;
}
