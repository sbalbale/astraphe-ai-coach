<script module lang="ts">
  /** Week or Month as last chosen, so coming back to Plan (nav or Back) keeps it for this session. */
  const lastView: { phone: 'week' | 'month'; wide: 'week' | 'month' } = { phone: 'week', wide: 'month' };
</script>

<script lang="ts">
  import { formatStepClock, formatStepDuration } from '$lib/utils/stepDuration';
  import { WEEKDAY_LETTERS } from '$lib/utils/week';
  import { powerBand } from '$lib/utils/powerBand';
  import { bpmRangeLabel } from '$lib/hrZoneDisplay';
  import { WEEK_STARTS_ON } from '$lib/utils/week';
  import type { Action } from 'svelte/action';
  import { untrack } from 'svelte';
  import EmptyStateCard from '$lib/components/ui/EmptyStateCard.svelte';
  import PremiumNote from '$lib/components/ui/PremiumNote.svelte';
  import { isPremiumRequired } from '$lib/apiError';
  import { zoneNumber } from '$lib/components/wide/today/todayWide';
  import { classifySession, formatPlanDuration, planTss, sessionKicker, titleHasDuration, titleWithDuration } from '$lib/components/plan/sessionLabels';
  import { plannedRpe, sessionIntervals } from '$lib/utils/sessionIntervals';
  import LoadErrorCard from '$lib/components/dashboard/LoadErrorCard.svelte';
  import UiIcon from '$lib/components/ui/UiIcon.svelte';
  import { errorMessage } from '$lib/api';
  import { confirm } from '$lib/confirm';
  import { authStore } from '$lib/stores/authStore.svelte';
  import { planStore } from '$lib/stores/planStore.svelte';
  import { trainingStore } from '$lib/stores/trainingStore.svelte';
  import { athleteStore } from '$lib/stores/athleteStore.svelte';
  import DatePicker from '$lib/components/DatePicker.svelte';
  import { page } from '$app/stores';
  import { goto } from '$app/navigation';
  import { pageHeader, claimPageHeader } from '$lib/stores/pageHeader.svelte';
  import MonthNavigator from '$lib/components/MonthNavigator.svelte';
  import { viewport } from '$lib/stores/viewport.svelte';
  import PlanWideHeader from '$lib/components/wide/plan/PlanWideHeader.svelte';
  import PlanMonthGrid from '$lib/components/wide/plan/PlanMonthGrid.svelte';
  import PlanWeekColumns from '$lib/components/wide/plan/PlanWeekColumns.svelte';
  import PlanInspector from '$lib/components/wide/plan/PlanInspector.svelte';
  import {
    fmtHoursMinutes,
    groupByIso,
    inverseChanges,
    monthWeeks,
    planDrop,
    toWideSession,
    totals,
    weekDaysFrom,
    type WideSession
  } from '$lib/components/wide/plan/planWide';
  import {
    addDays,
    addMonths,
    endOfMonth,
    endOfWeek,
    format,
    isSameDay,
    isSameMonth,
    startOfMonth,
    startOfWeek
  } from 'date-fns';
  import { extractFirstGfmPipeTable } from '$lib/coachMarkdownText';
  import { coachMarkdown } from '$lib/lazyCoachMarkdown.svelte';
  import type { Workout } from '$lib/types/training';
  import { modalDialog } from '$lib/actions/modalDialog';
  import { historyOverlay } from '$lib/actions/historyOverlay.svelte';
  import PlanSessionEditor from '$lib/components/plan/PlanSessionEditor.svelte';
  import { blankWorkout } from '$lib/utils/planEditor';
  import { sessionNotesSummary } from '$lib/utils/sessionNotes';
  import PlanLinkPanel from '$lib/components/linking/PlanLinkPanel.svelte';
  import PlanDayMark from '$lib/components/linking/PlanDayMark.svelte';
  import { dayMark, sessionLinkState, type SessionLinkState } from '$lib/utils/linking';

  type AgendaView = 'day' | 'week';

  type RawPlanItem = {
    type?: string;
    title?: string;
    duration?: string;
    tss?: number | string;
    note?: string;
    goal?: string;
    context?: string;
    status?: string;
    intensity?: string;
    blocks?: Array<string | { title?: string; duration?: string; target?: string; note?: string }>;
    structure?: Array<string | { title?: string; duration?: string; target?: string; note?: string }>;
  };

  type PlannedWorkout = RawPlanItem & {
    id: string;
    /** 1–5 from primary_zone (0: strength / mobility or unknown), as the wide calendar colours it. */
    zone: number;
    /** Raw training_plans.structure intervals (numeric targets) for the session sheet. */
    intervals?: Workout['structure'];
    isoDate: string; // yyyy-MM-dd (local)
    date: Date;
  };



  let agendaView = $state<AgendaView>('day');
  let selectedWorkout = $state<PlannedWorkout | null>(null);
  let removingPlanWorkout = $state(false);

  /** Real `training_plans.id` when this row comes from `/v1/training-plans` (`ai:<uuid>` display ids). */
  function backendTrainingPlanId(w: PlannedWorkout | null): string | null {
    const id = w?.id ?? '';
    if (!id.startsWith('ai:')) return null;
    return id.slice(3);
  }

  // Current month shown in the calendar (can be navigated independently).
  // Starts on the selected day's month: the store keeps the day when you leave Plan and come back.
  const storedDay = parseIsoLocal(trainingStore.selectedDate ?? '');
  let viewMonth = $state<Date>(startOfMonth(Number.isNaN(storedDay.getTime()) ? new Date() : storedDay));

  function parseIsoLocal(value: string): Date {
    // Local noon avoids timezone/DST edges shifting the date.
    const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
    if (!m) return new Date(NaN);
    const year = Number(m[1]);
    const monthIndex = Number(m[2]) - 1;
    const day = Number(m[3]);
    return new Date(year, monthIndex, day, 12, 0, 0, 0);
  }

  const selectedDate = $derived.by(() =>
    parseIsoLocal(trainingStore.selectedDate || format(new Date(), 'yyyy-MM-dd'))
  );

  const plannedWorkouts = $derived.by<PlannedWorkout[]>(() => {
    const intervalTarget = (i: Workout['structure'][number]): string | undefined => {
      const parts: string[] = [];
      if (typeof i.target_hr_zone === 'number') parts.push(`HR Z${i.target_hr_zone}`);
      if (typeof i.target_power_percent_ftp === 'number') parts.push(`${i.target_power_percent_ftp}% FTP`);
      return parts.length ? parts.join(' • ') : undefined;
    };

    const workouts = trainingStore.workouts ?? [];
    const byId = Array.from(new Map(workouts.map((w) => [w.id, w])).values());

    return byId
      .map((w) => ({
        id: `ai:${w.id}`,
        isoDate: w.date,
        date: parseIsoLocal(w.date),
        title: w.title,
        type: w.sport,
        intensity: w.primary_zone,
        zone: w.sport === 'strength' || w.sport === 'mobility' ? 0 : zoneNumber(w.primary_zone),
        duration: formatPlanDuration(w.duration_minutes),
        tss: planTss(w.projected_tss),
        context: w.description,
        intervals: sessionIntervals(w),
        structure: sessionIntervals(w).map((i) => ({
          title: i.name,
          duration: i.duration_minutes != null ? formatStepDuration(Number(i.duration_minutes)) : undefined,
          minutes: Number(i.duration_minutes) || undefined,
          target: intervalTarget(i),
          note: i.description
        }))
      }))
      .sort((a, b) => a.date.getTime() - b.date.getTime());
  });

  const workoutsByIso = $derived.by(() => {
    const map: Record<string, PlannedWorkout[]> = {};
    for (const w of plannedWorkouts) {
      const arr = map[w.isoDate] ?? [];
      arr.push(w);
      map[w.isoDate] = arr;
    }
    return map;
  });

  const selectedIso = $derived(trainingStore.selectedDate);
  const selectedRange = $derived.by(() => {
    if (agendaView === 'day') {
      const start = new Date(selectedDate.getFullYear(), selectedDate.getMonth(), selectedDate.getDate());
      const end = start;
      return { start, end };
    }
    const start = startOfWeek(selectedDate, { weekStartsOn: WEEK_STARTS_ON });
    const end = endOfWeek(selectedDate, { weekStartsOn: WEEK_STARTS_ON });
    return { start, end };
  });

  const agendaItems = $derived.by(() => {
    if (agendaView === 'day') return workoutsByIso[selectedIso] ?? [];
    const out: PlannedWorkout[] = [];
    for (let d = selectedRange.start; d <= selectedRange.end; d = addDays(d, 1)) {
      const iso = format(d, 'yyyy-MM-dd');
      const items = workoutsByIso[iso];
      if (items?.length) out.push(...items);
    }
    return out;
  });

  const gridStart = $derived(startOfWeek(startOfMonth(viewMonth), { weekStartsOn: WEEK_STARTS_ON }));
  const gridEnd = $derived(endOfWeek(endOfMonth(viewMonth), { weekStartsOn: WEEK_STARTS_ON }));
  const monthDays = $derived.by(() => {
    const out: Date[] = [];
    for (let d = gridStart; d <= gridEnd; d = addDays(d, 1)) out.push(d);
    return out;
  });

  const indicatorClass = (w: RawPlanItem) => {
    const intensity = (w.intensity ?? '').toLowerCase();
    const type = (w.type ?? '').toLowerCase();
    const title = (w.title ?? '').toLowerCase();
    const key = `${intensity} ${type} ${title}`;

    if (key.includes('endurance') || key.includes('easy') || key.includes('z2')) return 'bg-blue';
    if (key.includes('threshold') || key.includes('vo2') || key.includes('interval')) return 'bg-red';
    if (key.includes('recovery') || key.includes('rest')) return 'bg-teal';
    if (type.includes('run')) return 'bg-blue';
    if (type.includes('bike')) return 'bg-teal';
    return 'bg-amber';
  };

  const surfacePill =
    'inline-flex items-center gap-1 rounded-full border border-border bg-glass2 px-1 py-1 text-[12px] font-mono';

  const viewMonthRange = $derived.by(() => ({
    startIso: format(gridStart, 'yyyy-MM-dd'),
    endIso: format(gridEnd, 'yyyy-MM-dd')
  }));

  // Keyed on the range's strings, not the derived object: viewMonth is reassigned to an
  // equal month in several places, and each new object used to refetch the same range.
  const monthStartIso = $derived(viewMonthRange.startIso);
  const monthEndIso = $derived(viewMonthRange.endIso);
  /** A plan write just came back "premium required": act as free until the tier refresh lands. */
  let premiumLost = $state(false);
  const premium = $derived(authStore.premium && !premiumLost);
  // Premium gone (mid-flow 403, trial ended, downgraded on another device): nothing on this
  // page can be changed any more, so close the sheet and editor and forget the plan; the
  // premium note replaces it, and the header drops Week / Month.
  $effect(() => {
    if (premium) return;
    untrack(() => {
      selectedWorkout = null;
      removingPlanWorkout = false;
      editingWorkout = null;
      if (trainingStore.workouts.length || trainingStore.loadError) trainingStore.reset();
    });
  });
  $effect(() => {
    if (!premium) return;
    const start = monthStartIso;
    const end = monthEndIso;
    untrack(() => trainingStore.fetchWorkouts(start, end));
  });
  // The plan read itself came back "premium required" (the server is the judge): show the
  // premium note for this visit, quietly, and refresh the tier so the rest of the app agrees.
  $effect(() => {
    if (trainingStore.premiumRequired) untrack(onPlanReadRefused);
  });

  function toggleView(v: AgendaView) {
    agendaView = v;
  }

  function selectDate(d: Date) {
    trainingStore.selectedDate = format(d, 'yyyy-MM-dd');
    if (d.getFullYear() !== viewMonth.getFullYear() || d.getMonth() !== viewMonth.getMonth()) {
      viewMonth = startOfMonth(d);
    }
  }

  function onMonthChange(key: string) {
    const [y, m] = key.split('-').map(Number);
    if (key === format(new Date(), 'yyyy-MM')) {
      selectDate(new Date());
      return;
    }
    viewMonth = new Date(y, m - 1, 1);
    // Keep the selected day inside the month being shown (the day panel under the
    // calendar showed "MON 2 NOV · Nothing planned" beneath January).
    trainingStore.selectedDate = format(viewMonth, 'yyyy-MM-dd');
  }

  function jumpToToday() {
    selectDate(new Date());
  }

  function openWorkout(w: PlannedWorkout) {
    selectedWorkout = w;
  }

  function closeWorkout() {
    selectedWorkout = null;
    removingPlanWorkout = false;
  }

  /** The calendar + inspector layout needs about 1024 px: at 768 (iPad portrait) the 300 px
   *  inspector left each day ~40 px, so narrower wide screens get the phone layout, with the
   *  shell header's Week / Month toggle. */
  const wide = $derived(viewport.width >= 1024);

  // --- Manual edit (phone sheet and wide inspector share one editor) ---
  let editingWorkout = $state<Workout | null>(null);
  function editSelected() {
    const id = backendTrainingPlanId(selectedWorkout);
    editingWorkout = (id && trainingStore.workouts.find((x) => x.id === id)) || null;
  }
  /** Plan a new session by hand on `iso`. */
  function planNew(iso: string) {
    if (iso < todayIso) return; // the editor won't save a new session in the past either
    editingWorkout = blankWorkout(iso);
  }
  /** Throws ApiError when the save fails (the editor shows it and stays open). */
  async function saveEdit(w: Workout): Promise<void> {
    try {
      await trainingStore.updateWorkout(w, viewMonthRange.startIso, viewMonthRange.endIso);
    } catch (e) {
      onPlanWriteError(e);
      throw e;
    }
    if (!w.id) {
      // New session: show its day.
      selectDate(new Date(w.date + 'T12:00:00'));
      return;
    }
    // The sheet holds a snapshot: show the saved session (or close if it left this month).
    if (selectedWorkout && backendTrainingPlanId(selectedWorkout) === w.id) {
      selectedWorkout = plannedWorkouts.find((p) => backendTrainingPlanId(p) === w.id) ?? null;
    }
    // Wide: follow a session moved to another day.
    if (wide && wideSelId === w.id) selectDate(new Date(w.date + 'T12:00:00'));
  }

  /** The store's training_plans row behind a phone-view row (link fields, completed). */
  function rawPlan(w: PlannedWorkout | null): Workout | null {
    const id = backendTrainingPlanId(w);
    return id ? (trainingStore.workouts.find((x) => x.id === id) ?? null) : null;
  }
  /** Linked / done by hand / missed / not done yet (null when it isn't a plan row). */
  function linkStateOf(w: PlannedWorkout | null): SessionLinkState | null {
    const r = rawPlan(w);
    return r ? sessionLinkState(r, todayIso) : null;
  }
  /** Calendar mark for a day: its first session's state. */
  function dayMarkFor(iso: string) {
    const first = (workoutsByIso[iso] ?? [])[0];
    return dayMark(first ? linkStateOf(first) : null);
  }
  /** Spoken after a day's label on the calendar (the mark itself is visual). */
  const MARK_SUFFIX: Record<string, string> = { linked: ', completed', mark: ', done', missed: ', missed' };
  const STATE_LABEL: Record<SessionLinkState, string> = { linked: 'Linked', mark: 'Done', missed: 'Missed', today: '', future: '' };
  /** Throws ApiError on failure (PlanLinkPanel shows it). */
  async function setPlanDone(planId: string, done: boolean): Promise<void> {
    try {
      await trainingStore.setCompleted(planId, done, viewMonthRange.startIso, viewMonthRange.endIso);
    } catch (e) {
      onPlanWriteError(e);
      throw e;
    }
  }
  async function reloadPlan(): Promise<void> {
    await trainingStore.fetchWorkouts(viewMonthRange.startIso, viewMonthRange.endIso, { force: true });
  }

  async function removeSelectedTrainingPlan() {
    const planId = backendTrainingPlanId(selectedWorkout);
    if (!planId) return;
    const ok = await confirm({
      title: 'Remove from plan?',
      message:
        'This session will be removed from your calendar. You can add or schedule workouts again anytime.',
      confirmText: 'Remove',
      cancelText: 'Cancel',
      confirmTone: 'danger'
    });
    if (!ok) return;
    removingPlanWorkout = true;
    planActionError = null;
    try {
      await trainingStore.deleteTrainingPlan(planId, viewMonthRange.startIso, viewMonthRange.endIso);
      closeWorkout();
    } catch (e) {
      onPlanWriteError(e);
      planActionError = errorMessage(e, "Couldn't remove the session. Try again.");
    } finally {
      removingPlanWorkout = false;
    }
  }

  /** Copy header labels onto tbody cells for the stacked mobile layout (`::before { content: attr(data-label) }`). */
  const enhancePrescriptionTable: Action<HTMLElement> = (node) => {
    const run = () => {
      const table = node.querySelector('table');
      if (!table) return;
      const headers = [...table.querySelectorAll('thead th')].map(
        (th) => th.textContent?.trim() ?? ''
      );
      for (const tr of table.querySelectorAll('tbody tr')) {
        tr.querySelectorAll('td').forEach((td, i) => {
          td.setAttribute('data-label', headers[i] ?? `Column ${i + 1}`);
        });
      }
    };
    queueMicrotask(run);
    return { update: run };
  };

  const SESSION_CONTEXT_FALLBACK = 'No additional context provided for this session yet.';

  /**
   * Desktop (sm+): fixed table + column weights. Mobile: thead hidden, one card per tbody row,
   * each cell is label-above-value (needs `enhancePrescriptionTable` for `data-label`).
   */
  const prescriptionProseClass =
    [
      'prose prose-invert max-w-none prose-table:my-0 prose-th:text-blue prose-th:font-mono',
      'text-[13px] leading-relaxed text-text0 [&_table]:my-0 [&_table]:w-full [&_table]:border-collapse',
      /* Mobile: stack — no squeezed fixed columns */
      'max-sm:[&_table]:block max-sm:[&_thead]:hidden max-sm:[&_tbody]:block max-sm:[&_table]:border-0',
      'max-sm:[&_tbody_tr]:block max-sm:[&_tbody_tr]:mb-3 max-sm:[&_tbody_tr]:last:mb-0 max-sm:[&_tbody_tr]:rounded-lg max-sm:[&_tbody_tr]:border max-sm:[&_tbody_tr]:border-border/45 max-sm:[&_tbody_tr]:bg-glass max-sm:[&_tbody_tr]:p-3',
      'max-sm:[&_tbody_td]:flex max-sm:[&_tbody_td]:min-w-0 max-sm:[&_tbody_td]:flex-col max-sm:[&_tbody_td]:items-stretch max-sm:[&_tbody_td]:gap-1 max-sm:[&_tbody_td]:border-0 max-sm:[&_tbody_td]:py-2.5 max-sm:[&_tbody_td]:px-0 max-sm:[&_tbody_td]:first:pt-0 max-sm:[&_tbody_td]:last:pb-0',
      'max-sm:[&_tbody_td]:[word-break:normal] max-sm:[&_tbody_td]:before:font-mono max-sm:[&_tbody_td]:before:text-[11px] max-sm:[&_tbody_td]:before:text-text1 max-sm:[&_tbody_td]:before:leading-snug max-sm:[&_tbody_td]:before:content-[attr(data-label)] max-sm:[&_tbody_td]:before:text-left',
      'max-sm:[&_tbody_td]:not(:last-child):border-b max-sm:[&_tbody_td]:not(:last-child):border-border/30',
      /* Desktop table */
      'sm:[&_table]:table-fixed sm:[&_table]:min-w-0',
      'sm:[&_th]:align-top sm:[&_td]:align-top sm:[&_th]:[word-break:normal] sm:[&_td]:[word-break:normal]',
      'sm:[&_th:nth-child(1)]:w-[16%] sm:[&_th:nth-child(2)]:w-[14%] sm:[&_th:nth-child(3)]:w-[22%] sm:[&_th:nth-child(4)]:min-w-0 sm:[&_th:nth-child(4)]:w-[48%]',
      'sm:[&_table]:rounded-none sm:[&_table]:border sm:[&_table]:border-border/50',
      'sm:[&_thead]:border-b sm:[&_thead]:border-border/50 sm:[&_thead]:bg-blue/10',
      'sm:[&_thead_th]:border-border/40 sm:[&_thead_th]:px-3 sm:[&_thead_th]:py-2 sm:[&_thead_th]:text-left',
      'sm:[&_tbody_td]:border-t sm:[&_tbody_td]:border-border/35 sm:[&_tbody_td]:px-3 sm:[&_tbody_td]:py-2',
      'sm:[&_tbody_tr:nth-child(even)]:bg-glass',
      'sm:[&_th:nth-child(2)]:text-center sm:[&_td:nth-child(2)]:text-center sm:[&_th:nth-child(2)]:font-mono sm:[&_td:nth-child(2)]:font-mono',
      'sm:[&_th:nth-child(3)]:text-center sm:[&_td:nth-child(3)]:text-center sm:[&_th:nth-child(3)]:font-mono sm:[&_td:nth-child(3)]:font-mono'
    ].join(' ');

  const coachNotesMarkdownProseClass =
    'prose prose-invert max-w-none text-[14px] leading-relaxed text-text0 prose-p:my-2 prose-ul:my-2';

  // The renderer is lazy (keeps KaTeX out of the Plan chunk): fetch it once a session sheet opens.
  $effect(() => {
    if (selectedWorkout) void coachMarkdown.load();
  });

  const sessionDetailContext = $derived.by(() => {
    const w = selectedWorkout;
    if (!w) {
      return {
        coachNotes: '',
        prescriptionMarkdown: '',
        hasPrescriptionTable: false,
        contextIsMarkdownTable: false
      };
    }
    const rawContext = w.note ?? w.goal ?? w.context ?? SESSION_CONTEXT_FALLBACK;
    const { tableMarkdown, remainder } = extractFirstGfmPipeTable(rawContext);
    const hasPrescriptionTable = Boolean(tableMarkdown?.length);
    return {
      coachNotes: remainder,
      prescriptionMarkdown: tableMarkdown ?? '',
      hasPrescriptionTable,
      contextIsMarkdownTable: hasPrescriptionTable
    };
  });

  const stepsFor = (w: PlannedWorkout) => {
    const arr = (w.blocks ?? w.structure) as PlannedWorkout['blocks'] | undefined;
    if (Array.isArray(arr) && arr.length) return arr;
    const duration = (w.duration ?? '').toString().trim();
    const t = (w.type ?? '').toString().trim();
    return [
      `Warm up — 10 min easy (${t || 'session'})`,
      `Main set — ${duration || 'Work'} @ target (see coach notes)`,
      'Cool down — 5–10 min easy + mobility'
    ];
  };

  // --- Design view (Week / Month / Session sheet) ---
  let planView = $state<'week' | 'month'>(lastView.phone);
  $effect(() => {
    lastView.phone = planView;
  });
  const todayIso = format(new Date(), 'yyyy-MM-dd');
  // Week view is always the current week.
  const weekStart = startOfWeek(new Date(), { weekStartsOn: WEEK_STARTS_ON });
  $effect(() => {
    // Phone week view only: the wide week view navigates to any week itself.
    if (planView !== 'week' || wide) return;
    const iso = trainingStore.selectedDate;
    const startIso = format(weekStart, 'yyyy-MM-dd');
    const endIso = format(addDays(weekStart, 6), 'yyyy-MM-dd');
    if (!iso || iso < startIso || iso > endIso) selectDate(new Date());
    // The store only holds the fetched month's grid. After browsing another month in
    // Month view, come back to a month whose grid contains this week, or the week
    // shows "Nothing planned" every day. (Either month a week touches covers it.)
    const weekMonths = [format(weekStart, 'yyyy-MM'), format(addDays(weekStart, 6), 'yyyy-MM')];
    if (!weekMonths.includes(format(viewMonth, 'yyyy-MM'))) viewMonth = startOfMonth(new Date());
  });
  const weekDays = $derived(Array.from({ length: 7 }, (_, i) => addDays(weekStart, i)));
  const dayItems = $derived(workoutsByIso[selectedIso] ?? []);
  const laterThisWeek = $derived.by(() => {
    const out: PlannedWorkout[] = [];
    for (const d of weekDays) {
      const iso = format(d, 'yyyy-MM-dd');
      if (iso > selectedIso) out.push(...(workoutsByIso[iso] ?? []));
    }
    return out;
  });

  function durationMinutes(w: RawPlanItem): number {
    const m = /(\d+(?:\.\d+)?)/.exec(String(w.duration ?? ''));
    return m ? Math.round(Number(m[1])) : 0;
  }

  /** Session category → colour/label (shared with phone Today). */
  function classify(w: RawPlanItem & { zone?: number }): { color: string; label: string } {
    return classifySession({ sport: w.type, zone: w.zone, intensity: w.intensity, title: w.title });
  }
  /** "Key session · Row" for the sheet header; no repeat when the category is the sport ("Strength"). */
  function sheetKicker(w: PlannedWorkout): string {
    return sessionKicker(sessionLabel(w), w.type);
  }
  /** A write was refused because the account has no premium access any more (trial ended,
   * downgraded): close the sheet and editor, drop the plan and show the premium note at once,
   * then refresh the tier (which keeps the note, or brings the plan back if it was a blip). */
  function onPlanWriteError(e: unknown) {
    if (!isPremiumRequired(e)) return;
    premiumLost = true;
    void authStore.refreshUser({ token: true }).finally(() => (premiumLost = false));
  }
  /** A plan read was refused with the premium 403. Unlike a write, this keeps the premium note
   * up after the refresh too, so a tier the app still thinks is premium can't loop the read. */
  function onPlanReadRefused() {
    if (premiumLost) return;
    premiumLost = true;
    void authStore.refreshUser({ token: true });
  }
  const sessionColor = (w: RawPlanItem) => classify(w).color;
  const sessionLabel = (w: RawPlanItem) => classify(w).label;
  const SESSION_LEGEND = [
    { label: 'VO2', color: 'var(--zone-5)' },
    { label: 'Threshold', color: 'var(--zone-4)' },
    { label: 'Tempo', color: 'var(--zone-3)' },
    { label: 'Endurance', color: 'var(--zone-2)' },
    { label: 'Recovery', color: 'var(--zone-1)' },
    { label: 'Strength', color: 'var(--text2)' }
  ];

  /** Intensity zone (1-5) from a step target like "92% FTP" or "HR Z3". */
  function targetZone(target?: string): number {
    const t = target ?? '';
    const hr = /Z\s?(\d)/i.exec(t);
    if (hr) return Math.min(5, Math.max(1, Number(hr[1])));
    const ftp = /(\d+)\s*%\s*FTP/i.exec(t);
    if (ftp) {
      const p = Number(ftp[1]);
      return p < 56 ? 1 : p < 76 ? 2 : p < 91 ? 3 : p < 106 ? 4 : 5;
    }
    return 0;
  }
  type DesignStep = { title: string; duration?: string; target?: string; note?: string; minutes: number; hard: boolean; color: string };
  function structuredSteps(w: PlannedWorkout): DesignStep[] {
    const arr = (w.blocks ?? w.structure) as PlannedWorkout['blocks'] | undefined;
    if (!Array.isArray(arr)) return [];
    return arr.map((step) => {
      if (typeof step === 'string') return { title: step, minutes: 1, hard: false, color: 'var(--bg3)' };
      const z = targetZone(step.target);
      const minutes = (step as { minutes?: number }).minutes ?? (() => { const m = /(\d+)/.exec(step.duration ?? ''); return m ? Number(m[1]) : 1; })();
      return {
        title: step.title ?? 'Step',
        duration: step.duration?.replace(/\s*min$/, '′'),
        target: step.target,
        note: step.note,
        minutes,
        hard: z >= 4,
        color: z > 0 ? `var(--zone-${z})` : 'var(--bg3)'
      };
    });
  }

  const periodSummary = $derived.by(() => {
    const items =
      planView === 'week'
        ? weekDays.flatMap((d) => workoutsByIso[format(d, 'yyyy-MM-dd')] ?? [])
        : plannedWorkouts.filter((w) => isSameMonth(w.date, viewMonth));
    const mins = items.reduce((a, w) => a + durationMinutes(w), 0);
    const time = `${Math.floor(mins / 60)}h ${String(mins % 60).padStart(2, '0')}m`;
    return `${items.length} session${items.length === 1 ? '' : 's'} · ${time}`;
  });

  // --- No plan at all (design: empty states, page 7) ---
  /** Anything planned from today over the next 8 weeks (null until checked). */
  let upcomingStatus = $state<'pending' | 'loaded' | 'failed'>('pending');
  let upcomingRange = $state<[string, string] | null>(null);
  /** Read from the shared cache, so a background refresh (after the coach builds a plan) counts. */
  const upcomingChecked = $derived<boolean | null>(
    upcomingStatus === 'failed'
      ? true // unknown: never offer "Build my plan" on a failure
      : upcomingStatus === 'loaded' && upcomingRange
        ? planStore.slice(upcomingRange[0], upcomingRange[1]).length > 0
        : null
  );
  /** Bumped by Retry to run the upcoming check again. */
  let upcomingAttempt = $state(0);
  $effect(() => {
    if (!premium) return;
    void upcomingAttempt;
    let cancelled = false;
    const to = format(addDays(new Date(), 56), 'yyyy-MM-dd');
    // Once per load (and per Retry). It used to re-run on every store reload, which sent the
    // same 8-week request 5–6 times per visit; a session added or built here lands in the
    // store, which `storeHasUpcoming` already covers. Through the shared plan cache, only the
    // days the month grid isn't already loading are requested.
    const from = todayIso;
    planStore.ensureRange(from, to).then(
      () => {
        if (cancelled) return;
        upcomingRange = [from, to];
        upcomingStatus = 'loaded';
      },
      (e) => {
        if (cancelled) return;
        upcomingStatus = 'failed';
        if (isPremiumRequired(e)) onPlanReadRefused();
      }
    );
    return () => {
      cancelled = true;
    };
  });
  const storeHasUpcoming = $derived(trainingStore.workouts.some((w) => w.date >= todayIso));
  const hasUpcoming = $derived(storeHasUpcoming ? true : upcomingChecked);
  /** The month couldn't be loaded: show an error with Retry, not an empty calendar. */
  const planLoadFailed = $derived(trainingStore.loadError && !trainingStore.isLoading);
  /** Only for athletes with no plan at all, never for an ordinary empty week. */
  const noPlanYet = $derived(
    !planLoadFailed && !trainingStore.isLoading && plannedWorkouts.length === 0 && hasUpcoming === false
  );
  /** Nothing loaded yet and the upcoming check hasn't answered: hold a skeleton, so an athlete
   * with no plan doesn't see the empty week flash before the "No plan yet" screen. */
  const planCheckPending = $derived(!planLoadFailed && plannedWorkouts.length === 0 && hasUpcoming === null);
  function retryPlanLoad() {
    void reloadPlan();
    upcomingAttempt++;
  }

  const PLAN_GOALS = [
    { title: 'Raise my FTP', sub: '8–12 week build', prompt: 'Build me an 8–12 week plan to raise my FTP.' },
    { title: 'Ride a century', sub: 'Event date', prompt: 'Build me a plan to ride a century. My event date is ' },
    { title: 'Triathlon', sub: 'Swim · bike · run', prompt: 'Build me a triathlon plan covering swim, bike and run.' },
    { title: 'Stay fit', sub: 'Flexible weeks', prompt: 'Build me a flexible plan to stay fit around a busy schedule.' }
  ];
  function askCoach(prompt: string) {
    goto(`/chat?prompt=${encodeURIComponent(prompt)}`);
  }

  $effect.pre(() => {
    const releaseHeader = claimPageHeader();
    // Free: the premium note has no weeks or months to switch between.
    if (!premium || noPlanYet || planCheckPending) return releaseHeader;
    pageHeader.eyebrow = planLoadFailed ? '' : periodSummary;
    // Wide: the page draws the design's header (arrows + Today + Week/Month) itself.
    pageHeader.hideOnWide = wide;
    pageHeader.segments = [
      { value: 'week', label: 'Week' },
      { value: 'month', label: 'Month' }
    ];
    pageHeader.segment = planView;
    pageHeader.onSegment = (v) => (planView = v as 'week' | 'month');
    return releaseHeader;
  });

  // --- Session sheet: interactive profile + per-step detail ---
  let stepIdx = $state(0);
  let sheetExpanded = $state(false);
  let sheetMode = $state<'none' | 'move' | 'swap'>('none');
  let moveDate = $state('');
  let savingPlan = $state(false);
  let planActionError = $state<string | null>(null);
  $effect(() => {
    void selectedWorkout?.id;
    stepIdx = 0;
    sheetExpanded = false;
    sheetMode = 'none';
    planActionError = null;
  });

  // Deep link from Today / a workout: /plan?session=<id>[&date=yyyy-MM-dd] selects that day and
  // opens the session. With a date in another month, that month is loaded first.
  let openedFromLink: string | null = null;
  let jumpedForLink: string | null = null;
  $effect(() => {
    const wanted = $page.url.searchParams.get('session');
    if (!wanted || wanted === openedFromLink) return;
    const match = plannedWorkouts.find((w) => backendTrainingPlanId(w) === wanted);
    if (!match) {
      const day = $page.url.searchParams.get('date');
      if (day && /^\d{4}-\d{2}-\d{2}$/.test(day) && jumpedForLink !== wanted) {
        jumpedForLink = wanted;
        selectDate(new Date(day + 'T12:00:00'));
      }
      return;
    }
    openedFromLink = wanted;
    // Wide: the inspector shows this session too, not the day's first one.
    wideSelId = wanted;
    selectDate(match.date);
    // Drop ?session= first, then open: the sheet's Back entry must sit on the clean URL.
    void goto('/plan', { replaceState: true, keepFocus: true, noScroll: true }).then(() => openWorkout(match));
  });

  /** Other sessions in the same Monday–Sunday week, for Swap. */
  function swapCandidates(w: PlannedWorkout): PlannedWorkout[] {
    const start = startOfWeek(w.date, { weekStartsOn: WEEK_STARTS_ON });
    const out: PlannedWorkout[] = [];
    for (let i = 0; i < 7; i++) {
      const iso = format(addDays(start, i), 'yyyy-MM-dd');
      // Sessions on other days that could move themselves: not done, and not on a past day.
      for (const o of workoutsByIso[iso] ?? []) {
        if (o.isoDate === w.isoDate || !backendTrainingPlanId(o) || o.isoDate < todayIso || rawPlan(o)?.completed) continue;
        out.push(o);
      }
    }
    return out;
  }

  async function applySchedule(changes: { id: string; date: string }[], focusIso: string) {
    savingPlan = true;
    planActionError = null;
    try {
      try {
        await trainingStore.rescheduleWorkouts(changes, viewMonthRange.startIso, viewMonthRange.endIso);
      } catch (e) {
        onPlanWriteError(e);
        planActionError = errorMessage(e, "Couldn't update the plan. Try again.");
        return;
      }
      closeWorkout();
      selectDate(parseIsoLocal(focusIso));
    } finally {
      savingPlan = false;
    }
  }

  function moveSession(w: PlannedWorkout, iso: string) {
    const id = backendTrainingPlanId(w);
    if (!id || !iso || iso === w.isoDate) return;
    if (iso < todayIso) {
      planActionError = 'Pick today or a later day.';
      return;
    }
    return applySchedule([{ id, date: iso }], iso);
  }

  function swapSessions(a: PlannedWorkout, b: PlannedWorkout) {
    const idA = backendTrainingPlanId(a);
    const idB = backendTrainingPlanId(b);
    if (!idA || !idB) return;
    return applySchedule(
      [
        { id: idA, date: b.isoDate },
        { id: idB, date: a.isoDate }
      ],
      b.isoDate
    );
  }
  const planFtp = $derived(Number(athleteStore.profile?.ftp_watts) || 0);
  const ZONE_NAMES: Record<number, string> = { 1: 'Recovery', 2: 'Endurance', 3: 'Tempo', 4: 'Threshold', 5: 'VO2max' };
  const RPE: Record<number, string> = { 1: '1–2 / 10', 2: '3–4 / 10', 3: '5–6 / 10', 4: '7–8 / 10', 5: '9–10 / 10' };
  const PROFILE_H = 96;
  const PROFILE_TOP = 14; // the dashed 100% FTP line

  function hrRange(zone: number): string | undefined {
    const z = (athleteStore.profile?.hr_zones?.zones ?? []).find((x: { zone: number }) => x.zone === zone);
    if (!z) return undefined;
    return bpmRangeLabel(z.min, z.max, 'bpm');
  }
  // Steps can be fractional minutes (1:30 = 1.5): clock times and lengths keep the seconds.
  const mmss = formatStepClock;
  const stepLen = formatStepDuration;

  type SessionStep = {
    title: string;
    note?: string;
    minutes: number;
    zone: number;
    color: string;
    watts?: string;
    pctLabel?: string;
    target?: string;
    hr?: string;
    rpe?: string;
    sub: string;
    start: string;
    window: string;
    barHeight: number;
    isRest: boolean;
    restHr?: string;
  };

  function sessionSteps(w: PlannedWorkout): SessionStep[] {
    const raw = (w.intervals ?? []).filter(Boolean);
    let t = 0;
    const base = raw.map((i) => {
      const minutes = Math.max(0, Number(i.duration_minutes) || 0);
      const pct = typeof i.target_power_percent_ftp === 'number' ? i.target_power_percent_ftp : null;
      const hrZone = typeof i.target_hr_zone === 'number' ? i.target_hr_zone : null;
      const zone = pct != null ? targetZone(`${pct}% FTP`) : hrZone ?? 0;
      const start = t;
      t += minutes;
      // Prescribed targets are a single % of FTP; show the same ±5% band planned vs actual uses.
      const watts = pct != null && planFtp ? `${powerBand(planFtp, pct).join('–')} W` : undefined;
      return {
        title: i.name || 'Step',
        note: i.description,
        minutes,
        zone,
        color: zone > 0 ? `var(--zone-${zone})` : 'var(--text2)',
        watts,
        pctLabel: pct != null ? `${pct}% FTP` : undefined,
        target: hrZone != null ? `Z${hrZone} HR` : undefined,
        hr: zone > 0 ? hrRange(zone) : undefined,
        rpe: zone > 0 ? RPE[zone] : undefined,
        start: mmss(start),
        window: `${mmss(start)}–${mmss(start + minutes)}`,
        barHeight: pct != null
          ? Math.max(8, Math.round((Math.min(pct, 130) / 100) * (PROFILE_H - PROFILE_TOP)))
          : zone > 0 ? 14 + zone * 12 : 20,
        sub: '',
        isRest: false
      } as SessionStep;
    });
    // Gym / mobility blocks carry no zone: their target is the planned effort.
    const gymRpe = plannedRpe(w.type);
    if (gymRpe != null) {
      return base.map((s) => ({ ...s, target: `RPE ${gymRpe}`, rpe: `${gymRpe} / 10`, sub: s.note || `RPE ${gymRpe}` }));
    }
    return base.map((s, i) => {
      const between = s.zone === 1 && (base[i - 1]?.zone ?? 0) >= 3 && (base[i + 1]?.zone ?? 0) >= 3;
      const sub = between
        ? `Easy spin${s.hr ? ` · HR ${s.hr}` : ''}`
        : [s.zone > 0 ? `Z${s.zone}` : null, s.pctLabel ?? s.target ?? null].filter(Boolean).join(' · ') || (s.note ?? '');
      return { ...s, sub, isRest: between, restHr: between ? hrRange(1) : undefined };
    });
  }

  function profileTicks(total: number): number[] {
    if (total <= 0) return [0];
    const step = total / 4;
    // Rounded to 5 min, so short sessions repeat values (15 min → 0,5,10,10,15); the
    // ticks are an each-key, so keep them unique.
    return [...new Set([0, 1, 2, 3].map((i) => Math.round((i * step) / 5) * 5).concat(total))];
  }

  // --- Wide (tablet / desktop): month or week calendar + inspector (design: WPlan) ---
  let wideView = $state<'week' | 'month'>(lastView.wide);
  $effect(() => {
    lastView.wide = wideView;
  });
  const wideSessions = $derived.by<WideSession[]>(() => {
    const unique = Array.from(new Map((trainingStore.workouts ?? []).map((w) => [w.id, w])).values());
    return unique.map((w) => toWideSession(w, planFtp));
  });
  const wideByIso = $derived(groupByIso(wideSessions));
  const wideWeekStart = $derived(startOfWeek(selectedDate, { weekStartsOn: WEEK_STARTS_ON }));
  const wideWeekDays = $derived(weekDaysFrom(wideWeekStart));
  const wideMonthWeeks = $derived(monthWeeks(viewMonth));
  const wideDaySessions = $derived(wideByIso[selectedIso] ?? []);
  let wideSelId = $state<string | null>(null);
  const wideSelected = $derived(
    wideDaySessions.find((s) => s.id === wideSelId) ?? wideDaySessions[0] ?? null
  );
  let wideDragId = $state<string | null>(null);
  let wideSaving = $state(false);
  let wideError = $state<string | null>(null);
  let wideToast = $state<{ message: string; canUndo: boolean; undo: { id: string; date: string }[] } | null>(null);

  const wideTitle = $derived(
    wideView === 'month'
      ? format(viewMonth, viewMonth.getFullYear() === new Date().getFullYear() ? 'MMMM' : 'MMMM yyyy')
      : `${format(wideWeekDays[0], 'd MMM')} – ${format(wideWeekDays[6], 'd MMM')}`
  );
  const wideKicker = $derived.by(() => {
    if (planLoadFailed) return '';
    if (wideView === 'month') {
      const days = wideMonthWeeks.flat().filter((d) => isSameMonth(d, viewMonth));
      const t = totals(days, wideByIso);
      return `${t.count} session${t.count === 1 ? '' : 's'} · ${fmtHoursMinutes(t.minutes)} · ${t.tss} TSS planned`;
    }
    const weeksAway = Math.round((wideWeekStart.getTime() - weekStart.getTime()) / (7 * 86_400_000));
    const rel =
      weeksAway === 0 ? 'This week' : weeksAway === 1 ? 'Next week' : weeksAway === -1 ? 'Last week' : `Week of ${format(wideWeekStart, 'd MMM')}`;
    const t = totals(wideWeekDays, wideByIso);
    return `${rel} · ${t.count} session${t.count === 1 ? '' : 's'} · ${t.tss} TSS`;
  });
  const wideAtToday = $derived(
    selectedIso === todayIso &&
      (wideView === 'month' ? isSameMonth(viewMonth, new Date()) : isSameDay(wideWeekStart, weekStart))
  );

  function wideClearNotes() {
    wideToast = null;
    wideError = null;
  }

  function widePick(iso: string) {
    if (iso !== selectedIso) wideSelId = null;
    trainingStore.selectedDate = iso;
  }

  function wideStep(dir: 1 | -1) {
    wideClearNotes();
    wideSelId = null;
    if (wideView === 'month') {
      const m = startOfMonth(addMonths(viewMonth, dir));
      viewMonth = m;
      trainingStore.selectedDate = isSameMonth(m, new Date()) ? todayIso : format(m, 'yyyy-MM-dd');
      return;
    }
    const ws = addDays(wideWeekStart, 7 * dir);
    const inWeek = todayIso >= format(ws, 'yyyy-MM-dd') && todayIso <= format(addDays(ws, 6), 'yyyy-MM-dd');
    trainingStore.selectedDate = inWeek ? todayIso : format(ws, 'yyyy-MM-dd');
    // The store holds the month grid; the grid of the week-start's month covers the whole week.
    viewMonth = startOfMonth(ws);
  }

  function wideToday() {
    wideClearNotes();
    wideSelId = null;
    viewMonth = startOfMonth(new Date());
    trainingStore.selectedDate = todayIso;
  }

  function wideSetView(v: 'week' | 'month') {
    wideView = v;
    viewMonth = startOfMonth(v === 'week' ? wideWeekStart : selectedDate);
  }

  async function wideApply(changes: { id: string; date: string }[], message: string, focusIso: string, undoable = true) {
    const before = Object.fromEntries(wideSessions.map((s) => [s.id, s.isoDate]));
    wideSaving = true;
    wideError = null;
    try {
      try {
        await trainingStore.rescheduleWorkouts(changes, viewMonthRange.startIso, viewMonthRange.endIso);
      } catch (e) {
        onPlanWriteError(e);
        wideError = errorMessage(e, "Couldn't update the plan. Try again.");
        wideToast = null;
        return;
      }
      trainingStore.selectedDate = focusIso;
      wideSelId = changes[0]?.id ?? null;
      wideToast = undoable ? { message, canUndo: true, undo: inverseChanges(changes, before) } : { message, canUndo: false, undo: [] };
    } finally {
      wideSaving = false;
    }
  }

  function wideDrop(fromId: string, toIso: string) {
    wideDragId = null;
    if (wideSaving) return;
    const from = wideSessions.find((s) => s.id === fromId);
    if (!from) return;
    const changes = planDrop(from, toIso, wideByIso, todayIso);
    if (!changes) return;
    const day = format(parseIsoLocal(toIso), 'EEE d MMM');
    const other = changes.length > 1 ? wideSessions.find((s) => s.id === changes[1].id) : null;
    const message = other ? `${from.title} swapped with ${other.title} (${day})` : `${from.title} moved to ${day}`;
    void wideApply(changes, message, toIso);
  }

  function wideUndo() {
    const t = wideToast;
    if (!t?.undo.length) return;
    const focus = t.undo[0].date;
    void wideApply(t.undo, 'Change undone', focus, false);
  }

  async function wideRemove() {
    const s = wideSelected;
    if (!s) return;
    const ok = await confirm({
      title: 'Remove from plan?',
      message: 'This session will be removed from your calendar. You can add or schedule workouts again anytime.',
      confirmText: 'Remove',
      cancelText: 'Cancel',
      confirmTone: 'danger'
    });
    if (!ok) return;
    wideSaving = true;
    wideError = null;
    try {
      await trainingStore.deleteTrainingPlan(s.id, viewMonthRange.startIso, viewMonthRange.endIso);
      wideSelId = null;
      wideToast = { message: `${s.title} removed.`, canUndo: false, undo: [] };
    } catch (e) {
      onPlanWriteError(e);
      wideError = errorMessage(e, "Couldn't remove the session. Try again.");
    } finally {
      wideSaving = false;
    }
  }

  function wideOpenFull() {
    const s = wideSelected;
    if (!s) return;
    const match = plannedWorkouts.find((w) => backendTrainingPlanId(w) === s.id);
    if (match) openWorkout(match);
  }
