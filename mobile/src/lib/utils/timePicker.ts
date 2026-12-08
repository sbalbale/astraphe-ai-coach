/** Labels for TimePicker: the value is always HH:MM (24 h); a 12-hour athlete sees "10:30 PM". */

/** "22" -> "10 PM" (12 h) or "22" (24 h). */
export function hourLabel(hh: string, hour12: boolean): string {
	if (!hour12) return hh;
	const h = Number(hh);
	return `${h % 12 === 0 ? 12 : h % 12} ${h < 12 ? 'AM' : 'PM'}`;
}

/** "22", "05" -> "10:05 PM" (12 h) or "22:05" (24 h). */
export function timeLabel(hh: string, mm: string, hour12: boolean): string {
	if (!hour12) return `${hh}:${mm}`;
	const h = Number(hh);
	return `${h % 12 === 0 ? 12 : h % 12}:${mm} ${h < 12 ? 'AM' : 'PM'}`;
}
