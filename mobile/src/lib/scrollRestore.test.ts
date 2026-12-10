import { describe, expect, it } from 'vitest';
import { isNewScreen } from './scrollRestore';

const u = (p: string) => new URL(p, 'http://x');

describe('isNewScreen', () => {
  it('a different page starts at the top', () => {
    expect(isNewScreen(u('/heart-rate'), u('/training'))).toBe(true);
  });
  it('opening or closing a workout detail is a new screen', () => {
    expect(isNewScreen(u('/training'), u('/training?workout_id=1'))).toBe(true);
    expect(isNewScreen(u('/training?workout_id=1'), u('/training?workout_id=2'))).toBe(true);
  });
  it('other query changes on the same page keep the position', () => {
    expect(isNewScreen(u('/plan?view=week'), u('/plan?view=month'))).toBe(false);
    expect(isNewScreen(u('/training?workout_id=1&tab=laps'), u('/training?workout_id=1'))).toBe(false);
  });
});
