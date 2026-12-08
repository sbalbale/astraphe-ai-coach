import { describe, expect, it } from 'vitest';
import { placePopover } from './anchoredPopover';

const vp = { width: 390, height: 844 };
const anchorAt = (top: number, left = 16, width = 200, height = 40) => ({
  top,
  bottom: top + height,
  left,
  right: left + width,
  width
});

describe('placePopover', () => {
  it('opens below the trigger when it fits', () => {
    const p = placePopover(anchorAt(100), { width: 200, height: 160 }, vp);
    expect(p.side).toBe('below');
    expect(p.top).toBe(148);
    expect(p.left).toBe(16);
  });

  it('flips above when there is not enough room below (e.g. near the phone bottom nav)', () => {
    const p = placePopover(anchorAt(700), { width: 200, height: 160 }, vp);
    expect(p.side).toBe('above');
    expect(p.top).toBe(700 - 8 - 160);
    expect(p.top).toBeGreaterThanOrEqual(8);
  });

  it('caps the height to the larger side when neither fits', () => {
    const p = placePopover(anchorAt(400), { width: 200, height: 900 }, vp);
    expect(p.side).toBe('below');
    expect(p.maxHeight).toBe(844 - 440 - 8 - 8);
  });

  it('keeps the popover inside the viewport horizontally', () => {
    expect(placePopover(anchorAt(100, 300, 60), { width: 300, height: 100 }, vp).left).toBe(390 - 8 - 300);
    expect(placePopover(anchorAt(100, 0, 60), { width: 300, height: 100 }, vp, 'right').left).toBe(8);
    expect(placePopover(anchorAt(100, 100, 200), { width: 100, height: 100 }, vp, 'center').left).toBe(150);
  });
});
