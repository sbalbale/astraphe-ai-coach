/** Privacy → Download my data / Coach chats / Coach memories (compliance U5). */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { ApiError } from '$lib/apiError';

const api = vi.hoisted(() => ({
  requestAccountExport: vi.fn(),
  getExportDownload: vi.fn(),
  openExportDownload: vi.fn(),
  listCoachMemories: vi.fn(),
  deleteCoachMemory: vi.fn(),
  listCoachChats: vi.fn(),
  getCoachChatMessages: vi.fn(),
  deleteCoachChat: vi.fn()
}));
vi.mock('$lib/api/accountData', () => ({
  ...api,
  maskEmail: (e: string) => `${e.slice(0, 1)}•••${e.slice(e.indexOf('@'))}`,
  MEMORY_PAGE: 2,
  CHAT_MESSAGE_LIMIT: 3
}));

const pageState = vi.hoisted(() => ({ url: new URL('http://localhost/profile/privacy/export') }));
vi.mock('$app/state', () => ({ page: pageState }));
const navToMock = vi.hoisted(() => vi.fn());
vi.mock('$lib/nav', () => ({ navTo: navToMock, backTo: vi.fn() }));

const confirmMock = vi.hoisted(() => vi.fn(async () => true));
vi.mock('$lib/confirm', () => ({ confirm: confirmMock }));

const auth = vi.hoisted(() => ({
  signInWithPassword: vi.fn(async () => ({ error: null })),
  signInWithOtp: vi.fn(async () => ({ error: null })),
  verifyOtp: vi.fn(async () => ({ error: null }))
}));
vi.mock('$lib/supabase', () => ({ supabase: { auth } }));
vi.mock('$lib/stores/authStore.svelte', () => ({
  authStore: { user: { id: 'u1', email: 'runner@example.com', app_metadata: { provider: 'email', providers: ['email'] }, identities: [{ provider: 'email' }] } }
}));

import ExportPage from './export/+page.svelte';
import MemoriesPage from './memories/+page.svelte';
import ChatsPage from './chats/+page.svelte';

const REAUTH = "Confirm it's you again to continue.";
let mounted: ReturnType<typeof mount>[] = [];

function render(Component: any) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  mounted.push(mount(Component, { target, props: {} }));
  flushSync();
  return target;
}

async function settle() {
  for (let i = 0; i < 8; i++) {
    await Promise.resolve();
    flushSync();
  }
}

function byText(el: HTMLElement, sel: string, text: string) {
  return [...el.querySelectorAll(sel)].find((b) => b.textContent?.includes(text)) as HTMLButtonElement | undefined;
}

beforeEach(() => {
  Object.values(api).forEach((f) => f.mockReset());
  pageState.url = new URL('http://localhost/profile/privacy/export');
  navToMock.mockReset();
  confirmMock.mockClear();
  auth.signInWithPassword.mockClear();
});

afterEach(() => {
  mounted.forEach((m) => unmount(m));
  mounted = [];
  document.body.innerHTML = '';
});

function submitForm(el: HTMLElement) {
  el.querySelector('form')!.dispatchEvent(new Event('submit', { cancelable: true }));
}

