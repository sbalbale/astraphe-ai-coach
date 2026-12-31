/**
 * The signed-in user's consent status, loaded once per user per app open (and again after
 * the consent screen or a withdrawal). The layout sends the user to /consent while
 * `needsConsent` is true.
 */
import { getConsentStatus, type ConsentStatus } from '$lib/api/consents';

class ConsentState {
  status = $state<ConsentStatus | null>(null);
  /** The user the status belongs to. */
  userId = $state<string | null>(null);
  loading = $state(false);
  /** The last load failed (offline): don't block the app on it, the server still enforces. */
  failed = $state(false);
  private inflight: Promise<void> | null = null;

  get needsConsent(): boolean {
    return !!this.status && !this.status.complete;
  }

  /** Load for `userId` unless already loaded (or loading) for them. */
  ensure(userId: string | null): Promise<void> {
    if (!userId) {
      this.reset();
      return Promise.resolve();
    }
    if (this.userId === userId && (this.status || this.inflight || this.failed)) return this.inflight ?? Promise.resolve();
    return this.refresh(userId);
  }

  refresh(userId: string | null = this.userId): Promise<void> {
    if (!userId) return Promise.resolve();
    if (this.userId !== userId) this.status = null;
    this.userId = userId;
    this.loading = true;
    const p = getConsentStatus()
      .then((s) => {
        if (this.userId === userId) {
          this.status = s;
          this.failed = false;
        }
      })
      .catch(() => {
        if (this.userId === userId) this.failed = true;
      })
      .finally(() => {
        if (this.inflight === p) this.inflight = null;
        this.loading = false;
      });
    this.inflight = p;
    return p;
  }

  /** Set from a response that already carries the status (grant / withdraw). */
  set(s: ConsentStatus) {
    this.status = s;
    this.failed = false;
  }

  /** A gated request said consent is missing: forget the cached status. */
  markStale() {
    if (this.status) this.status = { ...this.status, complete: false };
  }

  reset() {
    this.status = null;
    this.userId = null;
    this.failed = false;
    this.inflight = null;
  }
}

export const consentStore = new ConsentState();
