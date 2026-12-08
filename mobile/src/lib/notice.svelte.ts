/**
 * App-wide one-line notice (rendered by NoticeHost in the root layout). For a failed action
 * that has no form or panel of its own to show the error in, e.g. a delete from a list:
 *
 *   try {
 *     await athleteStore.deleteWorkout(id);
 *   } catch (e) {
 *     notice.error(errorMessage(e, "Couldn't delete the workout. Try again."));
 *   }
 *
 * Prefer an inline error (FormAlert, a red line under the button) when the action lives in a
 * form, sheet or modal that stays open.
 */
class NoticeState {
  current = $state<{ id: number; message: string; tone: 'error' | 'info' } | null>(null);
  private timer: ReturnType<typeof setTimeout> | null = null;
  private seq = 0;

  /** Show an error for 6 s (replaces any notice already showing). */
  error(message: string) {
    this.show(message, 'error');
  }

  /** Show a neutral confirmation for 6 s. */
  info(message: string) {
    this.show(message, 'info');
  }

  dismiss() {
    if (this.timer) clearTimeout(this.timer);
    this.timer = null;
    this.current = null;
  }

  private show(message: string, tone: 'error' | 'info') {
    if (this.timer) clearTimeout(this.timer);
    this.current = { id: ++this.seq, message, tone };
    this.timer = setTimeout(() => this.dismiss(), 6000);
  }
}

export const notice = new NoticeState();