describe('Download my data: asking for it', () => {
  it('explains the email before asking', () => {
    const el = render(ExportPage);
    expect(el.textContent).toContain("We'll put together a copy of everything we hold about you");
    expect(el.textContent).toContain('The link works for 7 days');
    expect(el.textContent).toContain('companies that receive or send your data');
    const submit = el.querySelector('button[type="submit"]') as HTMLButtonElement;
    expect(submit.textContent).toContain('Email me my data');
    expect(submit.disabled).toBe(false);
    expect(el.querySelector('[role="status"]')).toBeNull();
  });

  it('says it is on its way, with the email masked', async () => {
    api.requestAccountExport.mockResolvedValue({ status: 'queued', jobId: 'j1' });
    const el = render(ExportPage);
    submitForm(el);
    await settle();
    expect(api.requestAccountExport).toHaveBeenCalledOnce();
    expect(el.querySelector('[role="status"]')?.textContent).toContain("On its way. We'll email r•••@example.com when it's ready.");
    expect(el.textContent).not.toContain('runner@example.com when');
    expect((el.querySelector('button[type="submit"]') as HTMLButtonElement).disabled).toBe(true);
  });

  it('asks for the password when the session is old, then retries', async () => {
    api.requestAccountExport
      .mockRejectedValueOnce(new ApiError(REAUTH, 401))
      .mockResolvedValueOnce({ status: 'queued', jobId: 'j1' });
    const el = render(ExportPage);
    submitForm(el);
    await settle();
    const pw = el.querySelector('input[type="password"]') as HTMLInputElement;
    expect(pw).toBeTruthy();
    expect(el.textContent).toContain("confirm it's you");
    const submit = el.querySelector('button[type="submit"]') as HTMLButtonElement;
    expect(submit.disabled).toBe(true);

    pw.value = 'hunter22';
    pw.dispatchEvent(new Event('input'));
    flushSync();
    expect(submit.disabled).toBe(false);
    submitForm(el);
    await settle();
    expect(auth.signInWithPassword).toHaveBeenCalledWith({ email: 'runner@example.com', password: 'hunter22' });
    expect(api.requestAccountExport).toHaveBeenCalledTimes(2);
    expect(el.textContent).toContain('On its way.');
  });

  it('shows the once-a-day limit', async () => {
    api.requestAccountExport.mockRejectedValue(
      new ApiError("You've already asked for your data in the last 24 hours. Use the link in that email, or ask again after January 2 at 3:00 PM UTC.", 429)
    );
    const el = render(ExportPage);
    submitForm(el);
    await settle();
    expect(el.querySelector('[role="status"]')?.textContent).toContain('last 24 hours');
    expect(el.querySelector('[role="alert"]')).toBeNull();
    expect((el.querySelector('button[type="submit"]') as HTMLButtonElement).disabled).toBe(true);
  });

  it('shows an export already in progress', async () => {
    api.requestAccountExport.mockRejectedValue(
      new ApiError("We're already putting your data together. We'll email you when it's ready.", 409)
    );
    const el = render(ExportPage);
    submitForm(el);
    await settle();
    const status = el.querySelector('[role="status"]')?.textContent ?? '';
    expect(status).toContain('already putting your data together');
    expect(status).toContain('r•••@example.com');
  });

  it('shows other errors as an alert', async () => {
    api.requestAccountExport.mockRejectedValue(new ApiError("Couldn't start preparing your data. Try again later.", 500));
    const el = render(ExportPage);
    submitForm(el);
    await settle();
    expect(el.querySelector('[role="alert"]')?.textContent).toContain("Couldn't start preparing");
    expect((el.querySelector('button[type="submit"]') as HTMLButtonElement).disabled).toBe(false);
  });
});