</script>

{#snippet planLoadError()}
  <LoadErrorCard
    title="Couldn't load your plan"
    message="Your sessions are still saved. Check your connection and try again"
    retrying={trainingStore.isLoading}
    compact={!wide}
    onretry={retryPlanLoad}
  />
{/snippet}

{#if wide && premium && !planCheckPending && !noPlanYet}
  <!-- Wide: calendar (month grid or week columns) + inspector, flush to the content edges. -->
  <div class="flex-1 min-h-[640px] -mr-10 -my-8 flex">
    <div class="flex-1 min-w-0 flex flex-col gap-4 py-8 pr-7">
      <PlanWideHeader
        kicker={wideKicker}
        title={wideTitle}
        view={wideView}
        atToday={wideAtToday}
        onprev={() => wideStep(-1)}
        onnext={() => wideStep(1)}
        ontoday={wideToday}
        onview={wideSetView}
      />
      {#if planLoadFailed}
        <div class="flex-1">{@render planLoadError()}</div>
      {:else if trainingStore.isLoading && wideSessions.length === 0}
        <div aria-busy="true" aria-label="Loading plan" class="flex-1 rounded-[14px] bg-bg2 animate-pulse"></div>
      {:else if wideView === 'month'}
        <PlanMonthGrid
          weeks={wideMonthWeeks}
          {viewMonth}
          byIso={wideByIso}
          {selectedIso}
          {todayIso}
          dragId={wideDragId}
          selectedId={wideSelected?.id ?? null}
          onpick={widePick}
          onpicksession={(iso, id) => {
            widePick(iso);
            wideSelId = id;
          }}
          ondragstart={(id) => (wideDragId = id)}
          ondragend={() => (wideDragId = null)}
          ondrop={wideDrop}
        />
      {:else}
        <PlanWeekColumns
          days={wideWeekDays}
          byIso={wideByIso}
          {selectedIso}
          {todayIso}
          dragId={wideDragId}
          selectedId={wideSelected?.id ?? null}
          onpick={widePick}
          onpicksession={(iso, id) => {
            widePick(iso);
            wideSelId = id;
          }}
          ondragstart={(id) => (wideDragId = id)}
          ondragend={() => (wideDragId = null)}
          ondrop={wideDrop}
        />
      {/if}
    </div>
    {#if !planLoadFailed}
    <PlanInspector
      date={selectedDate}
      {todayIso}
      sessions={wideDaySessions}
      selected={wideSelected}
      weekDays={wideWeekDays}
      byIso={wideByIso}
      saving={wideSaving}
      error={wideError}
      toast={wideToast}
      narrow={!viewport.landscape}
      onselect={(id) => (wideSelId = id)}
      onmove={(iso) => wideSelected && wideDrop(wideSelected.id, iso)}
      onswap={() =>
        wideSelected &&
        askCoach(`Swap my ${wideSelected.title} on ${format(selectedDate, 'EEEE d MMMM')} for a different session: `)}
      onadd={() => planNew(format(selectedDate, 'yyyy-MM-dd'))}
      onask={() => askCoach(`Add a session to my plan on ${format(selectedDate, 'EEEE d MMMM')}: `)}
      onremove={wideRemove}
      onedit={() => (editingWorkout = (wideSelected && trainingStore.workouts.find((x) => x.id === wideSelected?.id)) || null)}
      plan={wideSelected ? (trainingStore.workouts.find((x) => x.id === wideSelected.id) ?? null) : null}
      onsetdone={(done) => (wideSelected ? setPlanDone(wideSelected.id, done) : Promise.resolve())}
      onlinkchanged={reloadPlan}
      onopen={wideOpenFull}
      onundo={wideUndo}
      ondismiss={() => (wideToast = null)}
    />
    {/if}
  </div>
{:else}
<div class="flex flex-col gap-4">
  {#if !premium}
    <PremiumNote feature="plan" />
  {:else if planLoadFailed}
    {@render planLoadError()}
  {:else if planCheckPending}
    <div aria-busy="true" aria-label="Loading plan" class="flex flex-col gap-4">
      <div class="h-[72px] rounded-[14px] bg-bg2 animate-pulse"></div>
      <div class="h-[220px] rounded-[24px] bg-bg2 animate-pulse"></div>
    </div>
  {:else if noPlanYet}
    <EmptyStateCard
      icon="calendar-plus"
      tone="neutral"
      eyebrow="Nothing yet"
      title="No plan yet"
      message="Pick a goal and your coach builds your first four weeks around the days you can train. You can change anything after."
      actionLabel="Build my plan"
      onAction={() => askCoach("Build me a training plan. Here's my goal: ")}
      secondaryLabel="Add a single workout"
      onSecondary={() => askCoach('Add a single workout to my plan: ')}
    />
    <p class="font-mono text-[12px] text-text2 mt-2 mb-0 px-1">Or start from a goal</p>
    <div class="grid grid-cols-2 gap-3">
      {#each PLAN_GOALS as g (g.title)}
        <button
          type="button"
          class="text-left bg-bg2 border border-border rounded-[20px] px-5 py-4 cursor-pointer hover:border-text2/60 transition-colors"
          onclick={() => askCoach(g.prompt)}
        >
          <span class="block text-[17px] font-medium text-text0">{g.title}</span>
          <span class="block text-[14px] text-text2 mt-0.5">{g.sub}</span>
        </button>
      {/each}
    </div>
  {:else if planView === 'week'}
    <!-- Week strip (this week only) -->
    <div role="tablist" aria-label="Week" class="grid grid-cols-7 gap-1.5">
      {#each weekDays as d (d.toISOString())}
        {@const iso = format(d, 'yyyy-MM-dd')}
        {@const sel = iso === selectedIso}
        {@const first = (workoutsByIso[iso] ?? [])[0]}
        {@const mark = dayMarkFor(iso)}
        {@const isToday = iso === todayIso}
        <button
          type="button"
          role="tab"
          aria-selected={sel}
          aria-current={isToday ? 'date' : undefined}
          aria-label="{isToday ? 'Today, ' : ''}{format(d, 'EEEE d MMMM')}"
          class="h-[72px] rounded-[14px] flex flex-col items-center justify-center gap-1 cursor-pointer {sel ? 'bg-text0 text-bg0 border border-text0' : 'bg-bg2 text-text0 border border-border'}"
          onclick={() => selectDate(d)}
        >
          <span class="font-mono text-[11px] {isToday ? (sel ? 'text-bg0' : 'text-blue') : 'opacity-75'}">{isToday ? 'Today' : format(d, 'EEE')}</span>
          <span class="text-base font-medium {isToday && !sel ? 'text-blue' : ''}">{format(d, 'd')}</span>
          <span class="h-4 flex items-center justify-center">
            {#if mark}<PlanDayMark {mark} size={14} />{:else}<span aria-hidden="true" class="w-1 h-1 rounded-full" style="background: {first ? sessionColor(first) : 'transparent'}"></span>{/if}
          </span>
        </button>
      {/each}
    </div>

    {#if trainingStore.isLoading}
      <div class="h-[220px] rounded-[24px] bg-bg2 animate-pulse"></div>
    {:else if dayItems.length === 0}
      <section class="bg-bg2 border border-border rounded-[24px] p-5 flex flex-col gap-1.5">
        <span class="font-mono text-[11px] text-text2">{format(selectedDate, 'EEE')} · Rest</span>
        <h2 class="m-0 font-display font-normal text-[32px] leading-[1.05]">Nothing planned</h2>
        <p class="m-0 text-sm leading-[1.45] text-text1">{selectedIso < todayIso ? 'Nothing was planned this day.' : 'No sessions on this day. Plan one yourself or ask your coach.'}</p>
      </section>
    {:else}
      {#each dayItems as w (w.id)}
        {@const steps = structuredSteps(w)}
        <section aria-label="Selected session" class="bg-bg2 border border-border rounded-[24px] p-5 flex flex-col gap-3.5">
          <div class="flex justify-between items-center">
            <span class="font-mono text-[11px]" style="color: var(--blue)">{format(w.date, 'EEE')} · {sessionLabel(w)}{#if linkStateOf(w) && STATE_LABEL[linkStateOf(w)!]}<span class={linkStateOf(w) === 'missed' ? 'text-text2' : 'text-green'}>{' · '}{#if linkStateOf(w) !== 'missed'}<UiIcon name="check" size={12} class="inline-block align-[-2px] mr-1" />{/if}{STATE_LABEL[linkStateOf(w)!]}</span>{/if}</span>
            <button type="button" class="min-h-8 flex items-center gap-1 border-0 bg-transparent p-0 font-mono text-[11px] text-text1 cursor-pointer" onclick={() => openWorkout(w)}>
              {Number.isFinite(Number(w.tss)) ? `${w.tss} TSS · ` : ''}Details
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="m9 6 6 6-6 6"></path></svg>
            </button>
          </div>
          <div class="flex flex-col gap-1">
            <h2 class="m-0 font-display font-normal text-[32px] leading-[1.05]">{w.title ?? w.type ?? 'Session'}</h2>
            {#if sessionNotesSummary(w.context)}<p class="m-0 text-sm leading-[1.45] text-text1 line-clamp-3">{sessionNotesSummary(w.context)}</p>{/if}
          </div>
          {#if steps.length > 0}
            <ol aria-label="Steps" class="list-none m-0 p-0 flex flex-col border-t border-border">
              {#each steps as s, i (i)}
                <li class="flex items-center gap-3 py-3 border-b border-border/70">
                  <span aria-hidden="true" class="w-1 h-6 rounded-sm shrink-0" style="background: {s.color}"></span>
                  <span class="flex-1 min-w-0 truncate text-sm">{s.title}</span>
                  {#if s.target}<span class="font-mono text-xs text-text1">{s.target}</span>{/if}
                  <span class="w-[52px] text-right font-mono text-xs text-text2">{s.duration ?? ''}</span>
                </li>
              {/each}
            </ol>
          {/if}
        </section>
      {/each}
    {/if}

    {#if laterThisWeek.length > 0}
      <section aria-label="Rest of week" class="flex flex-col gap-2">
        <span class="font-mono text-[11px] text-text2">Later this week</span>
        {#each laterThisWeek as w (w.id)}
          <button type="button" class="flex justify-between items-center px-4 py-3.5 rounded-2xl bg-bg1 border border-border text-left w-full cursor-pointer" onclick={() => openWorkout(w)}>
            <span class="flex flex-col gap-0.5 min-w-0">
              <span class="text-sm font-medium truncate">{titleWithDuration(w.title ?? w.type ?? 'Session', w.duration)}</span>
              <span class="text-xs text-text2">{format(w.date, 'EEE')} · {sessionLabel(w).replace(/^[A-Z](?=[a-z])/, (c) => c.toLowerCase())}</span>
            </span>
            <span class="shrink-0 font-mono text-xs" style="color: {sessionColor(w)}">{Number.isFinite(Number(w.tss)) ? `${w.tss} TSS` : ''}</span>
          </button>
        {/each}
      </section>
    {/if}
    {#if selectedIso >= todayIso}{@render planSessionButton()}{/if}
  {:else}
    <!-- Month -->
    <section aria-label={format(viewMonth, 'MMMM yyyy')} class="bg-bg2 border border-border rounded-[24px] px-3 pt-3 pb-3.5 flex flex-col gap-2">
      <MonthNavigator value={format(viewMonth, 'yyyy-MM')} onchange={onMonthChange} />
      <div aria-hidden="true" class="grid grid-cols-7 gap-1 text-center font-mono text-[11px] text-text2">
        {#each WEEKDAY_LETTERS as l, i (i)}<span>{l}</span>{/each}
      </div>
      <div class="grid grid-cols-7 gap-1">
        {#each monthDays as d (d.toISOString())}
          {@const iso = format(d, 'yyyy-MM-dd')}
          {@const inMonth = isSameMonth(d, viewMonth)}
          {@const isSel = iso === selectedIso}
          {@const isToday = iso === todayIso}
          {@const past = iso < todayIso}
          {@const first = (workoutsByIso[iso] ?? [])[0]}
          {@const mark = dayMarkFor(iso)}
          <button
            type="button"
            aria-label="{format(d, 'EEEE d MMMM')}{first ? ': ' + (first.title ?? 'Session') : ''}{mark ? MARK_SUFFIX[mark] : ''}"
            class="h-12 rounded-[10px] flex flex-col items-center justify-center gap-1.5 p-0 cursor-pointer border {isSel ? 'bg-bg3 border-blue' : 'bg-transparent border-transparent'}"
            onclick={() => selectDate(d)}
          >
            <span class="text-[13px] {isToday ? 'font-medium text-blue' : inMonth ? (past ? 'font-medium text-text2' : 'font-medium text-text0') : 'font-medium text-text2/50'}">{format(d, 'd')}</span>
            {#if mark}
              <PlanDayMark {mark} size={12} />
            {:else}
              <span aria-hidden="true" class="w-5 h-1 rounded-sm" style="background: {first ? sessionColor(first) : 'transparent'}; opacity: {inMonth && !past ? 1 : 0.35}"></span>
            {/if}
          </button>
        {/each}
      </div>
    </section>

    {#if dayItems.length === 0}
      <div class="flex items-center gap-3.5 px-5 py-4 rounded-[20px] bg-bg2 border border-border">
        <span aria-hidden="true" class="shrink-0 w-1.5 h-11 rounded-[3px] bg-bg3"></span>
        <span class="flex-1 flex flex-col gap-1">
          <span class="font-mono text-[11px] text-text2">{format(selectedDate, 'EEE d MMM')}</span>
          <span class="text-base font-medium">Rest day</span>
          <span class="text-xs text-text2">Nothing planned</span>
        </span>
      </div>
    {:else}
      {#each dayItems as w (w.id)}
        <button type="button" class="flex items-center gap-3.5 px-5 py-4 rounded-[20px] bg-bg2 border border-border text-left w-full cursor-pointer" onclick={() => openWorkout(w)}>
          <span aria-hidden="true" class="shrink-0 w-1.5 h-11 rounded-[3px]" style="background: {sessionColor(w)}"></span>
          <span class="flex-1 min-w-0 flex flex-col gap-1">
            <span class="font-mono text-[11px] text-text2">{format(w.date, 'EEE d MMM')}{#if linkStateOf(w) && STATE_LABEL[linkStateOf(w)!]}<span class={linkStateOf(w) === 'missed' ? 'text-text2' : 'text-green'}>{' · '}{#if linkStateOf(w) !== 'missed'}<UiIcon name="check" size={12} class="inline-block align-[-2px] mr-1" />{/if}{STATE_LABEL[linkStateOf(w)!]}</span>{/if}</span>
            <span class="text-base font-medium truncate">{w.title ?? w.type ?? 'Session'}</span>
            <span class="text-xs text-text2">{[w.duration, Number.isFinite(Number(w.tss)) ? `${w.tss} TSS` : null].filter(Boolean).join(' · ')}</span>
          </span>
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true" class="text-text2"><path d="m9 6 6 6-6 6"></path></svg>
        </button>
      {/each}
    {/if}
    {#if selectedIso >= todayIso}{@render planSessionButton()}{/if}

    <div class="flex flex-wrap gap-x-3.5 gap-y-1.5 text-[11px] text-text2">
      {#each SESSION_LEGEND as l (l.label)}
        <span class="flex items-center gap-1.5"><span aria-hidden="true" class="w-2.5 h-1 rounded-sm" style="background: {l.color}"></span>{l.label}</span>
      {/each}
    </div>
  {/if}
</div>
{/if}

{#if selectedWorkout && premium}
  {@const sw = selectedWorkout}
  {@const steps = sessionSteps(sw)}
  {@const mins = durationMinutes(sw) || steps.reduce((a, s) => a + s.minutes, 0)}
  {@const ifValue = mins > 0 && Number(sw.tss) > 0 ? Math.sqrt(Number(sw.tss) / ((mins / 60) * 100)) : null}
  {@const atTarget = steps.filter((s) => s.zone >= 3).reduce((a, s) => a + s.minutes, 0)}
  {@const cur = steps[Math.min(stepIdx, Math.max(steps.length - 1, 0))]}
  <div class="fixed inset-0 z-50 flex {wide ? 'items-center justify-center p-8' : 'flex-col justify-end'}" role="dialog" aria-modal="true" aria-labelledby="sess-title">
    <button type="button" class="absolute inset-0 bg-black/60" aria-label="Close" onclick={closeWorkout}></button>
    <div
      use:modalDialog={{ onEscape: closeWorkout }}
      use:historyOverlay={closeWorkout}
      class="relative overflow-y-auto outline-none bg-bg1 border-border px-5 pt-2.5 flex flex-col gap-4 transition-[max-height,border-radius] duration-300 ease-out {wide ? 'w-full max-w-[640px] border rounded-[28px]' : sheetExpanded ? 'border-t rounded-none' : 'border-t rounded-t-[28px]'}"
      style="max-height: {sheetExpanded && !wide ? '100dvh' : '88dvh'}; height: {sheetExpanded && !wide ? '100dvh' : 'auto'}; padding-bottom: max(28px, env(safe-area-inset-bottom, 0px)); padding-top: {sheetExpanded && !wide ? 'max(10px, env(safe-area-inset-top, 0px))' : '10px'};"
      onscroll={(e) => { if (!wide && !sheetExpanded && (e.currentTarget as HTMLElement).scrollTop > 8) sheetExpanded = true; }}
    >
      {#if !wide}<span aria-hidden="true" class="self-center w-10 h-1 rounded-sm bg-bg3"></span>{/if}

      <div class="flex justify-between items-start gap-3">
        <div class="flex flex-col gap-1.5 min-w-0">
          <span class="font-mono text-[11px] text-blue">{format(sw.date, 'EEE d MMM')} · {sheetKicker(sw)}</span>
          <h1 id="sess-title" class="m-0 font-display font-normal text-[32px] leading-[1.05]">{sw.title ?? sw.type ?? 'Session'}</h1>
        </div>
        <button type="button" aria-label="Close" class="shrink-0 w-11 h-11 rounded-full bg-bg3 border-0 text-text1 flex items-center justify-center cursor-pointer" onclick={closeWorkout}>
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18"></path></svg>
        </button>
      </div>

      <section aria-label="Prescription" class="grid grid-cols-4 gap-1.5">
        {#each [
          { k: 'Duration', v: mins > 0 ? `${mins}′` : '—' },
          { k: 'TSS', v: Number.isFinite(Number(sw.tss)) ? String(sw.tss) : '—' },
          { k: 'IF', v: ifValue ? ifValue.toFixed(2) : '—' },
          { k: 'At target', v: steps.length && plannedRpe(sw.type) == null ? `${atTarget}′` : '—' }
        ] as t (t.k)}
          <div class="bg-bg3 rounded-[14px] p-2.5 flex flex-col gap-0.5"><span class="text-[17px] font-medium">{t.v}</span><span class="text-[10px] text-text2">{t.k}</span></div>
        {/each}
      </section>

      {#if steps.length > 0 && cur}
        <!-- Interactive profile -->
        <section aria-label="Workout profile" class="flex flex-col gap-2">
          <div class="flex justify-between items-baseline">
            <span class="font-mono text-[11px] text-text2">Profile · tap a block</span>
            {#if planFtp && (sw.type === 'bike' || sw.type === 'row')}<span class="font-mono text-[11px] text-text2">FTP {planFtp} W</span>{/if}
          </div>
          <div class="relative h-24">
            <span aria-hidden="true" class="absolute left-0 right-0 top-3.5 border-t border-dashed border-text2/40"></span>
            <span aria-hidden="true" class="absolute right-0 top-0 font-mono text-[9px] text-text2/70">100%</span>
            <div role="group" aria-label="Workout steps" class="absolute inset-0 flex items-end gap-0.5">
              {#each steps as s, i (i)}
                <button
                  type="button"
                  aria-label="Step {i + 1}, {s.title}: {s.minutes} minutes{s.watts ? ' at ' + s.watts : ''}"
                  aria-pressed={i === stepIdx}
                  class="h-24 p-0 border-0 bg-transparent cursor-pointer flex items-end {i === stepIdx ? 'outline outline-2 outline-offset-1 outline-text0 rounded-[5px]' : ''}"
                  style="flex: {Math.max(s.minutes, 1)} 1 0"
                  onclick={() => (stepIdx = i)}
                >
                  <span aria-hidden="true" class="block w-full rounded" style="height: {s.barHeight}px; background: {s.color}; opacity: {i === stepIdx ? 1 : 0.55}"></span>
                </button>
              {/each}
            </div>
          </div>
          <div aria-hidden="true" class="flex justify-between font-mono text-[10px] text-text2">
            {#each profileTicks(mins) as t (t)}<span>{t}′</span>{/each}
          </div>
        </section>

        <!-- Selected step -->
        <section aria-live="polite" aria-label="Selected step" class="flex flex-col gap-3 p-4 rounded-[20px] bg-bg3/60 border {cur.zone >= 3 ? 'border-text2/40' : 'border-border'}">
          <div class="flex justify-between items-start gap-2.5">
            <div class="flex flex-col gap-1 min-w-0">
              <span class="font-mono text-[11px] text-text2">Step {stepIdx + 1} of {steps.length} · {cur.window}</span>
              <h2 class="m-0 font-display font-normal text-[26px] leading-[1.05]">{cur.title}</h2>
            </div>
            {#if cur.zone > 0}
              <span class="shrink-0 px-2.5 py-1 rounded-lg font-mono text-[11px] font-medium text-bg0" style="background: {cur.color}">Z{cur.zone}</span>
            {/if}
          </div>
          <div class="flex items-baseline gap-2">
            <span class="text-[30px] font-medium tracking-[-0.02em]">{cur.watts ?? cur.target ?? '—'}</span>
            {#if cur.pctLabel}<span class="text-[13px] text-text2">{cur.pctLabel}</span>{/if}
            <span class="ml-auto font-mono text-sm">{cur.minutes} min</span>
          </div>
          <dl class="m-0 grid grid-cols-3 gap-2 pt-2.5 border-t border-border">
            <div><dt class="text-[10px] text-text2">Zone</dt><dd class="m-0 text-[13px] font-medium">{cur.zone > 0 ? `Z${cur.zone} · ${ZONE_NAMES[cur.zone]}` : '—'}</dd></div>
            <div><dt class="text-[10px] text-text2">Heart rate</dt><dd class="m-0 text-[13px] font-medium">{cur.hr ?? '—'}</dd></div>
            <div><dt class="text-[10px] text-text2">Effort (RPE)</dt><dd class="m-0 text-[13px] font-medium">{cur.rpe ?? '—'}</dd></div>
          </dl>
          {#if cur.note}<p class="m-0 text-sm leading-[1.5] text-text1">{cur.note}</p>{/if}
          {#if cur.isRest}
            <div class="flex gap-2.5 items-start px-3 py-2.5 rounded-xl bg-bg1 border border-dashed border-border">
              <span class="font-mono text-[11px] text-green pt-0.5">Ready?</span>
              <span class="text-xs leading-[1.45] text-text1">Start the next block when your heart rate is back in {cur.restHr ?? 'Zone 1'} and breathing is conversational.</span>
            </div>
          {/if}
          <div class="flex gap-2">
            <button type="button" aria-label="Previous step" disabled={stepIdx === 0} class="flex-1 h-10 rounded-xl border border-border bg-transparent text-[13px] font-medium {stepIdx === 0 ? 'text-text2/40 cursor-default' : 'text-text0 cursor-pointer'}" onclick={() => (stepIdx = Math.max(0, stepIdx - 1))}>‹ Prev</button>
            <button type="button" aria-label="Next step" disabled={stepIdx >= steps.length - 1} class="flex-1 h-10 rounded-xl border border-border bg-transparent text-[13px] font-medium {stepIdx >= steps.length - 1 ? 'text-text2/40 cursor-default' : 'text-text0 cursor-pointer'}" onclick={() => (stepIdx = Math.min(steps.length - 1, stepIdx + 1))}>Next ›</button>
          </div>
        </section>

        <!-- Full step list -->
        <ol aria-label="All steps" class="list-none m-0 p-0 flex flex-col">
          {#each steps as s, i (i)}
            <li>
              <button
                type="button"
                aria-pressed={i === stepIdx}
                class="w-full min-h-[52px] flex items-center gap-2.5 px-2 py-1.5 border-0 border-t border-border text-text0 text-left cursor-pointer {i === stepIdx ? 'bg-bg3' : 'bg-transparent'}"
                onclick={() => (stepIdx = i)}
              >
                <span aria-hidden="true" class="shrink-0 w-1 h-8 rounded-sm" style="background: {s.color}"></span>
                <span class="w-10 font-mono text-[11px] text-text2">{s.start}</span>
                <span class="flex-1 min-w-0 flex flex-col gap-px">
                  <span class="text-sm font-medium truncate">{s.title}</span>
                  <span class="text-[11px] text-text2 truncate">{s.sub}</span>
                </span>
                {#if s.watts}<span class="font-mono text-xs text-text1">{s.watts}</span>{/if}
                <span class="w-9 text-right font-mono text-xs text-text2">{stepLen(s.minutes)}</span>
              </button>
            </li>
          {/each}
        </ol>
      {/if}

      {#if sessionDetailContext.hasPrescriptionTable}
        <section aria-label="Prescription table" class="flex flex-col gap-2.5">
          <span class="font-mono text-[11px] text-text2">Prescription</span>
          <!-- Re-keyed when the lazy renderer lands, so enhancePrescriptionTable runs on the table. -->
          {#key sessionDetailContext.prescriptionMarkdown + (coachMarkdown.render ? '\u0001' : '')}
            <div use:enhancePrescriptionTable class="rounded-2xl overflow-hidden bg-bg3 px-2 py-2 sm:px-4 sm:py-3 {prescriptionProseClass}">
              {#if coachMarkdown.render}
                {@html coachMarkdown.render(sessionDetailContext.prescriptionMarkdown)}
              {:else}
                <pre class="m-0 whitespace-pre-wrap font-mono text-[12px] text-text1">{sessionDetailContext.prescriptionMarkdown}</pre>
              {/if}
            </div>
          {/key}
        </section>
      {/if}

      {#if sessionDetailContext.coachNotes.length > 0}
        <section aria-label="Coach's notes" class="flex flex-col gap-2 px-4 py-3.5 rounded-[18px] bg-bg3">
          <span class="font-mono text-[11px] text-blue">Coach's notes</span>
          <div class="{coachNotesMarkdownProseClass} text-[13px]">
            {#if coachMarkdown.render}
              {@html coachMarkdown.render(sessionDetailContext.coachNotes)}
            {:else}
              <p class="whitespace-pre-wrap">{sessionDetailContext.coachNotes}</p>
            {/if}
          </div>
        </section>
      {/if}

      {#if backendTrainingPlanId(sw)}
        {#if sheetMode === 'move'}
          <section aria-label="Move session" class="flex flex-col gap-3 p-4 rounded-[20px] bg-bg3/60 border border-border">
            <span class="font-mono text-[11px] text-text2">Move to</span>
            <DatePicker bind:value={moveDate} min={todayIso} ariaLabel="New date for this session" buttonClass="h-11 px-3 rounded-xl border border-border bg-bg1 text-sm text-text0" />
            <div class="flex gap-2">
              <button type="button" class="flex-1 h-11 rounded-xl border border-border bg-transparent text-text0 text-sm font-medium cursor-pointer" onclick={() => (sheetMode = 'none')}>Cancel</button>
              <button type="button" class="flex-1 h-11 rounded-xl border-0 bg-blue text-[#0B1420] text-sm font-medium cursor-pointer disabled:opacity-40 disabled:cursor-default" disabled={savingPlan || !moveDate || moveDate === sw.isoDate} onclick={() => moveSession(sw, moveDate)}>{savingPlan ? 'Moving…' : 'Move here'}</button>
            </div>
          </section>
        {:else if sheetMode === 'swap'}
          {@const others = swapCandidates(sw)}
          <section aria-label="Swap session" class="flex flex-col gap-2 p-4 rounded-[20px] bg-bg3/60 border border-border">
            <span class="font-mono text-[11px] text-text2">Swap days with</span>
            {#if others.length === 0}
              <p class="m-0 text-[13px] text-text2">No other upcoming sessions this week</p>
            {/if}
            {#each others as o (o.id)}
              <button type="button" class="flex items-center gap-3 px-3 py-2.5 rounded-xl border border-border bg-bg1 text-left cursor-pointer disabled:opacity-40" disabled={savingPlan} onclick={() => swapSessions(sw, o)}>
                <span aria-hidden="true" class="shrink-0 w-1 h-8 rounded-sm" style="background: {sessionColor(o)}"></span>
                <span class="flex-1 min-w-0 flex flex-col">
                  <span class="font-mono text-[11px] text-text2">{format(o.date, 'EEE d MMM')}</span>
                  <span class="text-sm font-medium truncate">{o.title ?? o.type ?? 'Session'}</span>
                </span>
                {#if !titleHasDuration(o.title, o.duration)}<span class="shrink-0 text-xs text-text2">{o.duration ?? ''}</span>{/if}
              </button>
            {/each}
            <button type="button" class="mt-1 h-11 rounded-xl border border-border bg-transparent text-text0 text-sm font-medium cursor-pointer" onclick={() => (sheetMode = 'none')}>Cancel</button>
          </section>
        {/if}
        {#if planActionError}
          <p class="m-0 text-[13px] text-red">{planActionError}</p>
        {/if}
        {@const plan = rawPlan(sw)}
        {#if plan}
          {#key plan.id}
            <PlanLinkPanel
              {plan}
              {todayIso}
              {wide}
              onsetdone={(done) => setPlanDone(plan.id, done)}
              onchanged={reloadPlan}
            />
          {/key}
        {/if}
        <!-- Same rule as the wide inspector (canAct): a past or completed session can't be
             moved, swapped, edited or removed; its link panel above is what's left to do. -->
        {@const sheetCanAct = sw.isoDate >= todayIso && !plan?.completed}
        {#if sheetCanAct}
        <div class="{plan ? '' : 'mt-auto'} shrink-0 flex gap-2">
          <button type="button" class="flex-1 h-12 rounded-[14px] border border-border bg-transparent text-text0 text-sm font-medium cursor-pointer {sheetMode === 'move' ? 'bg-bg3' : ''}" onclick={() => { moveDate = sw.isoDate; sheetMode = sheetMode === 'move' ? 'none' : 'move'; }}>Move</button>
          <button type="button" class="flex-1 h-12 rounded-[14px] border border-border bg-transparent text-text0 text-sm font-medium cursor-pointer {sheetMode === 'swap' ? 'bg-bg3' : ''}" onclick={() => (sheetMode = sheetMode === 'swap' ? 'none' : 'swap')}>Swap</button>
          {#if backendTrainingPlanId(sw)}
            <button type="button" class="flex-1 h-12 rounded-[14px] border border-border bg-transparent text-text0 text-sm font-medium cursor-pointer" onclick={editSelected}>Edit</button>
          {/if}
          <button
            type="button"
            aria-label="Remove from plan"
            class="w-12 h-12 shrink-0 rounded-[14px] border border-red/50 bg-transparent text-red flex items-center justify-center cursor-pointer disabled:opacity-50 disabled:pointer-events-none"
            disabled={removingPlanWorkout}
            onclick={removeSelectedTrainingPlan}
          >
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13"></path></svg>
          </button>
        </div>
        {/if}
      {/if}
    </div>
  </div>
{/if}

<PlanSessionEditor workout={editingWorkout} onSave={saveEdit} onClose={() => (editingWorkout = null)} />

{#snippet planSessionButton()}
  <button
    type="button"
    class="h-12 rounded-[16px] border border-dashed border-border bg-transparent text-text1 text-sm font-medium cursor-pointer flex items-center justify-center gap-2 hover:text-text0 hover:border-text3"
    onclick={() => planNew(selectedIso)}
  >
    <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M12 5v14M5 12h14"></path></svg>
    Plan a session on {format(selectedDate, 'EEE d MMM')}
  </button>
{/snippet}
