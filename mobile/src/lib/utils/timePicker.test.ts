import { describe, expect, it } from 'vitest';
import { hourLabel, timeLabel } from './timePicker';

describe('TimePicker labels', () => {
	it('keeps 24-hour labels as they are', () => {
		expect(hourLabel('00', false)).toBe('00');
		expect(timeLabel('22', '05', false)).toBe('22:05');
	});
	it('shows 12-hour labels with AM / PM', () => {
		expect(hourLabel('00', true)).toBe('12 AM');
		expect(hourLabel('09', true)).toBe('9 AM');
		expect(hourLabel('12', true)).toBe('12 PM');
		expect(hourLabel('22', true)).toBe('10 PM');
		expect(timeLabel('00', '30', true)).toBe('12:30 AM');
		expect(timeLabel('06', '30', true)).toBe('6:30 AM');
		expect(timeLabel('22', '00', true)).toBe('10:00 PM');
	});
});
