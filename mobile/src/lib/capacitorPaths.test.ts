import { describe, expect, it } from 'vitest';
import { isCapacitorInternalPath } from './capacitorPaths';

describe('isCapacitorInternalPath', () => {
	it.each([
		'/_capacitor_file_/var/mobile/Containers/Data/secret.db',
		'/_capacitor',
		'/_CAPACITOR_FILE_/x',
		'/_Capacitor_File_/x',
		'/%5Fcapacitor_file_/x',
		'/%5fCapacitor_file_/x',
		'/%255Fcapacitor_file_/x',
		'/_%63apacitor_file_/x',
		'/./_capacitor_file_/x',
		'/plan/../_capacitor_file_/x',
		'/plan/%2e%2e/_capacitor_file_/x',
		'/%2F_capacitor_file_/x',
		'\\_capacitor_file_/x',
		'  /_capacitor_file_/x',
		'_capacitor_file_/x',
		'capacitor://localhost/_capacitor_file_/x',
		'https://localhost/_capacitor_file_/x'
	])('flags %s', (href) => {
		expect(isCapacitorInternalPath(href)).toBe(true);
	});

	it.each(['/', '/plan', '/coach?q=/_capacitor_file_/x', '/coach#/_capacitor', '/settings/capacitor', '/capacitor_file_', 'https://example.com/docs'])(
		'allows %s',
		(href) => {
			expect(isCapacitorInternalPath(href)).toBe(false);
		}
	);
});
