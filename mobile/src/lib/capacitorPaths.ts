/**
 * Capacitor's native bridge serves local files under `/_capacitor_file_/…` (and reserves the
 * rest of `/_capacitor…`) on the app's own origin. Nothing in the app links there, so a
 * same-origin link or navigation into that prefix only ever comes from untrusted content
 * (e.g. coach output). See GHSA-rvm3-566m-v7fv.
 *
 * Checks the path the browser would actually request: relative forms, `.`/`..` segments,
 * backslashes, repeated slashes, any letter case and percent-encoding (`/%5Fcapacitor`,
 * double-encoded too) are all normalised first.
 */
export function isCapacitorInternalPath(href: string): boolean {
	if (typeof href !== 'string') return false;
	let pathname: string;
	try {
		pathname = new URL(href.trim(), 'https://app.invalid/').pathname;
	} catch {
		return false;
	}
	let p = pathname;
	for (let i = 0; i < 5; i++) {
		let next: string;
		try {
			next = decodeURIComponent(p);
		} catch {
			// Malformed escapes: decode what we can so `%5F` next to a stray `%` still counts.
			next = p.replace(/%([0-9a-f]{2})/gi, (_, h: string) => String.fromCharCode(parseInt(h, 16)));
		}
		if (next === p) break;
		p = next;
	}
	// Re-resolve after decoding (encoded dot segments / slashes), then collapse `//` and `\`.
	try {
		p = new URL(p.replace(/\\/g, '/').replace(/^\/+/, '/'), 'https://app.invalid/').pathname;
	} catch {
		// keep p
	}
	p = p.replace(/\\/g, '/').replace(/\/{2,}/g, '/').toLowerCase();
	return p.startsWith('/_capacitor');
}

