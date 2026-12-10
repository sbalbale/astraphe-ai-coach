import { describe, expect, it } from 'vitest';
import { BarPicker, barIndexAt } from './barPick.svelte';

const ev = (pointerType: string, clientX = 0, pointerId = 1, rect = { left: 0, width: 140 }) =>
	({ pointerType, clientX, pointerId, currentTarget: { getBoundingClientRect: () => rect } }) as unknown as PointerEvent;

describe('barIndexAt', () => {
	it('maps x to an equal-width column, clamped to the row', () => {
		expect(barIndexAt(0, 0, 140, 14)).toBe(0);
		expect(barIndexAt(9.9, 0, 140, 14)).toBe(0);
		expect(barIndexAt(10, 0, 140, 14)).toBe(1);
		expect(barIndexAt(139, 0, 140, 14)).toBe(13);
		expect(barIndexAt(-50, 0, 140, 14)).toBe(0);
		expect(barIndexAt(500, 0, 140, 14)).toBe(13);
		expect(barIndexAt(60, 20, 140, 14)).toBe(4);
	});
});

describe('BarPicker', () => {
	it('mouse: hover previews, click pins, leaving keeps the pin, clicking the pin unpins', () => {
		const p = new BarPicker();
		p.enter(ev('mouse'), 3);
		expect(p.active(13)).toBe(3);
		p.down(ev('mouse'));
		p.click(3);
		expect(p.pinned).toBe(3);
		p.leave(ev('mouse'));
		expect(p.active(13)).toBe(3);
		p.enter(ev('mouse'), 3);
		p.click(3);
		expect(p.pinned).toBeNull();
		expect(p.active(13)).toBe(3); // still previewing under the mouse
		p.leave(ev('mouse'));
		expect(p.active(13)).toBe(13);
	});

	it('mouse: hovering another bar previews it without moving the pin', () => {
		const p = new BarPicker();
		p.click(2);
		p.enter(ev('mouse'), 5);
		expect(p.active(13)).toBe(5);
		p.leave(ev('mouse'));
		expect(p.active(13)).toBe(2);
	});

	it('touch: tap pins, a second tap unpins, hover is ignored', () => {
		const p = new BarPicker();
		p.enter(ev('touch'), 4);
		expect(p.hover).toBeNull();
		p.down(ev('touch', 45));
		p.end(ev('touch', 45));
		p.click(4);
		expect(p.active(13)).toBe(4);
		p.down(ev('touch', 45));
		p.end(ev('touch', 45));
		p.click(4);
		expect(p.active(13)).toBe(13);
	});

	it('touch: a sideways drag scrubs and its closing click does not toggle', () => {
		const p = new BarPicker();
		p.down(ev('touch', 15));
		p.move(ev('touch', 18), 14); // within slop: not a scrub yet
		expect(p.pinned).toBeNull();
		p.move(ev('touch', 75), 14);
		expect(p.pinned).toBe(7);
		p.end(ev('touch', 75));
		p.click(7);
		expect(p.pinned).toBe(7);
	});
});
