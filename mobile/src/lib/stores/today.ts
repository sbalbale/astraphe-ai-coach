/**
 * Today's local date, kept current while the app stays open: a page that reads it from a
 * $derived / effect re-checks the clock every minute and whenever the app comes back to the
 * foreground, so leaving it open overnight doesn't keep yesterday as "Today" (a plain
 * `$derived(new Date())` is computed once and never changes).
 *
 * `date` is the same Date object all day (replaced only when the day changes), so deriveds
 * built on it don't recompute on every tick.
 */
import { createSubscriber } from 'svelte/reactivity';
import { format } from 'date-fns';

const TICK_MS = 60_000;

class Today {
  #date = new Date();
  #str = format(this.#date, 'yyyy-MM-dd');

  #subscribe = createSubscriber((update) => {
    const timer = setInterval(update, TICK_MS);
    const onVisible = () => {
      if (document.visibilityState === 'visible') update();
    };
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      clearInterval(timer);
      document.removeEventListener('visibilitychange', onVisible);
    };
  });

  #check(): void {
    this.#subscribe();
    const now = new Date();
    const str = format(now, 'yyyy-MM-dd');
    if (str !== this.#str) {
      this.#str = str;
      this.#date = now;
    }
  }

  /** A Date within today (the moment the day was first seen); the same object until midnight. */
  get date(): Date {
    this.#check();
    return this.#date;
  }

  /** Today as YYYY-MM-DD (local). */
  get str(): string {
    this.#check();
    return this.#str;
  }
}

export const today = new Today();
