<script lang="ts">
  import { untrack } from 'svelte';
  import { errorMessage } from '$lib/apiError';
  import { buildEditPayload } from '$lib/utils/activityEditPayload';
  import { confirm } from '$lib/confirm';
  import { openOverlay } from '$lib/actions/historyOverlay.svelte';
  import Modal from './Modal.svelte';
  import DropdownSelect from './DropdownSelect.svelte';
  import DatePicker from './DatePicker.svelte';
  import TimePicker from './TimePicker.svelte';
  import { manualTitlePlaceholder, sportHasDistance, sportHasPower } from '$lib/utils/manualWorkoutFields';
  import RpePicker from './workout/RpePicker.svelte';
  import { workoutEffort } from '$lib/utils/manualWorkout';
  import { normalizeRpe } from '$lib/utils/rpe';

  type ActivityMode = 'add' | 'edit';
  type NumericInputValue = string | number | undefined;
  type OptionalNumberResult = { value: number | null; error: string };

  let {
    show,
    onClose,
    units = 'metric',
    onSaved,
    mode = 'add',
    workout = null,
  }: {
    show: boolean;
    onClose: () => void;
    units?: 'metric' | 'imperial';
    onSaved: (payload: object) => Promise<void | unknown>;
    mode?: ActivityMode;
    workout?: any;
  } = $props();

  const SPORT_OPTIONS = [
    { value: 'run', label: 'Run' },
    { value: 'bike', label: 'Bike' },
    { value: 'swim', label: 'Swim' },
    { value: 'row', label: 'Row' },
    { value: 'strength', label: 'Strength' },
    { value: 'mobility', label: 'Mobility' },
    { value: 'other', label: 'Other' },
  ];

  const NUMBER_INPUT_VALIDATION = [
    { id: 'act-duration-hrs', error: 'Enter a valid duration.' },
    { id: 'act-duration-mins', error: 'Enter a valid duration.' },
    { id: 'act-distance', error: 'Enter a valid distance.' },
    { id: 'act-hr', error: 'Enter a valid average heart rate.' },
    { id: 'act-avg-watts', error: 'Enter a valid average watts.' },
    { id: 'act-max-hr', error: 'Enter a valid max heart rate.' },
    { id: 'act-norm-power', error: 'Enter a valid normalized power.' }
  ];

  type ActivityFormValues = {
    sport: string;
    date: string;
    startTime: string;
    durationHrs: NumericInputValue;
    durationMins: NumericInputValue;
    title: string;
    distanceRaw: NumericInputValue;
    avgHr: NumericInputValue;
    maxHr: NumericInputValue;
    avgPowerW: NumericInputValue;
    normPowerW: NumericInputValue;
    /** Session RPE 1–10, or null when not given. */
    rpe: number | null;
  };

  function todayStr() {
    const d = new Date();
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  }

  function currentTimeStr() {
    const d = new Date();
    return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
  }

  function formatDateInput(d: Date) {
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  }

  function formatTimeInput(d: Date) {
    return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
  }

  function getWorkoutDurationSecs(w: any): number | null {
    const direct = w?.duration_seconds ?? w?.duration_secs;
    if (Number.isFinite(Number(direct)) && Number(direct) > 0) return Math.floor(Number(direct));

    const start = w?.started_at ? new Date(w.started_at) : null;
    const end = w?.ended_at ? new Date(w.ended_at) : null;
    if (!start || !end) return null;

    const seconds = Math.floor((end.getTime() - start.getTime()) / 1000);
    return Number.isFinite(seconds) && seconds > 0 ? seconds : null;
  }

  function formatOptionalNumber(value: unknown) {
    const n = Number(value);
    return Number.isFinite(n) && n > 0 ? String(Math.round(n)) : '';
  }

  const METERS_PER_YARD = 0.9144;
  const METERS_PER_MILE = 1609.34;

  type DistanceUnit = 'm' | 'km' | 'yd' | 'mi';

  function isSwimSport(sport: unknown) {
    const s = String(sport || '').toLowerCase();
    return s === 'swim' || s === 'swimming';
  }

  function distanceUnitForSport(sport: unknown) {
    const s = String(sport || '').toLowerCase();
    if (s === 'row' || s === 'rowing') return 'm' as const;
    if (isSwimSport(s)) return (units === 'imperial' ? ('yd' as const) : ('m' as const));
    return units === 'imperial' ? ('mi' as const) : ('km' as const);
  }

  function defaultSwimDistanceUnit(distanceM: unknown): Extract<DistanceUnit, 'm' | 'km' | 'yd' | 'mi'> {
    const meters = Number(distanceM);
    if (!Number.isFinite(meters) || meters <= 0) {
      return units === 'imperial' ? 'yd' : 'm';
    }
    if (units === 'imperial') {
      return meters < 1609.34 ? 'yd' : 'mi';
    }
    return meters < 1000 ? 'm' : 'km';
  }

  let swimDistanceUnit = $state<Extract<DistanceUnit, 'm' | 'km' | 'yd' | 'mi'>>(
    untrack(() =>
      mode === 'edit' && workout ? defaultSwimDistanceUnit(workout?.distance_m) : units === 'imperial' ? 'yd' : 'm'
    )
  );

  function effectiveDistanceUnit(sport: unknown): DistanceUnit {
    // Swim first: its unit is whatever the Meters/Kilometers (Yards/Miles) select says.
    if (isSwimSport(sport)) return swimDistanceUnit;
    return distanceUnitForSport(sport);
  }

  function toMeters(value: number, unit: DistanceUnit) {
    if (unit === 'm') return value;
    if (unit === 'km') return value * 1000;
    if (unit === 'yd') return value * METERS_PER_YARD;
    return value * METERS_PER_MILE; // mi
  }

  function metersToInput(meters: number, unit: DistanceUnit) {
    if (unit === 'm') return String(Math.round(meters));
    if (unit === 'yd') return String(Math.round(meters / METERS_PER_YARD));
    const value = unit === 'mi' ? meters / METERS_PER_MILE : meters / 1000;
    return Number(value.toFixed(2)).toString();
  }

  function formatDistanceInput(distanceM: unknown, sport: unknown) {
    const meters = Number(distanceM);
    if (!Number.isFinite(meters) || meters <= 0) return '';
    return metersToInput(meters, effectiveDistanceUnit(sport));
  }

  function defaultFormValues(): ActivityFormValues {
    return {
      sport: 'run',
      date: todayStr(),
      startTime: currentTimeStr(),
      durationHrs: '',
      durationMins: '',
      title: '',
      distanceRaw: '',
      avgHr: '',
      maxHr: '',
      avgPowerW: '',
      normPowerW: '',
      rpe: null
    };
  }

  function workoutFormValues(w: any): ActivityFormValues {
    const started = w?.started_at ? new Date(w.started_at) : new Date();
    const startedAt = Number.isNaN(started.getTime()) ? new Date() : started;
    // Unknown duration stays blank (the user must enter one) rather than a made-up 30 min.
    const durationSecs = getWorkoutDurationSecs(w);
    const durationMinutes = durationSecs == null ? null : Math.max(1, Math.round(durationSecs / 60));

    return {
      sport: w?.sport || 'run',
      date: formatDateInput(startedAt),
      startTime: formatTimeInput(startedAt),
      durationHrs: durationMinutes == null ? '' : Math.floor(durationMinutes / 60),
      durationMins: durationMinutes == null ? '' : durationMinutes % 60,
      title: w?.title ?? '',
      distanceRaw: formatDistanceInput(w?.distance_m, w?.sport),
      avgHr: formatOptionalNumber(w?.avg_hr),
      maxHr: formatOptionalNumber(w?.max_hr),
      avgPowerW: formatOptionalNumber(w?.avg_power_w ?? w?.average_watts),
      normPowerW: formatOptionalNumber(w?.norm_power_w),
      rpe: workoutEffort(w)
    };
  }

  function initialFormValues(): ActivityFormValues {
    return mode === 'edit' ? workoutFormValues(workout) : defaultFormValues();
  }

  let form = $state(initialFormValues());

  let saving = $state(false);
  let error = $state('');

  const isEditMode = $derived(mode === 'edit');
  const modalTitle = $derived(isEditMode ? 'Edit activity' : 'Log activity');
  const submitText = $derived(isEditMode ? 'Save changes' : 'Log activity');
  const totalDurationSecs = $derived(
    (Number(form.durationHrs) || 0) * 3600 + (Number(form.durationMins) || 0) * 60
  );
  const distanceUnit = $derived(effectiveDistanceUnit(form.sport));
  // Only the fields this sport records (no distance or watts on a lift). An edited workout
  // that already has a value keeps its field, so it can still be changed or cleared.
  const showDistance = $derived(
    sportHasDistance(form.sport) || (isEditMode && Number(workout?.distance_m) > 0)
  );
  const showPower = $derived(
    sportHasPower(form.sport) ||
      (isEditMode && (Number(workout?.avg_power_w ?? workout?.average_watts) > 0 || Number(workout?.norm_power_w) > 0))
  );
  const titlePlaceholder = $derived(`e.g. ${manualTitlePlaceholder(form.sport, form.startTime)}`);
  const distanceLabel = $derived(distanceUnit);

  // When the unit changes (another sport, or the swim unit select), convert the typed distance
  // so it still means the same length instead of being read in the new unit.
  let lastDistanceUnit: DistanceUnit = untrack(() => distanceUnit);
  $effect(() => {
    const unit = distanceUnit;
    const prev = lastDistanceUnit;
    lastDistanceUnit = unit;
    if (unit === prev) return;
    untrack(() => {
      const raw = String(form.distanceRaw ?? '').trim();
      const v = Number(raw);
      if (!raw || !Number.isFinite(v) || v <= 0) return;
      form.distanceRaw = metersToInput(toMeters(v, prev), unit);
    });
  });
  const distanceStep = $derived(distanceUnit === 'm' || distanceUnit === 'yd' ? 1 : 0.01);
  const distancePlaceholder = $derived(distanceUnit === 'm' || distanceUnit === 'yd' ? '0' : '0.00');
  const distanceInputMode = $derived(distanceUnit === 'm' || distanceUnit === 'yd' ? 'numeric' : 'decimal');

  const canSubmit = $derived(!saving);

  function resetForm() {
    form = defaultFormValues();
    swimDistanceUnit = units === 'imperial' ? 'yd' : 'm';
    error = '';
  }

  // --- Unsaved input: closing asks first ---
  // What the form held when it opened; anything else is typed input a close would throw away.
  const openedForm = untrack(() => $state.snapshot(form));
  const openedWith = JSON.stringify(openedForm);
  const openedSwimUnit = untrack(() => swimDistanceUnit);
  /** True when the user changed any of these fields since the modal opened. */
  function changed(...keys: (keyof ActivityFormValues)[]) {
    return keys.some((k) => String(form[k] ?? '').trim() !== String(openedForm[k] ?? '').trim());
  }
  const dirty = $derived(JSON.stringify(form) !== openedWith);
  let askingDiscard = false;

  // While there is unsaved input, an extra history entry sits above the modal's own, so
  // Back asks too instead of dropping the input (and Keep editing puts the entry back).
  let releaseGuard: (() => void) | null = null;
  let closed = false;
  function holdBack() {
    if (!releaseGuard && !closed) releaseGuard = openOverlay(onGuardBack);
  }
  function dropGuard() {
    const r = releaseGuard;
    releaseGuard = null;
    r?.();
  }
  function onGuardBack() {
    releaseGuard = null; // Back already took the entry
    void handleClose(true);
  }
  $effect(() => {
    const want = show && dirty;
    untrack(() => (want ? holdBack() : dropGuard()));
  });
  $effect(() => () => dropGuard());

  async function handleClose(fromBack = false) {
    if (askingDiscard) return;
    if (dirty && !saving) {
      askingDiscard = true;
      const discard = await confirm({
        title: 'Discard changes?',
        message: isEditMode ? 'Your edits to this activity will be lost.' : 'What you entered will be lost.',
        confirmText: 'Discard',
        cancelText: 'Keep editing',
        confirmTone: 'danger'
      });
      askingDiscard = false;
      if (!discard) {
        if (fromBack && show && dirty) holdBack();
        return;
      }
    }
    closed = true;
    dropGuard();
    resetForm();
    onClose();
  }

  function isBlankOptionalNumber(value: NumericInputValue) {
    const raw = String(value ?? '').trim();
    return raw.length === 0;
  }

  function parseOptionalPositiveInt(
    value: NumericInputValue,
    label: string,
    min: number,
    max: number
  ): OptionalNumberResult {
    if (isBlankOptionalNumber(value)) return { value: null, error: '' };

    const n = Number(String(value).trim());
    if (!Number.isFinite(n) || !Number.isInteger(n) || n < min || n > max) {
      return { value: null, error: `Enter a valid ${label}.` };
    }

    return { value: n, error: '' };
  }

  function parseDistanceM(): OptionalNumberResult {
    const raw = String(form.distanceRaw ?? '').trim();
    if (!raw) return { value: null, error: '' };

    const d = Number(raw);
    if (!Number.isFinite(d) || d <= 0) {
      return { value: null, error: `Enter a valid distance.` };
    }

    const unit = effectiveDistanceUnit(form.sport);
    const distanceM =
      unit === 'm' ? d : unit === 'yd' ? d * METERS_PER_YARD : unit === 'mi' ? d * 1609.34 : d * 1000;
    return { value: Math.round(distanceM), error: '' };
  }

  function parseRequiredDate() {
    const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(form.date);
    if (!match) return { value: null, error: 'Enter a valid date.' };

    const [, yearRaw, monthRaw, dayRaw] = match;
    const year = Number(yearRaw);
    const month = Number(monthRaw);
    const day = Number(dayRaw);
    const date = new Date(year, month - 1, day);
    const isCalendarDate =
      date.getFullYear() === year &&
      date.getMonth() === month - 1 &&
      date.getDate() === day;
    // No future dates. In edit mode an unchanged date is always kept as it was.
    const isValid = isCalendarDate && (date <= new Date() || (isEditMode && !changed('date')));

    return isValid ? { value: { year, month, day }, error: '' } : { value: null, error: 'Enter a valid date.' };
  }

  function parseRequiredTime() {
    const match = /^([01]\d|2[0-3]):([0-5]\d)$/.exec(form.startTime);
    if (!match) return { value: null, error: 'Enter a valid start time.' };

    return { value: { hrs: Number(match[1]), mins: Number(match[2]) }, error: '' };
  }

  function validateDuration() {
    if (isBlankOptionalNumber(form.durationHrs) && isBlankOptionalNumber(form.durationMins)) {
      return 'Enter a duration.';
    }
    const hrs = isBlankOptionalNumber(form.durationHrs) ? 0 : Number(form.durationHrs);
    const mins = isBlankOptionalNumber(form.durationMins) ? 0 : Number(form.durationMins);
    const isValid =
      Number.isInteger(hrs) &&
      Number.isInteger(mins) &&
      hrs >= 0 &&
      hrs <= 23 &&
      mins >= 0 &&
      mins <= 59 &&
      totalDurationSecs >= 60;

    return isValid ? '' : 'Enter a valid duration.';
  }

  function getBadNumberInputError(formElement: HTMLFormElement) {
    for (const { id, error } of NUMBER_INPUT_VALIDATION) {
      const input = formElement.querySelector<HTMLInputElement>(`#${id}`);
      if (input?.validity.badInput) return error;
    }

    return '';
  }

  function assignOptionalPayloadValue(
    payload: Record<string, unknown>,
    key: string,
    value: unknown,
    includeNull: boolean
  ) {
    if (value !== null && value !== '') {
      payload[key] = value;
    } else if (includeNull) {
      payload[key] = null;
    }
  }

  /** Edit mode: only what the user changed, keeping the recorded seconds otherwise. */
  function editPayload(
    startedAt: Date,
    distanceM: number | null,
    avgHr: number | null,
    maxHr: number | null,
    avgPowerW: number | null,
    normPowerW: number | null
  ) {
    const direct = Number(workout?.duration_seconds ?? workout?.duration_secs);
    return buildEditPayload(
      {
        started_at: workout?.started_at ?? null,
        duration_seconds: Number.isFinite(direct) && direct > 0 ? direct : getWorkoutDurationSecs(workout)
      },
      {
        startedAt,
        durationSecs: totalDurationSecs,
        dateChanged: changed('date'),
        timeChanged: changed('startTime'),
        durationChanged: changed('durationHrs', 'durationMins')
      },
      [
        { key: 'sport', value: form.sport, changed: changed('sport') },
        { key: 'title', value: form.title.trim() || null, changed: changed('title') },
        {
          key: 'distance_m',
          value: distanceM,
          changed: changed('distanceRaw') || swimDistanceUnit !== openedSwimUnit || (changed('sport') && distanceM != null)
        },
        { key: 'avg_hr', value: avgHr, changed: changed('avgHr') },
        { key: 'max_hr', value: maxHr, changed: changed('maxHr') },
        { key: 'avg_power_w', value: avgPowerW, changed: changed('avgPowerW') },
        { key: 'norm_power_w', value: normPowerW, changed: changed('normPowerW') },
        { key: 'rpe', value: normalizeRpe(form.rpe), changed: changed('rpe') }
      ]
    );
  }

  async function handleSubmit(e: Event) {
    e.preventDefault();
    error = '';

    if (saving) return;

    const formElement = e.currentTarget as HTMLFormElement;
    const badNumberInputError = getBadNumberInputError(formElement);
    if (badNumberInputError) {
      error = badNumberInputError;
      return;
    }

    if (!form.sport) {
      error = 'Choose an activity type.';
      return;
    }

    const date = parseRequiredDate();
    if (date.error || !date.value) {
      error = date.error;
      return;
    }

    const time = parseRequiredTime();
    if (time.error || !time.value) {
      error = time.error;
      return;
    }

    const durationError = validateDuration();
    if (durationError) {
      error = durationError;
      return;
    }

    const distanceM: OptionalNumberResult = showDistance ? parseDistanceM() : { value: null, error: '' };
    if (distanceM.error) {
      error = distanceM.error;
      return;
    }

    const avgHr = parseOptionalPositiveInt(form.avgHr, 'average heart rate', 40, 220);
    if (avgHr.error) {
      error = avgHr.error;
      return;
    }

    const maxHr = parseOptionalPositiveInt(form.maxHr, 'max heart rate', 40, 240);
    if (maxHr.error) {
      error = maxHr.error;
      return;
    }

    if (avgHr.value != null && maxHr.value != null && maxHr.value < avgHr.value) {
      error = "Max heart rate can't be lower than the average.";
      return;
    }

    const noPower: OptionalNumberResult = { value: null, error: '' };
    const avgPowerW = showPower ? parseOptionalPositiveInt(form.avgPowerW, 'average watts', 1, 2000) : noPower;
    if (avgPowerW.error) {
      error = avgPowerW.error;
      return;
    }

    const normPowerW = showPower ? parseOptionalPositiveInt(form.normPowerW, 'normalized power', 1, 2000) : noPower;
    if (normPowerW.error) {
      error = normPowerW.error;
      return;
    }

    // Build UTC datetimes from local date + time strings
    const { year, month, day } = date.value;
    const { hrs, mins } = time.value;
    const startedAt = new Date(year, month - 1, day, hrs, mins, 0, 0);
    const endedAt = new Date(startedAt.getTime() + totalDurationSecs * 1000);

    const payload: Record<string, unknown> = isEditMode
      ? editPayload(startedAt, distanceM.value, avgHr.value, maxHr.value, avgPowerW.value, normPowerW.value)
      : {
          sport: form.sport,
          started_at: startedAt.toISOString(),
          ended_at: endedAt.toISOString(),
          duration_seconds: totalDurationSecs,
          source: 'manual'
        };
    if (!isEditMode) {
      assignOptionalPayloadValue(payload, 'title', form.title.trim() || null, false);
      assignOptionalPayloadValue(payload, 'distance_m', distanceM.value, false);
      assignOptionalPayloadValue(payload, 'avg_hr', avgHr.value, false);
      assignOptionalPayloadValue(payload, 'max_hr', maxHr.value, false);
      assignOptionalPayloadValue(payload, 'avg_power_w', avgPowerW.value, false);
      assignOptionalPayloadValue(payload, 'norm_power_w', normPowerW.value, false);
      assignOptionalPayloadValue(payload, 'rpe', normalizeRpe(form.rpe), false);
    }

    saving = true;
    try {
      // Edit with nothing changed: nothing to send.
      if (Object.keys(payload).length > 0) await onSaved(payload);
      closed = true;
      dropGuard();
      resetForm();
      onClose();
    } catch (e) {
      error = errorMessage(e, "Couldn't save the activity. Try again.");
    } finally {
      saving = false;
    }
  }