describe('Download my data: the emailed link', () => {
  beforeEach(() => {
    pageState.url = new URL('http://localhost/profile/privacy/export?job=j1');
  });

  function downloadButton(el: HTMLElement) {
    return byText(el, 'button', 'Download')!;
  }

  it('shows a Download button that opens a fresh link', async () => {
    api.getExportDownload.mockResolvedValue({ url: 'https://db.example/sign/x?token=t', filename: 'd.zip', expiresIn: 300, expiresAt: null });
    api.openExportDownload.mockResolvedValue(undefined);
    const el = render(ExportPage);
    expect(el.querySelector('form')).toBeNull();
    expect(el.textContent).not.toContain('Email me my data');
    downloadButton(el).click();
    await settle();
    expect(api.getExportDownload).toHaveBeenCalledWith('j1');
    expect(api.openExportDownload).toHaveBeenCalledWith('https://db.example/sign/x?token=t');
    expect(el.querySelector('[role="status"]')?.textContent).toContain('Your download has started');
    expect(api.requestAccountExport).not.toHaveBeenCalled();
  });

  it('says when the link has expired and offers a new copy', async () => {
    api.getExportDownload.mockRejectedValue(new ApiError('This download has expired. Ask for your data again.', 410));
    const el = render(ExportPage);
    downloadButton(el).click();
    await settle();
    expect(el.querySelector('[role="status"]')?.textContent).toContain('This download has expired');
    expect(api.openExportDownload).not.toHaveBeenCalled();
    byText(el, 'button', 'Ask for a new copy')!.click();
    expect(navToMock).toHaveBeenCalledWith('/profile/privacy/export');
  });

  it('says when the export is not ready yet', async () => {
    api.getExportDownload.mockRejectedValue(new ApiError("Your data isn't ready yet. We'll email you when it is.", 409));
    const el = render(ExportPage);
    downloadButton(el).click();
    await settle();
    expect(el.querySelector('[role="status"]')?.textContent).toContain("isn't ready yet");
    expect(byText(el, 'button', 'Download')).toBeTruthy();
  });

  it('says when the link is not found for this account', async () => {
    api.getExportDownload.mockRejectedValue(new ApiError("We couldn't find that download. Ask for your data again.", 404));
    const el = render(ExportPage);
    downloadButton(el).click();
    await settle();
    expect(el.querySelector('[role="status"]')?.textContent).toContain('signed in to the account that asked for it');
  });
});

describe('Coach memories', () => {
  it('lists memories and deletes one after confirming', async () => {
    api.listCoachMemories.mockResolvedValue([
      { id: 'm1', content: 'Left knee surgery in 2024', memory_type: 'note', created_at: '2026-12-01T00:00:00Z' },
      { id: 'm2', content: 'Boston Marathon', memory_type: 'race', event_date: '2027-04-19', created_at: '2026-12-02T00:00:00Z' }
    ]);
    api.deleteCoachMemory.mockResolvedValue(undefined);
    const el = render(MemoriesPage);
    await settle();
    expect(el.textContent).toContain('Left knee surgery in 2024');
    expect(el.textContent).toContain('Race');
    (el.querySelector('button[aria-label="Delete memory: Left knee surgery in 2024"]') as HTMLButtonElement).click();
    await settle();
    expect(confirmMock).toHaveBeenCalledOnce();
    expect(api.deleteCoachMemory).toHaveBeenCalledWith('m1');
    expect(el.textContent).not.toContain('Left knee surgery in 2024');
    expect(el.textContent).toContain('Boston Marathon');
  });

  it('keeps the memory when deletion is cancelled', async () => {
    api.listCoachMemories.mockResolvedValue([{ id: 'm1', content: 'knee', memory_type: 'note', created_at: '2026-12-01T00:00:00Z' }]);
    confirmMock.mockResolvedValueOnce(false);
    const el = render(MemoriesPage);
    await settle();
    (el.querySelector('button[aria-label="Delete memory: knee"]') as HTMLButtonElement).click();
    await settle();
    expect(api.deleteCoachMemory).not.toHaveBeenCalled();
    expect(el.textContent).toContain('knee');
  });

  it('says when there is nothing saved', async () => {
    api.listCoachMemories.mockResolvedValue([]);
    const el = render(MemoriesPage);
    await settle();
    expect(el.querySelector('[data-testid="memories-empty"]')).toBeTruthy();
  });
});

describe('Coach memories paging', () => {
  it('loads the next page when the first one is full', async () => {
    api.listCoachMemories
      .mockResolvedValueOnce([
        { id: 'm1', content: 'one', memory_type: 'note', created_at: '2026-12-01T00:00:00Z' },
        { id: 'm2', content: 'two', memory_type: 'note', created_at: '2026-12-01T00:00:00Z' }
      ])
      .mockResolvedValueOnce([{ id: 'm3', content: 'three', memory_type: 'note', created_at: '2026-12-01T00:00:00Z' }]);
    const el = render(MemoriesPage);
    await settle();
    byText(el, 'button', 'Show more')!.click();
    await settle();
    expect(api.listCoachMemories).toHaveBeenLastCalledWith(2);
    expect(el.textContent).toContain('three');
    expect(byText(el, 'button', 'Show more')).toBeUndefined();
  });
});

