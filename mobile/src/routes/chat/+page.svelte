<script lang="ts">
  import { api, errorMessage } from '$lib/api';
  import { ApiError, isPremiumRequired } from '$lib/apiError';
  import PremiumNote from '$lib/components/ui/PremiumNote.svelte';
  import { notice } from '$lib/notice.svelte';
  import { historyOverlay } from '$lib/actions/historyOverlay.svelte';
  import { renderCoachMarkdownToSafeHtml, normalizeTypographyForWrap } from '$lib/coachMarkdown';
  import { appStorageImageUrls, MAX_CHAT_IMAGES, TOO_MANY_IMAGES } from '$lib/utils/safeImageUrl';
  import { buildMergedCoachPromptSuggestions } from '$lib/coachPromptSuggestions';
  import { athleteStore } from '$lib/stores/athleteStore.svelte';
  import { authStore } from '$lib/stores/authStore.svelte';
  import { confirm } from '$lib/confirm';
  import { format } from 'date-fns';
  import { today as currentDay } from '$lib/stores/today';
  import { tick, onDestroy, untrack } from 'svelte';
  import { MediaQuery } from 'svelte/reactivity';
  import { isStandaloneDisplayMode } from '$lib/utils/pwa';
  import { normalizeLeadingTimeOfDayGreeting } from '$lib/utils/greeting';
  import { pageHeader, claimPageHeader } from '$lib/stores/pageHeader.svelte';
  import { page } from '$app/stores';
  import { get } from 'svelte/store';
  import { goto } from '$app/navigation';
  import UiIcon from '$lib/components/ui/UiIcon.svelte';
  import { viewport } from '$lib/stores/viewport.svelte';
  import ConversationList from '$lib/components/wide/coach/ConversationList.svelte';
  import LoadErrorCard from '$lib/components/dashboard/LoadErrorCard.svelte';
  import CoachContextPane from '$lib/components/wide/coach/CoachContextPane.svelte';
  import { athleteEndpointsWrittenBy, buildCoachSteps, coachChangedPlan, coachStatusText, type CoachStep } from '$lib/coachProgress';
  import { planStore } from '$lib/stores/planStore.svelte';
  import { COACH_REPLY_WAIT_MS, remainingReplyWaitMs } from '$lib/utils/coachReply';
  import { replyBaseline, startReplyPoller, type ReplyBaseline } from '$lib/utils/coachReplyPoller';
  import { CHAT_FILE_ACCEPT, documentBadge, documentProblem, fileExtension, isDocumentFile, isImageFile } from '$lib/utils/chatAttachments';
  import CoachThreadHeader from '$lib/components/coach/CoachThreadHeader.svelte';
  import QuickReplies from '$lib/components/coach/QuickReplies.svelte';
  import AiDisclaimer from '$lib/components/coach/AiDisclaimer.svelte';
  import { LEGAL_URLS } from '$lib/legalLinks';
  import { dismissKeyboardOnDrag } from '$lib/keyboard';
  import ReportReplyButton from '$lib/components/coach/ReportReplyButton.svelte';
  import { isReportableMessageId } from '$lib/api/coachReports';
  import {
    coachThreadUrl,
    isCoachThread,
    latestQuickReplies,
    outgoingMessage,
    triggerLabel,
    unreadCount,
    unreadLabel,
    waitingStatusLine,
    isNearBottom,
    revealScrollTop,
    type CoachConversation
  } from '$lib/utils/coachThreads';

  type Conversation = CoachConversation;
  type Message = {
    id: string;
    role: 'user' | 'ai';
    text: string;
    image_urls?: string[];
    /** Documents attached to a user message (names only; the text stays server-side). */
    attachments?: { name: string; kind: string }[];
    created_at?: string;
    streaming?: boolean;
    statusText?: string;
    /** What the coach checked while writing this reply (live, not persisted). */
    steps?: CoachStep[];
    /** One-tap replies the coach offered with this message ("Felt good"). */
    quick_replies?: string[];
  };

  let greetingMessage = $state<string>('');
  
  const initialText = $derived(greetingMessage || `I'm your AI coach. ${athleteStore.ctl > 0 ? `I can see your workouts, plan, recovery and sleep. Your fitness (CTL) is ${Math.round(athleteStore.ctl)}.` : 'Connect a device or log a workout so I have training data to work with.'} Ask about today's session or your plan.`);
  
  let conversations = $state<Conversation[]>([]);
  /** The conversation list request failed (shown as an error with Retry, not as empty). */
  let conversationsFailed = $state(false);
  let conversationsRetrying = $state(false);
  async function retryConversations() {
    conversationsRetrying = true;
    try {
      const res = await api.getCoachConversations();
      if (res) {
        conversations = res.conversations || [];
        conversationsFailed = false;
      }
    } finally {
      conversationsRetrying = false;
    }
  }
  let conversationId = $state<string | null>(null);
  let messages = $state<Message[]>([]);
  let aiMemories = $state<string[]>([]);
  
  let input = $state('');
  /** Composer text per thread ('' = the new chat), so switching threads (or Back) never carries
   *  one thread's text into another. */
  const drafts = new Map<string, string>();
  /** Saves the composer text for the thread on screen and loads the one for `cid`. */
  function switchDraft(cid: string | null) {
    const from = conversationId ?? '';
    const to = cid ?? '';
    if (from === to) return;
    if (input.trim()) drafts.set(from, input);
    else drafts.delete(from);
    input = drafts.get(to) ?? '';
    drafts.delete(to);
    promptOffer = null;
    void tick().then(() => resizeChatInput());
  }
  /** A ?prompt= that arrived while the composer already held a draft: offered, not forced in. */
  let promptOffer = $state<string | null>(null);
  /** A mouse or trackpad: the composer's Enter / Shift + Enter hint only means something there. */
  const finePointer = new MediaQuery('(hover: hover) and (pointer: fine)', true);
  let loading = $state(false);
  let pendingImageUrls = $state<string[]>([]);
  /** Documents picked for the next message: read on the server first, then sent with it. */
  type PendingDoc = { id: string; name: string; status: 'reading' | 'ready' | 'error'; content?: string; error?: string };
  let pendingDocs = $state<PendingDoc[]>([]);
  let attachError = $state<string | null>(null);
  const docsReading = $derived(pendingDocs.some((d) => d.status === 'reading'));
  const readyDocs = $derived(pendingDocs.filter((d) => d.status === 'ready' && d.content));
  let chatContainer: HTMLElement;
  let fileInput = $state<HTMLInputElement | null>(null);
  let chatInputEl = $state<HTMLTextAreaElement | null>(null);
  /** The last send failed: the server's reason, with Retry (quickReply = what to resend). */
  let sendError = $state<{ message: string; quickReply: string | null } | null>(null);

  /**
   * Coach chat is premium (or trial). Free accounts get the premium note and nothing that
   * calls the coach. premiumBlocked covers a "premium required" 403 that arrives while the
   * account still looks premium here (trial ended mid-session), until the tier refresh lands.
   */
  let premiumBlocked = $state(false);
  const locked = $derived(!!authStore.user && (!authStore.premium || premiumBlocked));

  /**
   * The coach refused because the account isn't premium: show the note and re-read the tier.
   * Resolves true when the account is still premium after the refresh (a spurious 403, e.g. an
   * auth hiccup): the caller then shows an ordinary error instead.
   */
  async function onPremiumRequired(): Promise<boolean> {
    premiumBlocked = true;
    sendError = null;
    try {
      await authStore.refreshUser({ token: true });
    } finally {
      premiumBlocked = false;
    }
    return authStore.premium;
  }

  /**
   * Scrolling: follow new content only while the reader is at (or near) the bottom, so
   * scrolling up to read is never undone by a step update or an arriving reply.
   */
  let pinnedToBottom = true;
  function onChatScroll() {
    if (chatContainer) pinnedToBottom = isNearBottom(chatContainer);
  }


  function coachStatusLabel(status: string, detail?: Record<string, unknown>): string {
    if (status === 'started' || status === 'context_ready') return 'Reviewing your data…';
    if (status === 'thinking') return 'Thinking…';
    if (status === 'tool') {
      const tool = typeof detail?.tool === 'string' ? detail.tool : '';
      if (tool === 'schedule_workout') return 'Scheduling workouts…';
      if (tool === 'get_athlete_zones') return 'Looking up your zones…';
      if (tool === 'internal_scratchpad') return 'Planning…';
      if (tool === 'simulate_training_impact') return 'Simulating training impact…';
      if (tool === 'calculate_nutrition') return 'Calculating nutrition targets…';
      if (tool === 'list_workouts' || tool === 'get_workout_summary') return 'Analyzing your workouts…';
      if (tool === 'clear_training_plans') return 'Clearing calendar…';
      if (tool) return 'Working on it…';
    }
    return 'Thinking…';
  }

  /** Tablet / desktop: conversations | chat | context (design: Coach 3-pane). */
  const wide = $derived(viewport.wide);

  const CHAT_INPUT_MAX_PX = 200;

  function resizeChatInput() {
    const el = chatInputEl;
    if (!el) return;
    el.style.height = '0px';
    const next = Math.min(el.scrollHeight, CHAT_INPUT_MAX_PX);
    el.style.height = `${next}px`;
    el.style.overflowY = el.scrollHeight > CHAT_INPUT_MAX_PX ? 'auto' : 'hidden';
  }

  $effect(() => {
    void input;
    tick().then(() => resizeChatInput());
  });
  let convoMenuOpen = $state(false);
  let convoMenuEl = $state<HTMLElement | null>(null);
  let historyLoaded = $state(false);
  let historyLoading = $state(false);

  /** Shows a conversation's messages. False when they couldn't be loaded (nothing changes then). */
  async function loadConversationMessages(cid: string): Promise<boolean> {
    const token = activePollToken;
    const res = await api.getCoachMessages(cid);
    // Another chat was opened meanwhile (A then B quickly): don't overwrite it with this one.
    if (token !== activePollToken || conversationId !== cid) return true;
    if (!res) return false;
    const rows = res.messages || [];
    if (!rows.length) {
      // Conversation exists but has no messages yet (new chat)
      messages = [{ id: 'local-greeting', role: 'ai', text: initialText }];
    } else {
      messages = rows.map((m: any) => ({
        id: String(m.id),
        role: m.role === 'user' ? 'user' : 'ai',
        text: String(m.content ?? ''),
        image_urls: appStorageImageUrls(m.image_urls),
        attachments: Array.isArray(m.attachments) ? m.attachments : [],
        quick_replies: Array.isArray(m.quick_replies) ? m.quick_replies : [],
        created_at: m.created_at
      }));
      // A conversation loaded (or reloaded, e.g. re-opening the app) whose
      // last turn is still the athlete's own message means an async reply
      // (see send()) is still being generated server-side — resume waiting
      // for it instead of leaving the screen looking like nothing happened.
      // Only while a reply can still be coming: an old unanswered message (the
      // reply failed) must not lock the input for another 3 minutes.
      const last = messages[messages.length - 1];
      const waitMs = last.role === 'user' ? remainingReplyWaitMs(last.created_at) : 0;
      if (waitMs > 0) {
        const aiMsgId = `local-ai-${Date.now()}`;
        messages.push({ id: aiMsgId, role: 'ai', text: '', streaming: true });
        loading = true; // keep send/attach disabled until the resumed poll resolves
        pollForCoachReply(cid, aiMsgId, replyBaseline(rows), waitMs);
      }
    }
    // A freshly opened thread starts at its latest message (from its start when it's long).
    pinnedToBottom = true;
    await revealLatest();
    return true;
  }

  // At most one outstanding poll loop at a time — switching conversations or
  // leaving the page should stop waiting on a reply that's no longer shown.
  let activePollToken = 0;
  let activePoller: { stop: () => void } | null = null;

  /** Stop waiting on a reply right away: invalidate the loop and drop its timer + listener. */
  function stopReplyPoll() {
    activePollToken++;
    activePoller?.stop();
    activePoller = null;
  }

  /** Cursor at the newest message on screen that came from the server, if any. */
  function lastServerCursor(): { after: string; afterId: string } | null {
    for (let i = messages.length - 1; i >= 0; i--) {
      const m = messages[i];
      if (m.created_at && !m.id.startsWith('local-')) return { after: m.created_at, afterId: m.id };
    }
    return null;
  }

  /**
   * Wait for the reply to whatever the last message in this conversation
   * was, submitted via submitCoachMessageAsync(). Polls only the reply's
   * progress and fetches new messages when it's done (see startReplyPoller).
   * `landed` is a reply already found in the baseline: it's shown at once.
   *
   * Callers must set `loading = true` before calling this — send() and
   * loadConversationMessages()'s resume-on-reopen path both do — so the
   * input stays disabled (see the template's `disabled={loading}`) for the
   * whole wait, not just the initial submit call. Sending a second message
   * before the first reply lands would bump activePollToken and orphan the
   * first placeholder mid-flight (see PR #18 review). This function is the
   * only thing that resets `loading` back to false once it's set true for a
   * pending reply — every terminal path below (resolved / timeout / the
   * conversation left without a new poll) clears it, gated so a
   * stale/superseded poll never touches the wrong conversation's state.
   */
  function pollForCoachReply(
    cid: string,
    aiMsgId: string,
    { baseline, landed = null }: { baseline: ReplyBaseline; landed?: any | null },
    waitMs: number = COACH_REPLY_WAIT_MS
  ) {
    stopReplyPoll();
    const token = activePollToken;
    const isCurrent = () => token === activePollToken && conversationId === cid;

    const applyReply = (last: any, events: { status: string; tool?: string; hop?: number; at?: number }[]) => {
      const msgIndex = messages.findIndex((m) => m.id === aiMsgId);
      if (msgIndex !== -1) {
        const finalSteps = events.length ? buildCoachSteps(events, false) : messages[msgIndex].steps;
        messages[msgIndex] = {
          id: String(last.id),
          role: 'ai',
          text: String(last.content ?? ''),
          image_urls: appStorageImageUrls(last.image_urls),
          quick_replies: Array.isArray(last.quick_replies) ? last.quick_replies : [],
          created_at: last.created_at,
          streaming: false,
          steps: finalSteps?.length ? finalSteps.map((st) => ({ ...st, done: true })) : undefined
        };
      }
      loading = false;
      // Show the reply from its first line, and only if the reader was following
      // along at the bottom: someone who scrolled up to read stays where they are.
      if (pinnedToBottom) void revealMessage(String(last.id));
    };

    if (landed) {
      // Landed before we polled, so there are no progress events: assume the plan changed.
      planStore.invalidate();
      if (isCurrent()) applyReply(landed, []);
      else loading = false;
      return;
    }

    activePoller = startReplyPoller<any>({
      waitMs,
      isActive: () => {
        if (token !== activePollToken || destroyed) return false;
        if (conversationId !== cid) {
          // The conversation changed without a new poll: stop (no more visible=1 progress
          // reads suppressing its push) and release the composer.
          loading = false;
          return false;
        }
        return true;
      },
      fetchProgress: () => api.getCoachProgress(cid),
      checkReply: async () => {
        const res = await api.getCoachMessages(cid, baseline.after, baseline.afterId);
        const rows: any[] = res?.messages || [];
        const fresh = (baseline.after ? rows : rows.slice(baseline.knownCount)).filter((m) => m?.role !== 'user');
        return fresh.length ? fresh[fresh.length - 1] : null;
      },
      onReply: (last, events) => {
        // The coach logged/edited data: refresh what it changed (other screens cache it),
        // even if the reader has moved on from this conversation.
        const written = athleteEndpointsWrittenBy(events);
        if (written.length) athleteStore.invalidate(written);
        // The coach scheduled / moved / removed sessions (or we can't tell: no progress
        // events): every screen's cached plan is stale.
        if (!events.length || coachChangedPlan(events)) planStore.invalidate();
        if (isCurrent()) applyReply(last, events);
      },
      onProgress: (events) => {
        if (!isCurrent()) return;
        const msgIndex = messages.findIndex((m) => m.id === aiMsgId);
        if (msgIndex !== -1) {
          messages[msgIndex].steps = buildCoachSteps(events, true);
          messages[msgIndex].statusText = coachStatusText(events);
          if (pinnedToBottom) void scrollToBottom();
        }
      },
      onTimeout: () => {
        if (!isCurrent()) return;
        const msgIndex = messages.findIndex((m) => m.id === aiMsgId);
        if (msgIndex !== -1 && !messages[msgIndex].text.trim()) {
          messages[msgIndex].streaming = false;
          messages[msgIndex].text =
            "That's taking longer than usual. Your coach may still be working on it — check back in a bit, or pull to refresh this chat.";
        }
        loading = false;
      },
      onError: (e) => console.warn('[Chat] Poll for coach reply failed:', e)
    });
  }

  /** The page is gone: late async callbacks must not read its state (Svelte derived_inert). */
  let destroyed = false;
  onDestroy(() => {
    stopReplyPoll(); // invalidate any in-flight poll loop
    destroyed = true;
  });

  function currentConversationTitle() {
    const c = conversations.find((x) => x.id === conversationId);
    return c?.title || 'New chat';
  }

  async function loadInitialHistory() {
    if (historyLoading || historyLoaded) return;
    historyLoading = true;
    try {
      // Greeting + memories load in the background, alongside the conversation list
      // (independent requests: neither waits on the other).
      api.initializeCoach().then((initRes) => {
        // Left the page before it answered: its state (and the derived greeting) is gone.
        if (destroyed) return;
        if (initRes?.status === 'success' || initRes?.status === 'partial_success') {
          const message = typeof initRes.message === 'string' ? initRes.message : '';
          greetingMessage = message ? normalizeLeadingTimeOfDayGreeting(message) : '';
          aiMemories = initRes.memories || [];
          
          // If we are still in a new chat (no conversationId), update the greeting text
          if (!conversationId && messages.length > 0 && messages[0].id === 'local-greeting') {
            messages[0].text = initialText;
          }
        }
      }).catch(err => {
        console.warn("[coach.initialize] Failed in background:", err);
      });

      // getCoachConversations resolves null only on a failed request: flag it rather than
      // showing "No past conversations yet" to an athlete with dozens of threads.
      const convoRes = await api.getCoachConversations();
      conversations = convoRes?.conversations || [];
      conversationsFailed = !convoRes;
      historyLoaded = true;

      // Default to a new chat on first entry
      conversationId = null;
      messages = [{ id: 'local-greeting', role: 'ai', text: initialText }];
    } finally {
      historyLoading = false;
    }
  }

  // One create at a time: several photos picked together each asked for a conversation and
  // each got a new one, leaving empty "New chat"s in the history.
  let creatingConversation: Promise<string | null> | null = null;

  /** The open conversation, created on first need (a send, or a photo upload). It joins the
   * history list once it has a message (the list refreshes after each send; the server
   * leaves empty chats out). */
  async function ensureConversation(): Promise<string | null> {
    if (conversationId) return conversationId;
    if (creatingConversation) return creatingConversation;
    const token = activePollToken;
    creatingConversation = (async () => {
      try {
        const created = await api.createCoachConversation();
        const cid = (created?.conversation?.id as string | undefined) ?? null;
        // Started a new chat (or opened another) meanwhile: don't point the screen at this one.
        if (cid && token === activePollToken) {
          conversationId = cid;
          // The new chat goes into the URL (in place, not a new history step) so a reload keeps it.
          urlCid = cid;
          void replaceUrl((u) => u.searchParams.set('conversation', cid));
        }
        return cid;
      } finally {
        creatingConversation = null;
      }
    })();
    return creatingConversation;
  }

  // --- The open conversation lives in the URL: /chat?conversation=<id> ---
  // Switching threads (or starting a new chat) adds a history step, so Back returns to the
  // previous thread; a reload reopens the same one. User actions update the screen right away
  // and record the id in urlCid; the URL effect below only acts on changes from elsewhere
  // (Back/Forward, a notification or palette link).

  /** The conversation the URL named when it was last applied (null = a new chat). */
  let urlCid: string | null = null;

  /** Rewrites the current URL in place (no new history step). */
  async function replaceUrl(mutate: (u: URL) => void) {
    const cur = get(page).url;
    const next = new URL(cur);
    mutate(next);
    if (next.href === cur.href) return;
    await goto(`${next.pathname}${next.search}`, { replaceState: true, keepFocus: true, noScroll: true });
  }

  /** Goes to a thread (or the new chat, null) as a new history step. */
  function pushConversationUrl(cid: string | null) {
    urlCid = cid;
    const cur = get(page).url;
    if ((cur.searchParams.get('conversation') ?? null) === cid) return;
    void goto(cid ? coachThreadUrl(cid) : '/chat', { keepFocus: true, noScroll: true });
  }

  /** A fresh, empty chat: nothing staged, no error left over from the last one. */
  function resetToNewChat() {
    stopReplyPoll(); // stop waiting on a reply for the conversation we're leaving
    loading = false;
    switchDraft(null);
    pendingImageUrls = [];
    pendingDocs = [];
    attachError = null;
    sendError = null;
    conversationId = null;
    messages = [{ id: 'local-greeting', role: 'ai', text: initialText }];
    convoMenuOpen = false;
    pinnedToBottom = true;
    void tick().then(() => {
      if (chatContainer) chatContainer.scrollTop = 0;
    });
  }

  function newChat() {
    resetToNewChat();
    pushConversationUrl(null);
  }

  /** Shows a thread. False when its messages couldn't be loaded (the screen falls back to a new chat). */
  async function openConversation(cid: string): Promise<boolean> {
    stopReplyPoll(); // stop waiting on a reply for the conversation we're leaving
    loading = false; // that poll invalidation means nothing will clear it otherwise
    sendError = null;
    switchDraft(cid);
    conversationId = cid;
    convoMenuOpen = false;
    markRead(cid);
    const ok = await loadConversationMessages(cid);
    if (!ok && conversationId === cid) {
      notice.error("Couldn't open that chat. Try again.");
      resetToNewChat();
      urlCid = null;
      void replaceUrl((u) => u.searchParams.delete('conversation'));
    }
    return ok;
  }

  function selectConversation(cid: string) {
    convoMenuOpen = false;
    if (cid === conversationId) return;
    pushConversationUrl(cid);
    void openConversation(cid);
  }

  /** Opening a coach-started thread clears its unread dot (locally right away, then on the server). */
  function markRead(cid: string) {
    if (!conversations.some((c) => c.id === cid && c.unread)) return;
    conversations = conversations.map((c) => (c.id === cid ? { ...c, unread: false } : c));
    void api.markCoachConversationRead(cid);
  }

  const currentConversation = $derived(conversations.find((c) => c.id === conversationId) ?? null);
  const unreadN = $derived(unreadCount(conversations));
  /** Quick replies under the coach's latest message; hidden while a reply is in flight. */
  const quickReplies = $derived(loading ? [] : latestQuickReplies(messages));

  /** A quick reply goes as its own message; a typed draft and staged files stay put. */
  function sendQuickReply(text: string) {
    if (loading) return;
    void send(text);
  }

  async function deleteConversation(cid: string) {
    const c = conversations.find((x) => x.id === cid);
    const label = c?.title || 'this chat';
    const ok = await confirm({
      title: 'Delete chat?',
      message: `Delete “${label}”? This cannot be undone.`,
      confirmText: 'Delete',
      cancelText: 'Cancel',
      confirmTone: 'danger'
    });
    if (!ok) return;

    try {
      loading = true;
      await api.deleteCoachConversation(cid);
    } catch (e) {
      // The chat is still there: keep it in the list and say so.
      notice.error(errorMessage(e, "Couldn't delete the chat. Try again."));
      return;
    } finally {
      loading = false;
    }

    conversations = conversations.filter((x) => x.id !== cid);

    if (conversationId === cid) {
      // Show the next chat (or a new one) in place of the deleted one, URL included.
      const next = conversations[0]?.id ?? null;
      urlCid = next;
      void replaceUrl((u) => (next ? u.searchParams.set('conversation', next) : u.searchParams.delete('conversation')));
      if (next) await openConversation(next);
      else resetToNewChat();
    }
  }

  function pickImage() {
    // The conversation is created once photos are actually picked (onFilesSelected), so
    // cancelling the picker leaves nothing behind.
    fileInput?.click();
  }

  async function onFilesSelected(e: Event) {
    const inputEl = e.currentTarget as HTMLInputElement;
    const files = Array.from(inputEl.files || []);
    inputEl.value = '';
    if (files.length === 0) return;
    attachError = null;

    const picked = files.filter((f) => isImageFile(f) && !isDocumentFile(f));
    const docs = files.filter((f) => !picked.includes(f));
    for (const f of docs) void addDocument(f);
    // The server takes at most MAX_CHAT_IMAGES photos per message.
    const room = Math.max(0, MAX_CHAT_IMAGES - pendingImageUrls.length);
    const images = picked.slice(0, room);
    if (picked.length > images.length) attachError = TOO_MANY_IMAGES;
    if (images.length === 0) return;

    try {
      loading = true;
      // Inside the try: a failed (or premium-refused) create shows a reason, never an unhandled rejection.
      const cid = await ensureConversation();
      if (!cid) return;
      for (const f of images) {
        if (pendingImageUrls.length >= MAX_CHAT_IMAGES) break;
        const url = await api.uploadCoachImage(f, cid);
        pendingImageUrls = [...pendingImageUrls, url];
      }
    } catch (err) {
      console.warn('Image upload failed', err);
      if (isPremiumRequired(err) && !(await onPremiumRequired())) return;
      attachError = errorMessage(err, "Couldn't upload that photo. Try again.");
    } finally {
      loading = false;
    }
  }

  /** Reads a document on the server; its chip shows reading → ready (or the reason it failed). */
  async function addDocument(file: File) {
    const problem = documentProblem(file, pendingDocs.filter((d) => d.status !== 'error').length);
    if (problem) {
      attachError = problem;
      return;
    }
    const id = `doc-${Date.now()}-${Math.random().toString(16).slice(2)}`;
    pendingDocs = [...pendingDocs, { id, name: file.name, status: 'reading' }];
    try {
      const res = await api.uploadCoachDocument(file);
      pendingDocs = pendingDocs.map((d) => (d.id === id ? { ...d, status: 'ready', content: res.content } : d));
    } catch (err) {
      if (isPremiumRequired(err) && !(await onPremiumRequired())) {
        pendingDocs = pendingDocs.filter((d) => d.id !== id);
        return;
      }
      const msg = errorMessage(err, `Couldn't read ${file.name}.`);
      pendingDocs = pendingDocs.map((d) => (d.id === id ? { ...d, status: 'error', error: msg } : d));
    }
  }

  $effect(() => {
    // Keep the greeting in sync if it's still the first message.
    if (messages.length === 0) return;
    const first = messages[0];
    if (first?.id !== 'local-greeting' || first.role !== 'ai') return;
    if (first.text !== initialText) first.text = initialText;
  });

  $effect(() => {
    // Free accounts never call the coach: no conversation list, no greeting request.
    if (!authStore.user || locked) return;
    if (!historyLoaded && !historyLoading) loadInitialHistory();
  });

  /** The keyboard (or a growing composer) shortens the transcript: keep the latest message in view. */
  function followShrink(node: HTMLElement) {
    if (typeof ResizeObserver === 'undefined') return;
    let lastHeight = node.clientHeight;
    const ro = new ResizeObserver(() => {
      const h = node.clientHeight;
      if (h < lastHeight && pinnedToBottom) node.scrollTop = node.scrollHeight;
      lastHeight = h;
    });
    ro.observe(node);
    return () => ro.disconnect();
  }

  async function scrollToBottom() {
    await tick();
    if (chatContainer) {
      chatContainer.scrollTop = chatContainer.scrollHeight;
      pinnedToBottom = true;
    }
  }

  /** Scrolls so a message shows from its first line (its step list, for a coach reply). */
  async function revealMessage(id: string) {
    await tick();
    if (!chatContainer) return;
    const el = chatContainer.querySelector<HTMLElement>(`[data-msg-start="${CSS.escape(id)}"]`);
    if (!el) return scrollToBottom();
    const box = chatContainer.getBoundingClientRect();
    const startTop = el.getBoundingClientRect().top - box.top + chatContainer.scrollTop - 12;
    chatContainer.scrollTop = revealScrollTop(startTop, chatContainer.scrollHeight - chatContainer.clientHeight);
    pinnedToBottom = isNearBottom(chatContainer);
  }

  /** The latest message, from its start. */
  function revealLatest() {
    const last = visibleMessages[visibleMessages.length - 1];
    return last ? revealMessage(last.id) : scrollToBottom();
  }

  const todayStr = $derived(currentDay.str);
  const biometricSeries = $derived(athleteStore.biometrics?.series ?? []);
  const todayBio = $derived(biometricSeries.find((s: { date?: string }) => s.date === todayStr));
  const latestBio = $derived(
    biometricSeries.length ? biometricSeries[biometricSeries.length - 1] : undefined
  );
  const contextSleepScore = $derived<number | null>(
    typeof todayBio?.sleep_score === 'number' && Number.isFinite(todayBio.sleep_score)
      ? Number(todayBio.sleep_score)
      : typeof latestBio?.sleep_score === 'number' && Number.isFinite(latestBio.sleep_score)
        ? Number(latestBio.sleep_score)
        : null
  );
  const todayHrvZ = $derived(
    typeof todayBio?.hrv_z === 'number' && Number.isFinite(todayBio.hrv_z) ? Number(todayBio.hrv_z) : null
  );
  const contextHrvZ = $derived(
    todayHrvZ ??
      (typeof latestBio?.hrv_z === 'number' && Number.isFinite(latestBio.hrv_z)
        ? Number(latestBio.hrv_z)
        : null)
  );

  const recentTurnsForSuggestions = $derived(
    messages
      .filter((m) => !(m.streaming && !m.text.trim()))
      .filter((m) => m.text.trim())
      .map((m) => ({ role: m.role, text: m.text }))
  );

  const promptSuggestions = $derived(
    buildMergedCoachPromptSuggestions({
      ctl: athleteStore.ctl,
      tsb: athleteStore.tsb,
      sleepScore: contextSleepScore,
      hrvZScore: contextHrvZ,
      recentMessages: recentTurnsForSuggestions,
      memories: aiMemories
    })
  );

  const userInitials = $derived.by(() => {
    const meta = authStore.user?.user_metadata as Record<string, unknown> | undefined;
    const name = typeof meta?.full_name === 'string' ? meta.full_name.trim() : '';
    if (name) {
      const parts = name.split(/\s+/).filter(Boolean);
      if (parts.length >= 2) {
        return `${parts[0]![0]!}${parts[parts.length - 1]![0]!}`.toUpperCase();
      }
      return parts[0]!.slice(0, 2).toUpperCase();
    }
    const email = authStore.user?.email?.trim();
    if (email) return email.slice(0, 2).toUpperCase();
    return 'Me';
  });

  $effect(() => {
    const onDocDown = (e: MouseEvent) => {
      if (!convoMenuOpen) return;
      const t = e.target as Node | null;
      if (convoMenuEl && t && convoMenuEl.contains(t)) return;
      if (t instanceof Element && t.closest('[data-header-action="history"]')) return;
      // A dialog opened from the list (Delete chat?) is not "outside": Cancel returns to the list.
      if (t instanceof Element && t.closest('[aria-modal="true"]')) return;
      convoMenuOpen = false;
    };
    const onEsc = (e: KeyboardEvent) => {
      if (e.key === 'Escape') convoMenuOpen = false;
    };
    // The phone popover has no place in the wide layout (which lists chats in a column).
    if (wide) convoMenuOpen = false;

    document.addEventListener('mousedown', onDocDown);
    window.addEventListener('keydown', onEsc);
    return () => {
      document.removeEventListener('mousedown', onDocDown);
      window.removeEventListener('keydown', onEsc);
    };
  });

  /**
   * Send the composer (text + staged photos/documents), or, with `quickReply`, just that
   * reply as its own message: the typed draft and staged attachments stay untouched.
   */
  async function send(quickReply: string | null = null) {
    const out = outgoingMessage(quickReply, { input, images: pendingImageUrls, docs: readyDocs });
    if (!out) return;
    const { text, fromComposer } = out;
    // Wait for documents still being read rather than sending without them.
    if (fromComposer && docsReading) return;
    // Serialize sends: a reply still in flight (loading stays true from the
    // moment it's submitted until pollForCoachReply resolves it — see that
    // function's docstring) must finish before the next one starts, or a
    // second submit's poll would supersede and orphan the first's
    // placeholder. The send/attach buttons are already disabled via this
    // same flag; this guards direct calls to send() too (e.g. Enter key).
    if (loading || locked) return;

    // What goes out, and what to put back if it fails: the typed text and staged files are
    // never lost to a failed send.
    const draft = fromComposer ? input : '';
    const stagedImages = fromComposer ? pendingImageUrls : [];
    const stagedDocs = fromComposer ? pendingDocs.filter((d) => d.status === 'ready' && d.content) : [];
    const image_urls = [...stagedImages];
    const documents = stagedDocs.map((d) => ({ name: d.name, content: d.content as string }));
    sendError = null;
    if (fromComposer) {
      input = '';
      promptOffer = null;
      pendingImageUrls = [];
      pendingDocs = pendingDocs.filter((d) => !stagedDocs.includes(d));
      attachError = null;
    }

    const userMsg: Message = {
      id: `local-user-${Date.now()}`,
      role: 'user',
      text,
      image_urls,
      attachments: documents.map((d) => ({ name: d.name, kind: fileExtension(d.name) }))
    };
    messages.push(userMsg);
    loading = true;
    void scrollToBottom(); // the athlete just sent: show their message and the waiting bubble

    const aiMsgId = `local-ai-${Date.now()}`;
    messages.push({ id: aiMsgId, role: 'ai', text: '', streaming: true });
    // newChat()/selectConversation() bump this. If the user switches away while the
    // submit is in flight, this send must not re-point the screen at its conversation
    // (later messages went to the old chat) or poll its reply into another chat.
    const sendToken = activePollToken;

    try {
      // Created on first send; inside the try so a failed (or premium-refused) create is
      // handled like any failed send.
      const cid = await ensureConversation();
      // Fire-and-forget: the backend inserts the user message, generates the
      // reply in a background task, and returns immediately. No connection
      // is held open for however long the (possibly multi-hop) Gemini call
      // takes — pollForCoachReply picks up the result, and a push
      // notification covers the case where the athlete has already left.
      const data = await api.submitCoachMessageAsync({
        message: text || (documents.length ? '' : '(image)'),
        recent_tss: athleteStore.recent_tss,
        conversation_id: cid,
        image_urls,
        documents
      });
      if (sendToken !== activePollToken) return; // user moved on; the reply is still saved server-side
      if (data.conversation_id && data.conversation_id !== conversationId) {
        conversationId = data.conversation_id;
        urlCid = data.conversation_id;
        void replaceUrl((u) => u.searchParams.set('conversation', data.conversation_id));
      }
      // loading stays true — pollForCoachReply() (below) is responsible for
      // clearing it once the reply actually resolves, not this submit call.
      // Baseline off the server's own rows right after the submit call returns
      // (which already include the just-inserted user message) — the local
      // `messages` array isn't a reliable proxy for them (it may hold a
      // synthetic, never-persisted greeting row for a new chat). Only rows newer
      // than the last one this thread already got from the server are fetched.
      const shown = cid === data.conversation_id ? lastServerCursor() : null;
      const baselineRes = await api.getCoachMessages(data.conversation_id, shown?.after, shown?.afterId);
      if (sendToken !== activePollToken) return;
      pollForCoachReply(data.conversation_id, aiMsgId, replyBaseline(baselineRes?.messages || [], shown));
    } catch (e) {
      console.warn('[Chat] Failed to send coach message:', e);
      // 422: the server refused the request shape (too many photos, or a photo it doesn't
      // recognise): a plain sentence, never the validation detail.
      const message =
        e instanceof ApiError && e.status === 422
          ? stagedImages.length > 0
            ? `Couldn't send those photos. Attach up to ${MAX_CHAT_IMAGES} and try again.`
            : "Couldn't send your message. Try again."
          : errorMessage(e, "Couldn't send your message. Try again.");
      if (sendToken !== activePollToken) {
        // Another chat is on screen now: don't touch its composer, just say it didn't go.
        notice.error(message);
        return;
      }
      // Take the unsent message back out of the thread and put it back in the composer.
      messages = messages.filter((m) => m.id !== userMsg.id && m.id !== aiMsgId);
      if (fromComposer) {
        if (!input.trim()) input = draft;
        pendingImageUrls = [...stagedImages, ...pendingImageUrls.filter((u) => !stagedImages.includes(u))];
        pendingDocs = [...stagedDocs, ...pendingDocs];
      }
      loading = false;
      const quickReply = fromComposer ? null : text;
      if (isPremiumRequired(e)) {
        // Free now (trial ended mid-session): the premium note replaces the composer; the
        // typed text stays put for after an upgrade. Still premium: a spurious refusal.
        if (await onPremiumRequired()) sendError = { message: "Couldn't send your message. Try again.", quickReply };
        return;
      }
      sendError = { message, quickReply };
    } finally {
      // Refresh conversation titles (auto-named on backend after first message)
      if (!destroyed && !locked) try {
        const res = await api.getCoachConversations();
        conversations = res?.conversations || conversations;
        if (res) conversationsFailed = false;
      } catch {}
    }
  }


  function formatConvoDate(iso?: string): string {
    if (!iso) return '';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    return format(d, d.getFullYear() === new Date().getFullYear() ? 'EEE d MMM · HH:mm' : 'd MMM yyyy');
  }

  // --- New conversation, nothing sent yet (design: empty states, page 8) ---
  const STARTER_PROMPTS = [
    'Should I train hard today?',
    'Build me a plan to raise my FTP',
    'How was my last week of training?'
  ];
  /** The local greeting is a placeholder; the intro card stands in for it until the first send. */
  const isFreshChat = $derived(messages.every((m) => m.id === 'local-greeting'));
  const visibleMessages = $derived(messages.filter((m) => m.id !== 'local-greeting'));
  /** The URL names a thread that isn't on screen yet (reload, deep link): no intro flash meanwhile. */
  const openingUrlThread = $derived.by(() => {
    const cid = $page.url.searchParams.get('conversation');
    return !!cid && cid !== conversationId;
  });

  function useStarter(text: string) {
    promptOffer = null;
    input = text;
    tick().then(() => {
      resizeChatInput();
      chatInputEl?.focus();
    });
  }

  /**
   * The URL drives what's open:
   *  - ?conversation=<id>: that thread (Back/Forward between threads, reload, notification links).
   *  - &reply=<text> (a notification's quick reply): sent once the thread is open.
   *  - ?prompt=<text> (palette, Plan, Today): a new chat with the text in the composer, unsent.
   * reply and prompt are dropped from the URL once used, so a reload doesn't repeat them.
   * Free accounts: nothing is opened or sent; reply and prompt are just dropped.
   * Runs one at a time, always against the current URL.
   */
  let pendingReply = $state<string | null>(null);
  let urlQueue: Promise<void> = Promise.resolve();
  $effect(() => {
    void $page.url;
    void historyLoaded;
    void historyLoading;
    void locked;
    untrack(() => {
      urlQueue = urlQueue.then(applyUrl).catch((e) => console.warn('[Chat] URL', e));
    });
  });

  async function applyUrl() {
    if (destroyed || !authStore.user) return;
    const url = get(page).url;
    if (url.pathname.replace(/\/+$/, '') !== '/chat') return; // leaving the page
    const cid = url.searchParams.get('conversation');
    const reply = url.searchParams.get('reply');
    const prompt = url.searchParams.get('prompt');
    const dropOneShots = () =>
      replaceUrl((u) => {
        u.searchParams.delete('reply');
        u.searchParams.delete('prompt');
      });

    if (locked) {
      // Free: no thread opens, so a thread id in the URL would only point at nothing.
      if (reply !== null || prompt !== null || cid !== null)
        await replaceUrl((u) => {
          u.searchParams.delete('reply');
          u.searchParams.delete('prompt');
          u.searchParams.delete('conversation');
        });
      return;
    }
    if (!historyLoaded || historyLoading) return;

    let opened = true;
    if (cid !== urlCid) {
      urlCid = cid;
      if (cid && cid !== conversationId) opened = await openConversation(cid);
      else if (!cid && conversationId) resetToNewChat();
    }
    if (reply !== null || prompt !== null) {
      await dropOneShots();
      if (opened && cid && conversationId === cid && reply?.trim()) pendingReply = reply.trim().slice(0, 500);
      if (prompt?.trim()) {
        if (conversationId && !cid) resetToNewChat();
        // Never replace something already typed: offer the prompt next to the draft instead.
        if (input.trim() && input.trim() !== prompt.trim()) promptOffer = prompt.slice(0, 2000);
        else useStarter(prompt.slice(0, 2000));
      }
    }
  }
  // Send the notification's quick reply once the thread has loaded (and no reply is pending).
  $effect(() => {
    const text = pendingReply;
    if (!text || loading || !conversationId) return;
    pendingReply = null;
    sendQuickReply(text);
  });

  $effect(() => {
    const releaseHeader = claimPageHeader();
    pageHeader.eyebrow = locked ? '' : 'Knows your training history';
    // Free: no chats to list or start.
    pageHeader.actions = locked
      ? []
      : [
          { key: 'history', label: 'Past conversations', icon: 'history', onclick: () => (convoMenuOpen = !convoMenuOpen) },
          { key: 'new', label: 'New conversation', icon: 'plus', onclick: () => { convoMenuOpen = false; newChat(); } }
        ];
    return releaseHeader;
  });
  // The popover has nothing to show once the account turns out to be free.
  $effect(() => {
    if (locked) convoMenuOpen = false;
  });