</script>

<Modal {show} title={modalTitle} onClose={() => void handleClose()}>
  <form novalidate onsubmit={handleSubmit} class="flex flex-col gap-4">
    {#if error}
      <p class="text-[12px] text-red font-medium">{error}</p>
    {/if}

    <div>
      <label for="act-sport" class="block text-[11px] text-text2 mb-1">Activity type</label>
      <DropdownSelect
        id="act-sport"
        bind:value={form.sport}
        options={SPORT_OPTIONS}
        ariaLabel="Activity type"
        buttonClass="p-2.5 text-[16px]"
      />
    </div>

    <div class="grid grid-cols-2 gap-3">
      <div>
        <label for="act-date" class="block text-[11px] text-text2 mb-1">Date</label>
        <DatePicker
          id="act-date"
          bind:value={form.date}
          max={todayStr()}
          ariaLabel="Activity date"
          buttonClass="p-2.5 text-[16px]"
        />
      </div>
      <div>
        <label for="act-time" class="block text-[11px] text-text2 mb-1">Start time</label>
        <TimePicker
          id="act-time"
          bind:value={form.startTime}
          ariaLabel="Activity start time"
          buttonClass="p-2.5 text-[16px]"
          minuteStep={1}
        />
      </div>
    </div>

    <fieldset>
      <legend class="block text-[11px] text-text2 mb-1">Duration</legend>
      <div class="flex gap-2 items-center">
        <div class="flex-1 relative">
          <input
            id="act-duration-hrs"
            inputmode="numeric"
            type="number"
            min="0"
            max="23"
            placeholder="0"
            aria-label="Duration hours"
            bind:value={form.durationHrs}
            class="w-full p-2.5 pr-8 bg-bg3 border border-border rounded-lg text-[16px] text-text0 font-mono outline-none focus:border-blue"
          />
          <span class="absolute right-2.5 top-1/2 -translate-y-1/2 text-[11px] text-text2 pointer-events-none">hr</span>
        </div>
        <div class="flex-1 relative">
          <input
            id="act-duration-mins"
            inputmode="numeric"
            type="number"
            min="0"
            max="59"
            placeholder="0"
            aria-label="Duration minutes"
            bind:value={form.durationMins}
            class="w-full p-2.5 pr-8 bg-bg3 border border-border rounded-lg text-[16px] text-text0 font-mono outline-none focus:border-blue"
          />
          <span class="absolute right-2.5 top-1/2 -translate-y-1/2 text-[11px] text-text2 pointer-events-none">min</span>
        </div>
      </div>
      {#if totalDurationSecs > 0 && totalDurationSecs < 60}
        <p class="text-[12px] text-red mt-1">Minimum duration is 1 minute.</p>
      {/if}
    </fieldset>

    <div>
      <label for="act-title" class="block text-[11px] text-text2 mb-1">
        Title <span class="text-text2 opacity-60">(optional)</span>
      </label>
      <input
        id="act-title"
        enterkeyhint="next"
        autocapitalize="sentences"
        type="text"
        bind:value={form.title}
        placeholder={titlePlaceholder}
        maxlength={100}
        class="w-full p-2.5 bg-bg3 border border-border rounded-lg text-[16px] text-text0 outline-none focus:border-blue"
      />
    </div>

    <RpePicker bind:value={form.rpe} optional clearable />

    <div class="grid grid-cols-2 gap-3">
      <div>
        <label for="act-hr" class="block text-[11px] text-text2 mb-1">
          Avg HR (bpm) <span class="text-text2 opacity-60">(optional)</span>
        </label>
        <input
          id="act-hr"
          inputmode="numeric"
          type="number"
          min="40"
          max="220"
          bind:value={form.avgHr}
          placeholder="--"
          class="w-full p-2.5 bg-bg3 border border-border rounded-lg text-[16px] text-text0 font-mono outline-none focus:border-blue"
        />
      </div>
      <div>
        <label for="act-max-hr" class="block text-[11px] text-text2 mb-1">
          Max HR (bpm) <span class="text-text2 opacity-60">(optional)</span>
        </label>
        <input
          id="act-max-hr"
          inputmode="numeric"
          type="number"
          min="40"
          max="240"
          bind:value={form.maxHr}
          placeholder="--"
          class="w-full p-2.5 bg-bg3 border border-border rounded-lg text-[16px] text-text0 font-mono outline-none focus:border-blue"
        />
      </div>
      {#if showDistance}
        <div>
          <label for="act-distance" class="block text-[11px] text-text2 mb-1">
            Distance ({distanceLabel}) <span class="text-text2 opacity-60">(optional)</span>
          </label>
          <input
            id="act-distance"
            type="number"
            min="0"
            step={distanceStep}
            inputmode={distanceInputMode}
            bind:value={form.distanceRaw}
            placeholder={distancePlaceholder}
            class="w-full p-2.5 bg-bg3 border border-border rounded-lg text-[16px] text-text0 font-mono outline-none focus:border-blue"
          />
          {#if isSwimSport(form.sport)}
            <div class="mt-2 flex justify-end">
              <DropdownSelect
                id="act-distance-unit"
                bind:value={swimDistanceUnit}
                ariaLabel="Swim distance unit"
                options={units === 'imperial'
                  ? [
                      { value: 'yd', label: 'Yards' },
                      { value: 'mi', label: 'Miles' }
                    ]
                  : [
                      { value: 'm', label: 'Meters' },
                      { value: 'km', label: 'Kilometers' }
                    ]}
                align="right"
                buttonClass="px-2 py-1 text-[11px] font-medium rounded-full bg-bg3 border border-border hover:border-blue/60 focus:border-blue/80 transition-colors"
                popoverClass="w-[132px]"
              />
            </div>
          {/if}
        </div>
      {/if}
      {#if showPower}
        <div>
          <label for="act-avg-watts" class="block text-[11px] text-text2 mb-1">
            Average watts <span class="text-text2 opacity-60">(optional)</span>
          </label>
          <input
            id="act-avg-watts"
            inputmode="numeric"
            type="number"
            min="1"
            max="2000"
            bind:value={form.avgPowerW}
            placeholder="--"
            class="w-full p-2.5 bg-bg3 border border-border rounded-lg text-[16px] text-text0 font-mono outline-none focus:border-blue"
          />
        </div>
        <div>
          <label for="act-norm-power" class="block text-[11px] text-text2 mb-1">
            Normalized power <span class="text-text2 opacity-60">(optional)</span>
          </label>
          <input
            id="act-norm-power"
            inputmode="numeric"
            type="number"
            min="1"
            max="2000"
            bind:value={form.normPowerW}
            placeholder="--"
            class="w-full p-2.5 bg-bg3 border border-border rounded-lg text-[16px] text-text0 font-mono outline-none focus:border-blue"
          />
        </div>
      {/if}
    </div>

    <button
      type="submit"
      disabled={!canSubmit}
      class="w-full py-3 bg-blue text-bg0 text-sm font-medium rounded-xl hover:bg-blue/90 transition-colors disabled:opacity-50 disabled:cursor-not-allowed mt-1"
    >
      {saving ? (isEditMode ? 'Saving changes…' : 'Logging activity…') : submitText}
    </button>
  </form>
</Modal>