describe('Coach chats', () => {
  it('pages to older chats', async () => {
    api.listCoachChats
      .mockResolvedValueOnce({ chats: [{ id: 'c1', title: 'New', created_at: '2026-12-02T00:00:00Z', updated_at: null }], next: 80 })
      .mockResolvedValueOnce({ chats: [{ id: 'c9', title: 'Old', created_at: '2025-01-01T00:00:00Z', updated_at: null }], next: null });
    const el = render(ChatsPage);
    await settle();
    byText(el, 'button', 'Show older chats')!.click();
    await settle();
    expect(api.listCoachChats).toHaveBeenLastCalledWith(80);
    expect(el.textContent).toContain('Old');
    expect(byText(el, 'button', 'Show older chats')).toBeUndefined();
  });

  it('says when a long chat is cut short', async () => {
    api.listCoachChats.mockResolvedValue({ chats: [{ id: 'c1', title: 'Long', created_at: '2026-12-02T00:00:00Z', updated_at: null }], next: null });
    api.getCoachChatMessages.mockResolvedValue(
      [1, 2, 3].map((i) => ({ id: `x${i}`, role: 'user', content: `m${i}`, created_at: '2026-12-01T00:00:00Z' }))
    );
    const el = render(ChatsPage);
    await settle();
    byText(el, 'button', 'Long')!.click();
    await settle();
    expect(el.textContent).toContain('The whole chat is in Download my data');
  });

  it('opens a chat read-only and deletes another', async () => {
    api.listCoachChats.mockResolvedValue({
      chats: [
        { id: 'c1', title: 'Knee pain', created_at: '2026-12-01T00:00:00Z', updated_at: null },
        { id: 'c2', title: 'Race plan', created_at: '2026-12-02T00:00:00Z', updated_at: null }
      ],
      next: null
    });
    api.getCoachChatMessages.mockResolvedValue([
      { id: 'x1', role: 'user', content: 'My knee hurts', created_at: '2026-12-01T00:00:00Z' },
      { id: 'x2', role: 'ai', content: 'Ease off for a few days.', created_at: '2026-12-01T00:01:00Z' }
    ]);
    api.deleteCoachChat.mockResolvedValue(undefined);
    const el = render(ChatsPage);
    await settle();
    byText(el, 'button', 'Knee pain')!.click();
    await settle();
    expect(api.getCoachChatMessages).toHaveBeenCalledWith('c1');
    expect(el.textContent).toContain('Ease off for a few days.');
    expect(el.querySelector('textarea, input')).toBeNull();

    (el.querySelector('button[aria-label="Delete chat: Race plan"]') as HTMLButtonElement).click();
    await settle();
    expect(api.deleteCoachChat).toHaveBeenCalledWith('c2');
    expect(el.textContent).not.toContain('Race plan');
  });

  it('shows an error when deleting fails and keeps the chat', async () => {
    api.listCoachChats.mockResolvedValue({ chats: [{ id: 'c1', title: 'Knee pain', created_at: '2026-12-01T00:00:00Z', updated_at: null }], next: null });
    api.deleteCoachChat.mockRejectedValue(new ApiError("Couldn't delete that chat. Try again.", 500));
    const el = render(ChatsPage);
    await settle();
    (el.querySelector('button[aria-label="Delete chat: Knee pain"]') as HTMLButtonElement).click();
    await settle();
    expect(el.textContent).toContain("Couldn't delete that chat");
    expect(el.textContent).toContain('Knee pain');
  });
});
