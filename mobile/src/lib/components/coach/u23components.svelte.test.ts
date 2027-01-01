import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import AiDisclaimer from './AiDisclaimer.svelte';
import ReportReplyButton from './ReportReplyButton.svelte';
import HealthEstimateNote from '$lib/components/HealthEstimateNote.svelte';
import HealthAiAcknowledgement from '$lib/components/onboarding/HealthAiAcknowledgement.svelte';
import { LEGAL_URLS } from '$lib/legalLinks';
import { notice } from '$lib/notice.svelte';

// jsdom has no Web Animations API; Svelte transitions (the modal's fade/slide) call it.
if (!Element.prototype.animate) {
  Element.prototype.animate = function () {
    const a = { onfinish: null as null | (() => void), cancel() {}, finish() {}, currentTime: 0, play() {}, pause() {} };
    queueMicrotask(() => a.onfinish?.());
    return a as unknown as Animation;
  };
}

const ID = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee';
let mounted: ReturnType<typeof mount>[] = [];

function render<P extends Record<string, unknown>>(Component: any, props: P = {} as P) {
  const target = document.createElement('div');
  document.body.appendChild(target);
  mounted.push(mount(Component, { target, props }));
  flushSync();
  return target;
}

async function settle() {
  for (let i = 0; i < 5; i++) {
    await Promise.resolve();
    flushSync();
  }
}

afterEach(() => {
  mounted.forEach((m) => unmount(m));
  mounted = [];
  document.body.innerHTML = '';
  notice.dismiss();
});

describe('AiDisclaimer', () => {
  it('says the coach is an AI, can be wrong and is not medical advice, and links the AI page', () => {
    const el = render(AiDisclaimer);
    const text = el.textContent ?? '';
    expect(text).toContain('AI coach');
    expect(text).toContain('can make mistakes');
    expect(text).toContain('not medical advice');
    const a = el.querySelector('a')!;
    expect(a.getAttribute('href')).toBe(LEGAL_URLS.aiTransparency);
    expect(a.getAttribute('rel')).toContain('noopener');
    expect(el.querySelector('[data-testid="garmin-derived-note"]')).toBeNull();
  });

  it('ends the same line with Garmin as a contributing source when the athlete has Garmin data', () => {
    const el = render(AiDisclaimer, { garmin: true });
    const p = el.querySelector('[data-testid="ai-disclaimer"]')!;
    const visible = p.cloneNode(true) as HTMLElement;
    visible.querySelectorAll('.sr-only').forEach((n) => n.remove());
    expect(visible.textContent?.replace(/\s+/g, ' ').trim()).toBe(
      'AI coach · can make mistakes · not medical advice · How the AI works · uses Garmin data'
    );
    // One line, not a second block under it.
    expect(p.querySelector('[data-testid="garmin-derived-note"]')!.className).not.toContain('block');
  });
});

describe('HealthEstimateNote', () => {
  it('shows the estimates disclaimer', () => {
    const el = render(HealthEstimateNote);
    expect(el.textContent).toContain('Estimates for training guidance, not medical advice');
  });
});

describe('HealthAiAcknowledgement', () => {
  it('only continues once the box is ticked', () => {
    const onAccept = vi.fn();
    const el = render(HealthAiAcknowledgement, { onAccept });
    const button = el.querySelector('button[type="submit"]') as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    el.querySelector('form')!.dispatchEvent(new Event('submit', { cancelable: true }));
    expect(onAccept).not.toHaveBeenCalled();

    const box = el.querySelector('input[type="checkbox"]') as HTMLInputElement;
    box.click();
    flushSync();
    expect(button.disabled).toBe(false);
    button.click();
    flushSync();
    expect(onAccept).toHaveBeenCalledOnce();
    expect(el.textContent).toContain('Not medical advice');
    expect(el.textContent).toContain('not a person');
  });
});

describe('ReportReplyButton', () => {
  function dialog() {
    return document.querySelector('[role="dialog"]') as HTMLElement | null;
  }

  it('has an accessible label and opens a reason picker', () => {
    render(ReportReplyButton, { messageId: ID, report: vi.fn() });
    const btn = document.querySelector('button[aria-label="Report this reply"]') as HTMLButtonElement;
    expect(btn).toBeTruthy();
    btn.click();
    flushSync();
    expect(dialog()).toBeTruthy();
    expect(dialog()!.querySelectorAll('input[type="radio"]')).toHaveLength(4);
    const send = [...dialog()!.querySelectorAll('button')].find((b) => b.textContent?.includes('Send report')) as HTMLButtonElement;
    expect(send.disabled).toBe(true);
  });

  it('sends the chosen reason and note, then thanks the user', async () => {
    const report = vi.fn().mockResolvedValue(undefined);
    render(ReportReplyButton, { messageId: ID, report });
    (document.querySelector('button[aria-label="Report this reply"]') as HTMLButtonElement).click();
    flushSync();
    (dialog()!.querySelector('input[value="unsafe"]') as HTMLInputElement).click();
    const ta = dialog()!.querySelector('textarea') as HTMLTextAreaElement;
    ta.value = 'ignored my injury';
    ta.dispatchEvent(new Event('input'));
    flushSync();
    const send = [...dialog()!.querySelectorAll('button')].find((b) => b.textContent?.includes('Send report')) as HTMLButtonElement;
    expect(send.disabled).toBe(false);
    send.click();
    await settle();
    expect(report).toHaveBeenCalledWith(ID, 'unsafe', 'ignored my injury');
    expect(notice.current?.message).toMatch(/Thanks for the report/);
    expect(notice.current?.tone).toBe('info');
    const after = document.querySelector('button[aria-label="Reply reported"]') as HTMLButtonElement;
    expect(after?.disabled).toBe(true);
  });

  it('shows the error inside the picker when sending fails', async () => {
    const report = vi.fn().mockRejectedValue(new Error('nope'));
    render(ReportReplyButton, { messageId: ID, report });
    (document.querySelector('button[aria-label="Report this reply"]') as HTMLButtonElement).click();
    flushSync();
    (dialog()!.querySelector('input[value="offensive"]') as HTMLInputElement).click();
    flushSync();
    dialog()!.querySelector('form')!.dispatchEvent(new Event('submit', { cancelable: true }));
    await settle();
    expect(report).toHaveBeenCalledOnce();
    expect(dialog()).toBeTruthy();
    expect(dialog()!.querySelector('[role="alert"]')).toBeTruthy();
    expect(notice.current).toBeNull();
  });
});
