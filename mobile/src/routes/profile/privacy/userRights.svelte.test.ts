/** Privacy → Download my data / Coach chats / Coach memories (compliance U5). */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import { ApiError } from '$lib/apiError';

const api = vi.hoisted(() => ({
  downloadAccountExport: vi.fn(),
  saveExport: vi.fn(),
  listCoachMemories: vi.fn(),
  deleteCoachMemory: vi.fn(),
  listCoachChats: vi.fn(),
  getCoachChatMessages: vi.fn(),
  deleteCoachChat: vi.fn()
}));
vi.mock('$lib/api/accountData', () => ({ ...api, MEMORY_PAGE: 2, CHAT_MESSAGE_LIMIT: 3 }));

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
  confirmMock.mockClear();
  auth.signInWithPassword.mockClear();
});

afterEach(() => {
  mounted.forEach((m) => unmount(m));
  mounted = [];
  document.body.innerHTML = '';
});

describe('Download my data', () => {
  it('downloads straight away with a recent session', async () => {
    api.downloadAccountExport.mockResolvedValue({ blob: new Blob(['PK']), filename: 'astraphe-data.zip' });
    api.saveExport.mockResolvedValue('downloaded');
    const el = render(ExportPage);
    expect(el.textContent).toContain('companies that receive or send your data');
    el.querySelector('form')!.dispatchEvent(new Event('submit', { cancelable: true }));
    await settle();
    expect(api.downloadAccountExport).toHaveBeenCalledOnce();
    expect(api.saveExport).toHaveBeenCalledWith(expect.any(Blob), 'astraphe-data.zip');
    expect(el.querySelector('[role="status"]')?.textContent).toContain('Downloading astraphe-data.zip');
  });

  it('asks for the password when the session is old, then retries', async () => {
    api.downloadAccountExport
      .mockRejectedValueOnce(new ApiError(REAUTH, 401))
      .mockResolvedValueOnce({ blob: new Blob(['PK']), filename: 'd.zip' });
    api.saveExport.mockResolvedValue('downloaded');
    const el = render(ExportPage);
    el.querySelector('form')!.dispatchEvent(new Event('submit', { cancelable: true }));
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
    el.querySelector('form')!.dispatchEvent(new Event('submit', { cancelable: true }));
    await settle();
    expect(auth.signInWithPassword).toHaveBeenCalledWith({ email: 'runner@example.com', password: 'hunter22' });
    expect(api.downloadAccountExport).toHaveBeenCalledTimes(2);
    expect(api.saveExport).toHaveBeenCalledOnce();
  });

  it('shows the daily limit message', async () => {
    api.downloadAccountExport.mockRejectedValue(new ApiError('You can download your data twice a day. Try again tomorrow.', 429));
    const el = render(ExportPage);
    el.querySelector('form')!.dispatchEvent(new Event('submit', { cancelable: true }));
    await settle();
    expect(el.textContent).toContain('twice a day');
  });

  it('saves the same zip again after the share sheet was closed, without another download', async () => {
    api.downloadAccountExport.mockResolvedValue({ blob: new Blob(['PK']), filename: 'd.zip' });
    api.saveExport.mockResolvedValueOnce('cancelled').mockResolvedValueOnce('shared');
    const el = render(ExportPage);
    el.querySelector('form')!.dispatchEvent(new Event('submit', { cancelable: true }));
    await settle();
    el.querySelector('form')!.dispatchEvent(new Event('submit', { cancelable: true }));
    await settle();
    expect(api.downloadAccountExport).toHaveBeenCalledOnce();
    expect(api.saveExport).toHaveBeenCalledTimes(2);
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
