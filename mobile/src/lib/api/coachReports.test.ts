import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('$lib/apiAuth', () => ({
  getAuthHeaders: async (extra: Record<string, string> = {}) => ({ Authorization: 'Bearer t', ...extra })
}));

import { isReportableMessageId, reportCoachMessage, REPORT_NOTE_MAX, REPORT_REASONS } from './coachReports';
import { ApiError } from '$lib/apiError';

const ID = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee';

let fetchMock: ReturnType<typeof vi.fn>;
beforeEach(() => {
  fetchMock = vi.fn();
  vi.stubGlobal('fetch', fetchMock);
});
afterEach(() => vi.unstubAllGlobals());

describe('isReportableMessageId', () => {
  it('accepts server UUIDs only', () => {
    expect(isReportableMessageId(ID)).toBe(true);
    expect(isReportableMessageId('local-greeting')).toBe(false);
    expect(isReportableMessageId('local-user-123')).toBe(false);
    expect(isReportableMessageId(undefined)).toBe(false);
  });
});

describe('REPORT_REASONS', () => {
  it('matches the backend enum', () => {
    expect(REPORT_REASONS.map((r) => r.value)).toEqual(['inaccurate', 'unsafe', 'offensive', 'other']);
  });
});

describe('reportCoachMessage', () => {
  it('posts the reason and trimmed note', async () => {
    fetchMock.mockResolvedValue({ ok: true, status: 201, json: async () => ({ status: 'success' }) });
    await reportCoachMessage(ID, 'unsafe', '  bad advice  ');
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toMatch(new RegExp(`/v1/coach/messages/${ID}/report$`));
    expect(init.method).toBe('POST');
    expect(init.headers).toMatchObject({ Authorization: 'Bearer t', 'Content-Type': 'application/json' });
    expect(JSON.parse(init.body)).toEqual({ reason: 'unsafe', note: 'bad advice' });
  });

  it('omits an empty note and caps a long one', async () => {
    fetchMock.mockResolvedValue({ ok: true, status: 201, json: async () => ({}) });
    await reportCoachMessage(ID, 'other', '   ');
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({ reason: 'other' });
    await reportCoachMessage(ID, 'other', 'x'.repeat(REPORT_NOTE_MAX + 50));
    expect(JSON.parse(fetchMock.mock.calls[1][1].body).note).toHaveLength(REPORT_NOTE_MAX);
  });

  it('refuses a local id without calling the server', async () => {
    await expect(reportCoachMessage('local-greeting', 'other')).rejects.toBeInstanceOf(ApiError);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('throws the server detail on failure', async () => {
    fetchMock.mockResolvedValue({
      ok: false,
      status: 429,
      headers: new Headers(),
      text: async () => JSON.stringify({ detail: 'Too many reports. Try again later.' })
    });
    await expect(reportCoachMessage(ID, 'unsafe')).rejects.toMatchObject({ status: 429, message: 'Too many reports. Try again later.' });
  });

  it('throws the offline message when fetch fails', async () => {
    fetchMock.mockRejectedValue(new TypeError('network'));
    await expect(reportCoachMessage(ID, 'unsafe')).rejects.toMatchObject({ status: 0 });
  });
});
