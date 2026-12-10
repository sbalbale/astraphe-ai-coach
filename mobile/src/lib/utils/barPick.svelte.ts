/**
 * Selection for a row of tappable bars (/readiness "Last 14 days", phone /trends "Weekly TSS").
 *
 * - Mouse: hovering previews a bar; a click pins it (it stays after the mouse leaves);
 *   clicking the pinned bar unpins it.
 * - Touch / pen: a tap pins (a second tap on the same bar unpins); dragging sideways across
 *   the row scrubs from bar to bar, so a narrow bar doesn't need to be hit exactly. The row
 *   should be `touch-action: pan-y`, so a vertical swipe still scrolls the page.
 */

/** Index of the bar under `x` in a row of `n` equal columns starting at `left`. */
export function barIndexAt(x: number, left: number, width: number, n: number): number {
	if (n <= 0) return 0;
	const f = (x - left) / Math.max(width, 1);
	return Math.max(0, Math.min(n - 1, Math.floor(f * n)));
}

/** Sideways travel (px) before a touch counts as a scrub rather than a tap. */
const SCRUB_SLOP = 8;

export class BarPicker {
	/** The clicked / tapped bar; null shows the default (usually the latest). */
	pinned = $state<number | null>(null);
	/** The bar under the mouse (preview only). */
	hover = $state<number | null>(null);

	private touchId: number | null = null;
	private startX = 0;
	private scrubbed = false;

	/** The bar to show: the hovered one, else the pinned one, else `fallback`. */
	active(fallback: number): number {
		return this.hover ?? this.pinned ?? fallback;
	}

	reset(): void {
		this.pinned = null;
		this.hover = null;
	}

	/** A bar's click (mouse, touch tap or keyboard). */
	click(i: number): void {
		if (this.scrubbed) {
			// The click that ends a scrub isn't a tap: keep what the scrub picked.
			this.scrubbed = false;
			return;
		}
		this.pinned = this.pinned === i ? null : i;
	}

	enter(e: PointerEvent, i: number): void {
		if (e.pointerType === 'mouse') this.hover = i;
	}

	leave(e: PointerEvent): void {
		if (e.pointerType === 'mouse') this.hover = null;
	}

	// ---- row handlers (on the element that holds the bars) ----
	down = (e: PointerEvent): void => {
		this.scrubbed = false;
		if (e.pointerType === 'mouse') return;
		this.touchId = e.pointerId;
		this.startX = e.clientX;
	};

	move = (e: PointerEvent, n: number): void => {
		if (e.pointerType === 'mouse' || e.pointerId !== this.touchId) return;
		if (!this.scrubbed && Math.abs(e.clientX - this.startX) < SCRUB_SLOP) return;
		this.scrubbed = true;
		const r = (e.currentTarget as HTMLElement).getBoundingClientRect();
		this.pinned = barIndexAt(e.clientX, r.left, r.width, n);
	};

	end = (e: PointerEvent): void => {
		if (e.pointerId !== this.touchId) return;
		this.touchId = null;
		// A scrub's closing click (if the browser sends one) comes right after the lift;
		// don't let the flag swallow a later keyboard click.
		if (this.scrubbed) setTimeout(() => (this.scrubbed = false), 400);
	};
}