</script>

{#if wide}
  <div class="flex h-full min-h-0 w-full">
    {#if locked}
      <!-- Free: no conversations to list and no context pane, just the premium note. -->
    {:else if conversationsFailed && conversations.length === 0}
      <!-- Same frame as ConversationList, with an error in place of its "No past conversations yet". -->
      <aside aria-label="Conversations" class="flex-none w-[260px] h-full box-border px-3.5 py-8 border-r border-rail-border flex flex-col gap-3 min-h-0">
        <div class="shrink-0 flex justify-between items-end px-1.5">
          <h1 class="m-0 font-display font-normal text-[32px] leading-none text-text0">Coach</h1>
          <button
            type="button"
            aria-label="New conversation"
            title="New conversation"
            class="w-9 h-9 rounded-xl border border-popover-border bg-transparent text-text0 flex items-center justify-center cursor-pointer hover:border-text3"
            onclick={() => newChat()}
          >
            <UiIcon name="plus" size={16} />
          </button>
        </div>
        <LoadErrorCard title="Couldn't load your conversations" compact retrying={conversationsRetrying} onretry={retryConversations} />
      </aside>
    {:else}
      <ConversationList
        {conversations}
        activeId={conversationId}
        onSelect={(id) => selectConversation(id)}
        onNew={() => newChat()}
        onDelete={(id) => deleteConversation(id)}
      />
    {/if}
    <main class="flex-1 min-w-0 h-full flex flex-col">
      {@render chatColumn()}
    </main>
    <!-- 768–1199 px (iPad portrait): no room for a third pane; the conversations stay. -->
    {#if viewport.landscape && !locked}<CoachContextPane />{/if}
  </div>
{:else}
  {@render chatColumn()}
{/if}

{#snippet chatColumn()}
<div class="relative flex flex-col h-full min-h-0 w-full box-border">
  {#if convoMenuOpen}
    <!-- Past conversations -->
    <div bind:this={convoMenuEl} use:historyOverlay={() => (convoMenuOpen = false)} class="absolute left-4 right-4 top-1 z-30 rounded-[20px] border border-border bg-bg2 shadow-[0_16px_40px_rgba(0,0,0,0.5)] overflow-hidden">
      <div class="flex items-center justify-between px-4 pt-3 pb-2">
        <span class="font-mono text-[11px] {unreadN ? 'text-blue' : 'text-text2'}">Conversations{conversationsFailed ? '' : ` · ${unreadLabel(unreadN)}`}</span>
        <button type="button" class="h-8 border-0 bg-transparent p-0 text-[13px] font-medium text-blue cursor-pointer" onclick={() => { convoMenuOpen = false; newChat(); }}>New chat</button>
      </div>
      <div class="max-h-[50dvh] overflow-y-auto">
        {#if conversationsFailed && conversations.length === 0}
          <div class="px-3 pb-3">
            <LoadErrorCard title="Couldn't load your conversations" compact retrying={conversationsRetrying} onretry={retryConversations} />
          </div>
        {:else if conversations.length === 0}
          <p class="m-0 px-4 pb-4 text-[13px] text-text2">No past conversations yet</p>
        {/if}
        {#each conversations as c (c.id)}
          <div class="flex items-center gap-2 border-t border-border px-2 {c.id === conversationId ? 'bg-bg3' : ''}">
            <button type="button" class="flex-1 min-w-0 flex items-center gap-2 px-2 py-2.5 border-0 bg-transparent text-left cursor-pointer" aria-label="{c.title || 'New chat'}{c.unread ? ', unread, from your coach' : ''}" onclick={() => { convoMenuOpen = false; selectConversation(c.id); }}>
              <span class="flex-1 min-w-0 flex flex-col gap-0.5">
                <span class="text-sm text-text0 truncate {c.unread ? 'font-medium' : ''}">{c.title || 'New chat'}</span>
                {#if isCoachThread(c)}
                  <span class="font-mono text-[11px] truncate {c.unread ? 'text-blue' : 'text-text3'}">From your coach · {triggerLabel(c.trigger)}</span>
                {/if}
                <span class="font-mono text-[10px] text-text2 truncate">{formatConvoDate(c.updated_at || c.created_at)}</span>
              </span>
              {#if c.unread}<span aria-hidden="true" class="flex-none w-2 h-2 rounded-full bg-blue"></span>{/if}
            </button>
            <button
              type="button"
              class="w-10 h-10 shrink-0 rounded-xl border-0 bg-transparent text-text2 flex items-center justify-center cursor-pointer"
              onclick={(e) => { e.stopPropagation(); deleteConversation(c.id); }}
              aria-label="Delete “{c.title || 'New chat'}”"
            >
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13"></path></svg>
            </button>
          </div>
        {/each}
      </div>
    </div>
  {/if}

  <div class="flex-1 overflow-y-auto flex flex-col min-h-0 {wide ? 'px-12 pt-10 pb-5' : 'px-5 pt-2 pb-7'}" bind:this={chatContainer} {@attach dismissKeyboardOnDrag} {@attach followShrink} onscroll={onChatScroll} aria-live={wide ? 'polite' : undefined}>
    <div class="flex flex-col {wide ? 'w-full max-w-[680px] mx-auto gap-4' : 'gap-3.5'}">
    {#if locked && isFreshChat}
      <section aria-label="Coach" class="flex flex-col gap-6 {wide ? 'pt-[60px]' : 'pt-4'}">
        {#if wide}<h1 class="m-0 font-display font-normal text-[32px] leading-none text-text0">Coach</h1>{/if}
        <PremiumNote feature="coach" />
      </section>
    {:else if isFreshChat && !historyLoading && !openingUrlThread}
      <section aria-labelledby="coach-intro-title" class="flex flex-col {wide ? 'pt-[60px]' : 'pt-4'}">
        <div class="w-14 h-14 rounded-2xl border border-blue/20 bg-blue-dim text-blue flex items-center justify-center mb-6">
          <UiIcon name="chat" size={24} />
        </div>
        {#if !wide && unreadN > 0}
          <button
            type="button"
            class="self-start -mt-2 mb-5 h-9 px-3 rounded-full border border-accent-surface-border bg-accent-surface text-blue font-mono text-[11px] cursor-pointer"
            onclick={() => (convoMenuOpen = true)}
          >{unreadN} from your coach · open</button>
        {/if}
        <h2 id="coach-intro-title" class="m-0 font-display font-normal text-[34px] leading-[1.1] text-text0">Ask about your workouts, plan, recovery or sleep</h2>
        <p class="m-0 mt-3 text-[16px] leading-relaxed text-text1">
          I'm an AI coach, not a person. I can see your workouts, plan, recovery and sleep, so you don't need to paste numbers in. I'll show you what I checked before I answer.
          <a
            href={LEGAL_URLS.aiTransparency}
            target="_blank"
            rel="noopener noreferrer"
            class="text-text1 underline underline-offset-2 hover:text-text0"
          >How the AI works<span class="sr-only"> (opens in a new tab)</span></a>
        </p>
        <div aria-label="Suggested questions" class="flex flex-col gap-2.5 mt-6">
          {#each STARTER_PROMPTS as s (s)}
            <button
              type="button"
              class="w-full text-left px-5 py-4 rounded-[18px] border border-border bg-bg2 text-[16px] text-text0 cursor-pointer hover:border-text2/60 transition-colors"
              onclick={() => useStarter(s)}
            >{s}</button>
          {/each}
        </div>
      </section>
    {/if}
    {#if currentConversation && isCoachThread(currentConversation) && !isFreshChat}
      <CoachThreadHeader conversation={currentConversation} {wide} />
    {/if}
    {#each visibleMessages as msg (msg.id)}
      {#if msg.role === 'ai'}
        {#if msg.steps && msg.steps.length > 0}
          <ol aria-label="What the coach checked" data-msg-start={msg.id} class="list-none m-0 p-0 flex flex-col gap-1.5">
            {#each msg.steps as step (step.key)}
              <li class="flex items-center gap-2 font-mono text-[11px] text-text2">
                {#if step.done}
                  <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="var(--green)" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m5 12 5 5L19 7"></path></svg>
                {:else}
                  <span aria-hidden="true" class="w-3 h-3 flex items-center justify-center"><span class="w-1.5 h-1.5 rounded-full bg-blue animate-pulse"></span></span>
                {/if}
                <span class:text-text1={!step.done}>{step.label}{step.count > 1 ? ` ×${step.count}` : ''}</span>
              </li>
            {/each}
          </ol>
        {/if}
        <div data-msg-start={msg.steps?.length ? undefined : msg.id} class="flex flex-col gap-2.5 bg-bg2 border border-border text-text0 break-words min-w-0 {wide ? 'p-5 rounded-[24px] text-[15px] leading-[1.6]' : 'p-4 rounded-[20px] text-sm leading-[1.55]'}">
          {#if msg.image_urls && msg.image_urls.length > 0}
            <div class="flex gap-2 flex-wrap">
              {#each appStorageImageUrls(msg.image_urls) as u (u)}
                <a href={u} target={isStandaloneDisplayMode() ? undefined : '_blank'} rel="noopener noreferrer" class="block">
                  <img src={u} alt="upload" class="w-24 h-24 object-cover rounded-xl border border-border" />
                </a>
              {/each}
            </div>
          {/if}
          {#if msg.streaming && !msg.text.trim()}
            <!-- The step list above already names what's running; the bubble only adds what it doesn't. -->
            {@const line = waitingStatusLine(msg.steps, msg.statusText)}
            <div class="flex items-center gap-2.5 text-text2" role="status">
              <span class="flex gap-1 animate-pulse" aria-hidden="true">
                <span class="w-1.5 h-1.5 bg-blue rounded-full"></span>
                <span class="w-1.5 h-1.5 bg-blue rounded-full"></span>
                <span class="w-1.5 h-1.5 bg-blue rounded-full"></span>
              </span>
              {#if line}<span class="font-mono text-[11px]">{line}</span>{:else}<span class="sr-only">Your coach is writing</span>{/if}
            </div>
          {:else}
            <div class="chat-md">{@html renderCoachMarkdownToSafeHtml(msg.text)}</div>
          {/if}
        </div>
        {#if !msg.streaming && isReportableMessageId(msg.id)}
          <ReportReplyButton messageId={msg.id} />
        {/if}
      {:else}
        <div data-msg-start={msg.id} class="self-end max-w-[78%] min-w-0 rounded-[18px_18px_6px_18px] bg-border text-text0 break-words {wide ? 'px-4 py-3 text-[15px] leading-normal' : 'px-3.5 py-3 text-sm leading-[1.45]'}">
          {#if msg.attachments && msg.attachments.length > 0}
            <div class="flex gap-1.5 flex-wrap justify-end {msg.text.trim() || msg.image_urls?.length ? 'mb-2' : ''}">
              {#each msg.attachments as a, i (a.name + i)}
                <span class="inline-flex items-center gap-2 max-w-full h-9 pl-1.5 pr-3 rounded-xl bg-bg2 border border-popover-border text-[13px]">
                  <span aria-hidden="true" class="shrink-0 h-6 px-1.5 rounded-md bg-bg3 font-mono text-[11px] text-text1 flex items-center">{documentBadge(a.kind || a.name)}</span>
                  <span class="truncate">{a.name}</span>
                </span>
              {/each}
            </div>
          {/if}
          {#if msg.image_urls && msg.image_urls.length > 0}
            <div class="flex gap-2 flex-wrap mb-2 justify-end">
              {#each appStorageImageUrls(msg.image_urls) as u (u)}
                <a href={u} target={isStandaloneDisplayMode() ? undefined : '_blank'} rel="noopener noreferrer" class="block">
                  <img src={u} alt="upload" class="w-24 h-24 object-cover rounded-xl border border-border" />
                </a>
              {/each}
            </div>
          {/if}
          <!-- Only the text keeps its line breaks: with pre-wrap on the bubble, the template's own
               whitespace before it showed as a leading space on the first line. -->
          <span class="whitespace-pre-wrap">{normalizeTypographyForWrap(msg.text)}</span>
        </div>
      {/if}
    {/each}

    {#if !wide}{@render suggestions()}{/if}
    </div>
  </div>

  <div class="shrink-0 {wide ? 'w-[calc(100%-96px)] max-w-[680px] self-center flex flex-col gap-2.5 mb-8' : 'relative bg-bg0 px-4 pt-1'}" style={wide ? undefined : 'padding-bottom: 12px;'}>
    {#if !wide}
      <!-- The thread scrolls up under the composer: fade it out just above, so a card passing
           behind isn't cut off by a hard edge. The list's bottom padding (pb-7) is taller than
           the fade, so at the end of the scroll nothing sits under it. -->
      <div aria-hidden="true" data-testid="composer-fade" class="pointer-events-none absolute inset-x-0 bottom-full h-5 bg-gradient-to-t from-bg0 to-transparent"></div>
    {/if}
    {#if locked}
      <!-- Free (or the trial ended mid-chat): no composer. The big note covers a fresh chat. -->
      {#if !isFreshChat}<div class={wide ? '' : 'pb-2'}><PremiumNote feature="coach" compact /></div>{/if}
    {:else}
    {#if wide}{@render suggestions()}{/if}
    {#if quickReplies.length > 0}
      <div class={wide ? '' : 'pb-2'}><QuickReplies replies={quickReplies} disabled={loading} onPick={sendQuickReply} /></div>
    {/if}
    {#if sendError}
      <div role="alert" class="flex items-center gap-3 {wide ? '' : 'pb-2'}">
        <p class="m-0 flex-1 min-w-0 text-[13px] text-red">{sendError.message}</p>
        <button
          type="button"
          class="shrink-0 h-8 px-3 rounded-lg border border-border bg-transparent text-[13px] font-medium text-text0 cursor-pointer disabled:opacity-40"
          disabled={loading}
          onclick={() => { const q = sendError?.quickReply ?? null; void send(q); }}
        >Retry</button>
      </div>
    {/if}
    {#if pendingImageUrls.length > 0}
      <div class="flex gap-2 flex-wrap pb-2">
        {#each appStorageImageUrls(pendingImageUrls) as u (u)}
          <div class="relative">
            <img src={u} alt="pending upload" class="w-16 h-16 object-cover rounded-xl border border-border" />
            <button
              class="absolute -top-2 -right-2 w-6 h-6 rounded-full bg-bg2 border border-border text-text1 flex items-center justify-center cursor-pointer"
              onclick={() => { pendingImageUrls = pendingImageUrls.filter((x) => x !== u); attachError = null; }}
              aria-label="Remove image"
              type="button"
            ><UiIcon name="close" size={12} /></button>
          </div>
        {/each}
      </div>
    {/if}

    {#if pendingDocs.length > 0}
      <div class="flex gap-1.5 flex-wrap" aria-label="Attached documents">
        {#each pendingDocs as d (d.id)}
          <span
            class="relative inline-flex items-center gap-2 max-w-full h-10 pl-1.5 pr-8 rounded-xl border text-[13px] {d.status === 'error' ? 'bg-red-dim border-red/40 text-red' : 'bg-bg2 border-popover-border text-text0'}"
            title={d.error ?? d.name}
          >
            <span aria-hidden="true" class="shrink-0 h-7 px-1.5 rounded-md bg-bg3 font-mono text-[11px] text-text1 flex items-center">{documentBadge(d.name)}</span>
            <span class="flex flex-col min-w-0 leading-tight">
              <span class="truncate max-w-[220px]">{d.name}</span>
              <span class="text-[11px] {d.status === 'error' ? 'text-red' : 'text-text2'}">{d.status === 'reading' ? 'Reading…' : d.status === 'error' ? "Couldn't read" : 'Ready'}</span>
            </span>
            <button
              type="button"
              class="absolute right-1.5 top-1/2 -translate-y-1/2 w-6 h-6 rounded-full border-0 bg-transparent text-text2 flex items-center justify-center cursor-pointer hover:text-text0"
              aria-label="Remove {d.name}"
              onclick={() => { pendingDocs = pendingDocs.filter((x) => x.id !== d.id); attachError = null; }}
            ><UiIcon name="close" size={12} /></button>
          </span>
        {/each}
      </div>
    {/if}
    {#if attachError || pendingDocs.some((d) => d.status === 'error')}
      <p role="alert" class="m-0 text-[12px] text-red">{attachError ?? pendingDocs.find((d) => d.status === 'error')?.error}</p>
    {/if}

    {#if promptOffer}
      <div class="flex items-center gap-2 min-w-0" aria-label="Suggested message">
        <button
          type="button"
          class="min-w-0 flex-1 h-9 px-3 rounded-full border border-popover-border bg-bg1 text-[13px] text-text1 text-left truncate cursor-pointer hover:text-text0"
          title={promptOffer}
          onclick={() => { const t = promptOffer; if (t) useStarter(t); }}
        >Use instead: {promptOffer}</button>
        <button
          type="button"
          class="w-9 h-9 shrink-0 rounded-full border-0 bg-transparent text-text2 flex items-center justify-center cursor-pointer hover:text-text0"
          aria-label="Keep my draft"
          onclick={() => (promptOffer = null)}
        ><UiIcon name="close" size={12} /></button>
      </div>
    {/if}
    <form class="flex gap-2 items-end rounded-[20px] bg-bg2 border border-border {wide ? 'p-2' : 'p-1.5'}" onsubmit={(e) => { e.preventDefault(); if (!loading) void send(); }}>
      <input bind:this={fileInput} type="file" accept={CHAT_FILE_ACCEPT} multiple class="hidden" onchange={onFilesSelected} />
      <button
        type="button"
        class="w-11 h-11 shrink-0 rounded-[14px] border-0 bg-transparent text-text2 flex items-center justify-center cursor-pointer disabled:opacity-40"
        disabled={loading}
        onclick={pickImage}
        aria-label="Attach a photo or document"
        title="Attach a photo, PDF, Word or Excel file"
      >
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m21 11.5-8.6 8.6a5.5 5.5 0 0 1-7.8-7.8l8.6-8.6a3.7 3.7 0 0 1 5.2 5.2l-8.6 8.6a1.8 1.8 0 0 1-2.6-2.6l8-8"></path></svg>
      </button>
      <label for="coach-input" class="sr-only">Ask your coach</label>
      <textarea
        id="coach-input"
        bind:this={chatInputEl}
        bind:value={input}
        rows="1"
        maxlength="8000"
        enterkeyhint="send"
        autocapitalize="sentences"
        autocomplete="off"
        oninput={() => {
          // The iPhone keyboard finishes its predicted word into the box after a send clears
          // it, leaving a lone space the next message started with. Nothing but whitespace
          // is never a message, so clear it.
          if (input && !input.trim()) input = '';
          resizeChatInput();
        }}
        onkeydown={(e) => {
          // Return sends (the key reads "send"); Shift + Return adds a line. Not while an IME
          // is composing: there Return picks the candidate.
          if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
            e.preventDefault();
            if (!loading) void send();
          }
        }}
        placeholder={wide ? 'Message your coach' : 'Ask about your training…'}
        class="flex-1 min-w-0 min-h-11 max-h-[200px] py-3 bg-transparent border-0 text-[16px] leading-snug text-text0 placeholder:text-text2 outline-none resize-none overflow-hidden"
      ></textarea>
      <button
        type="submit"
        class="w-11 h-11 shrink-0 rounded-[14px] border-0 bg-blue text-on-accent flex items-center justify-center cursor-pointer disabled:opacity-35 disabled:pointer-events-none"
        disabled={loading || docsReading || (!input.trim() && pendingImageUrls.length === 0 && readyDocs.length === 0)}
        aria-label={docsReading ? 'Reading your document…' : 'Send'}
      >
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 19V5M5 12l7-7 7 7"></path></svg>
      </button>
    </form>
    {#if wide && finePointer.current && input.trim()}
      <p class="m-0 px-2 text-[11px] text-text3">Enter to send · Shift + Enter for a new line</p>
    {/if}
    {/if}
    <AiDisclaimer class={wide ? '' : 'pt-1.5'} />
  </div>
</div>
{/snippet}

{#snippet suggestions()}
  {#if !locked && !loading && !isFreshChat && promptSuggestions.length > 0 && quickReplies.length === 0}
    <div aria-label="Suggested questions" class="flex flex-wrap gap-2">
      {#each promptSuggestions as s, i (s + String(i))}
        <button
          type="button"
          class="px-3 border text-[13px] cursor-pointer text-left max-w-full truncate bg-bg1 text-text1 h-9 rounded-full {wide ? 'border-popover-border hover:border-text3 hover:text-text0' : 'border-border'}"
          onclick={() => { input = s; tick().then(() => { resizeChatInput(); chatInputEl?.focus(); }); }}
        >{s}</button>
      {/each}
    </div>
  {/if}
{/snippet}

<style>
  /* Markdown styles scoped to AI message bubbles */
  :global(.chat-md) {
    word-break: break-word;
    overflow-wrap: break-word;
    font-family: 'Inter', system-ui, sans-serif;
  }
  :global(.chat-md :where(p, li, blockquote)) {
    overflow-wrap: break-word;
  }
  :global(.chat-md :where(p, ul, ol, pre, blockquote)) {
    margin: 0.4rem 0;
  }
  :global(.chat-md :where(ul, ol)) {
    padding-left: 1.1rem;
  }
  :global(.chat-md :where(ul)) {
    list-style-type: disc;
    list-style-position: outside;
  }
  :global(.chat-md :where(ol)) {
    list-style-type: decimal;
    list-style-position: outside;
  }
  :global(.chat-md :where(ul ul)) {
    list-style-type: circle;
  }
  :global(.chat-md :where(li)) {
    margin: 0.15rem 0;
  }
  :global(.chat-md :where(a)) {
    color: var(--teal);
    text-decoration: underline;
    text-underline-offset: 2px;
  }
  :global(.chat-md :where(code)) {
    font-size: 0.92em;
    padding: 0.12rem 0.3rem;
    border-radius: 0.45rem;
    background: var(--glass2);
    border: 1px solid var(--border);
  }
  :global(.chat-md :where(pre)) {
    overflow-x: auto;
    padding: 0.6rem 0.7rem;
    border-radius: 0.75rem;
    background: var(--bg0);
    border: 1px solid var(--border);
  }
  :global(.chat-md :where(pre code)) {
    padding: 0;
    border: 0;
    background: transparent;
  }

  /* Responsive tables in AI messages */
  :global(.chat-md :where(table)) {
    display: block;
    overflow-x: auto;
    -webkit-overflow-scrolling: touch;
    max-width: 100%;
    border-collapse: collapse;
    font-size: 0.8em;
    margin: 0.5rem 0;
    border-radius: 0.5rem;
  }
  :global(.chat-md :where(thead)) {
    background: var(--glass2);
  }
  :global(.chat-md :where(th)) {
    padding: 0.35rem 0.65rem;
    border: 1px solid var(--border);
    white-space: nowrap; /* header labels stay on one line */
    vertical-align: top;
    text-align: left;
    color: var(--teal);
    font-size: 0.9em;
  }
  :global(.chat-md :where(td)) {
    padding: 0.35rem 0.65rem;
    border: 1px solid var(--border);
    white-space: normal; /* allow wrapping */
    overflow-wrap: break-word;
    word-break: normal;
    vertical-align: top;
    max-width: 14rem; /* single cell can't blow out the table */
  }
  :global(.chat-md :where(td:first-child, th:first-child)) {
    min-width: 6.5rem;
  }
  :global(.chat-md :where(tbody tr:nth-child(even))) {
    background: var(--glass);
  }

  :global(.chat-md .chat-table-note) {
    margin-top: 0.6rem;
    font-size: 0.82em;
    color: var(--text2);
    line-height: 1.5;
  }

  /* KaTeX (inline + display) inherits bubble text color */
  :global(.chat-md .katex) {
    color: inherit;
    font-size: 1em;
  }
  :global(.chat-md .katex-display) {
    margin: 0.5rem 0;
    overflow-x: auto;
    overflow-y: hidden;
  }
</style>
