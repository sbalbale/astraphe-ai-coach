/**
 * After an overlay closes, focus normally returns to the control that opened it. When that
 * control is gone (the layout switched between phone and wide while the overlay was open),
 * focus would land on <body>. This moves it to the new layout's matching trigger, found by
 * `selector`, or else to the page's main heading.
 */
export function ensureFocusAfterClose(selector: string, delayMs = 400): void {
	if (typeof document === 'undefined') return;
	// Run after the overlay's outro, when its own focus restore has happened.
	setTimeout(() => {
		const a = document.activeElement as HTMLElement | null;
		if (a && a !== document.body && a.isConnected) return;
		const visible = (el: HTMLElement) => el.isConnected && el.getClientRects().length > 0;
		const trigger = [...document.querySelectorAll<HTMLElement>(selector)].find(visible);
		const target = trigger ?? [...document.querySelectorAll<HTMLElement>('main h1, h1')].find(visible);
		if (!target) return;
		if (!trigger && !target.hasAttribute('tabindex')) target.setAttribute('tabindex', '-1');
		target.focus({ preventScroll: true });
	}, delayMs);
}
