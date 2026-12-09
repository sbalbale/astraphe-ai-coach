import { describe, expect, it } from 'vitest';
import {
  activityMeta,
  formatHoursMinutes,
  getDurationSecs,
  getHrZonePctsTopDown,
  getWorkoutLabel,
  hasAnyHrZone,
  distanceTile,
  manualWorkoutTiles,
  positiveRounded,
  recordingFeatures,
  splitSwimPace,
  freeAnalysisText,
  durationTile,
  sampleRateLabel,
  splitColumnLabels,
  splitDistance,
  splitPace,
  splitSpeed,
  splitTime,
  sportGlyph,
  sportIcon,
  streamChannels,
  weekEyebrow
} from './trainingFormat';

describe('trainingFormat', () => {
  it('labels sports and glyphs', () => {
    expect(getWorkoutLabel('strength_training')).toBe('Strength');
    expect(getWorkoutLabel('ride')).toBe('Ride');
    expect(getWorkoutLabel(undefined)).toBe('Workout');
    expect(sportGlyph('Cycling')).toBe('Bike');
    expect(sportGlyph('yoga')).toBe('Other');
    expect(sportIcon('rowing')).toBe('row');
    expect(sportIcon('yoga')).toBe('pulse');
  });

  it('reads duration from seconds or start/end', () => {
    expect(getDurationSecs({ duration_seconds: 3600.7 })).toBe(3600);
    expect(getDurationSecs({ started_at: '2026-11-02T07:00:00Z', ended_at: '2026-11-02T08:30:00Z' })).toBe(5400);
    expect(getDurationSecs({})).toBe(0);
    expect(formatHoursMinutes(5100)).toBe('1h 25m');
    expect(formatHoursMinutes(2520)).toBe('42m');
  });

  it('builds row meta in the athlete units', () => {
    const w = { started_at: '2026-11-02T12:00:00', duration_seconds: 5100, distance_m: 44257, norm_power_w: 244 };
    expect(activityMeta(w, 'metric')).toBe('Mon 2 Nov · 1h 25m · 44.3 km · 244 W NP');
    expect(activityMeta(w, 'imperial')).toContain('27.5 mi');
  });

  it('shows swim distance in the same units as the workout detail', () => {
    const swim = { started_at: '2026-11-02T12:00:00', duration_seconds: 2400, distance_m: 1275, sport: 'swim' };
    expect(activityMeta(swim, 'imperial')).toContain('1394 yd');
    expect(activityMeta({ ...swim, distance_m: 950 }, 'metric')).toMatch(/· 950 m$/);
  });

  it('shows a swim of a mile or more in mi, and 1 km or more in km', () => {
    const swim = { started_at: '2026-11-02T12:00:00', duration_seconds: 2400, distance_m: 1850, sport: 'swim' };
    expect(activityMeta(swim, 'imperial')).toMatch(/· 1\.15 mi$/);
    expect(activityMeta({ ...swim, distance_m: 1500 }, 'metric')).toMatch(/· 1\.5 km$/);
  });

  it('orders zones top-down and detects missing zones', () => {
    const w = { hr_zone_1_pct: 10, hr_zone_2_pct: 20, hr_zone_3_pct: 30, hr_zone_4_pct: 25, hr_zone_5_pct: 15 };
    expect(getHrZonePctsTopDown(w)).toEqual([15, 25, 30, 20, 10]);
    expect(hasAnyHrZone({})).toBe(false);
  });

  it('formats split cells', () => {
    expect(splitTime(3725)).toBe('1:02:05');
    expect(splitTime(305)).toBe('5:05');
    expect(splitDistance(1609.344, 'imperial')).toBe('1.0');
    expect(splitDistance(0, 'metric')).toBe('—');
    expect(splitPace(301)).toBe('5:01');
    expect(splitSpeed({ distance: 1000, elapsed_time: 100 }, 'metric')).toBe('36.0');
  });

  it('rounds positive values only', () => {
    expect(positiveRounded(91.6)).toBe(92);
    expect(positiveRounded(0)).toBeNull();
    expect(positiveRounded('x')).toBeNull();
  });

  it('labels the week by its dates', () => {
    expect(weekEyebrow(new Date(2026, 10, 1), true)).toBe('1 – 7 Nov · This week');
    expect(weekEyebrow(new Date(2026, 9, 25), false)).toBe('25 – 31 Oct');
  });

  it('lists stored stream channels and the sample rate', () => {
    const streams = { resolution_seconds: 1, time_series: { heartrate: [1, 2], watts: [1], latlng: [[0, 0], [1, 1]] } };
    expect(streamChannels(streams as any)).toEqual(['Heart rate', 'GPS']);
    expect(sampleRateLabel(streams as any)).toBe('1 s');
    expect(streamChannels(null)).toEqual([]);
    expect(sampleRateLabel({ resolution_seconds: 0 } as any)).toBeNull();
  });
});

describe('splits units', () => {
  it('rows read in metres, swims in m / yd, the rest in km / mi', () => {
    expect(splitDistance(500, 'imperial', 'row')).toBe('500');
    expect(splitDistance(500, 'metric', 'rowing')).toBe('500');
    expect(splitDistance(100, 'metric', 'swim')).toBe('100');
    expect(splitDistance(91.44, 'imperial', 'swim')).toBe('100');
    expect(splitDistance(1000, 'metric', 'run')).toBe('1.0');
    expect(splitDistance(0, 'metric', 'row')).toBe('—');
  });

  it('puts the units in the column headers', () => {
    expect(splitColumnLabels('imperial', 'row')).toEqual({ distance: 'Dist (m)', rate: 'Pace (/500m)', usePace: true });
    expect(splitColumnLabels('metric', 'run')).toEqual({ distance: 'Dist (km)', rate: 'Pace (/km)', usePace: true });
    expect(splitColumnLabels('imperial', 'run')).toEqual({ distance: 'Dist (mi)', rate: 'Pace (/mi)', usePace: true });
    expect(splitColumnLabels('metric', 'bike')).toEqual({ distance: 'Dist (km)', rate: 'Speed (km/h)', usePace: false });
    expect(splitColumnLabels('imperial', 'swim')).toEqual({ distance: 'Dist (yd)', rate: 'Pace (/100yd)', usePace: true });
    expect(splitColumnLabels('metric', 'swim')).toEqual({ distance: 'Dist (m)', rate: 'Pace (/100m)', usePace: true });
    expect(splitSwimPace({ distance: 91.44, elapsed_time: 95 }, 'imperial')).toBe(95);
    expect(splitSwimPace({ distance: 50, elapsed_time: 45 }, 'metric')).toBe(90);
    expect(splitSwimPace({ distance: 0, elapsed_time: 45 }, 'metric')).toBeNull();
  });
});

describe('manualWorkoutTiles', () => {
  it('shows what was entered', () => {
    const tiles = manualWorkoutTiles(
      { sport: 'run', duration_seconds: 3900, distance_m: 10000, avg_hr: 145.4, max_hr: 171, avg_power_w: 0, rpe: 6, tss: 72.6 },
      'metric'
    );
    expect(tiles).toEqual([
      { k: 'Duration', v: '1h 05m' },
      { k: 'Distance', v: '10.00', unit: 'km' },
      { k: 'Avg HR', v: '145', unit: 'bpm' },
      { k: 'Max HR', v: '171', unit: 'bpm' },
      { k: 'Effort', v: '6', unit: '/ 10' },
      { k: 'Est. TSS', v: '73' }
    ]);
  });

  it('keeps duration and TSS even when empty, and power when entered', () => {
    expect(manualWorkoutTiles({ sport: 'strength', avg_power_w: 180 }, 'imperial')).toEqual([
      { k: 'Duration', v: '--' },
      { k: 'Avg power', v: '180', unit: 'W' },
      { k: 'Est. TSS', v: '--' }
    ]);
  });
});

describe('recordingFeatures', () => {
  it('lists only what the recording has', () => {
    const streams = { time_series: { latlng: [[0, 0], [1, 1]], heartrate: [1, 2], watts: [], velocity_smooth: [1, 2] } };
    expect(recordingFeatures(streams as any, 5)).toEqual(['GPS', 'Heart rate', 'Laps']);
    expect(recordingFeatures({ time_series: { heartrate: [1, 2], velocity_smooth: [1, 2] } } as any, 1)).toEqual([
      'Heart rate',
      'Speed'
    ]);
    expect(recordingFeatures(null, 0)).toEqual([]);
  });
});

describe('distanceTile', () => {
  it('splits number and unit, and shows a dash when nothing was recorded', () => {
    expect(distanceTile(27860, 'imperial', 'row')).toEqual({ v: '27860', unit: 'm' });
    expect(distanceTile(90752, 'imperial', 'bike')).toEqual({ v: '56.39', unit: 'mi' });
    expect(distanceTile(0, 'imperial', 'strength')).toEqual({ v: '—' });
    expect(distanceTile(1850, 'imperial', 'swim')).toEqual({ v: '1.15', unit: 'mi' });
    expect(distanceTile(1500, 'imperial', 'swim')).toEqual({ v: '1640', unit: 'yd' });
    expect(distanceTile(null, 'metric')).toEqual({ v: '—' });
  });
});

describe('freeAnalysisText', () => {
  const now = new Date(2026, 11, 7, 20, 0);
  it('says recovery tonight only for a hard session from today or yesterday', () => {
    expect(freeAnalysisText({ tss: 120, sport: 'run', started_at: new Date(2026, 11, 7, 7).toISOString() }, now)).toContain('recovery a priority tonight');
    expect(freeAnalysisText({ tss: 120, sport: 'run', started_at: new Date(2026, 11, 6, 7).toISOString() }, now)).toContain('tonight');
    const old = freeAnalysisText({ tss: 120, sport: 'run', started_at: new Date(2026, 10, 2, 7).toISOString() }, now);
    expect(old).not.toContain('tonight');
    expect(old).toMatch(/^This session added 120 TSS/);
  });
  it('gives strength its own line', () => {
    const t = freeAnalysisText({ tss: 30, sport: 'strength', started_at: now.toISOString() }, now);
    expect(t).not.toContain('aerobic');
    expect(t).toContain('strength');
  });
  it('easy sessions read as aerobic work', () => {
    expect(freeAnalysisText({ tss: 40.4, sport: 'bike' }, now)).toBe('This session added 40 TSS to your acute load. A good aerobic contribution.');
  });
});

describe('durationTile', () => {
  it('rounds to the minute like the list row', () => {
    expect(durationTile(3394)).toEqual({ v: '0:57', unit: 'h' });
    expect(formatHoursMinutes(3394)).toBe('57m');
    expect(durationTile(7170)).toEqual({ v: '2:00', unit: 'h' });
    expect(durationTile(0)).toEqual({ v: '--' });
  });
});

describe('moving vs elapsed and chart axis labels', () => {
  it('labels the tile moving time when start to end runs a minute or more longer', async () => {
    const { durationTileLabel, elapsedSecs } = await import('./trainingFormat');
    const bike = { duration_secs: 3 * 3600 + 2 * 60, started_at: '2026-12-05T08:00:00Z', ended_at: '2026-12-05T11:32:00Z' };
    expect(elapsedSecs(bike)).toBe(3 * 3600 + 32 * 60);
    expect(durationTileLabel(bike)).toBe('Moving time');
    expect(durationTileLabel({ duration_secs: 2469, started_at: '2026-12-05T08:00:00Z', ended_at: '2026-12-05T08:41:09Z' })).toBe('Duration');
    expect(durationTileLabel({ duration_secs: 2469 })).toBe('Duration');
  });

  it('rounds the axis label instead of rounding up, with hours from 60', async () => {
    const { axisMinuteLabel } = await import('./trainingFormat');
    expect(axisMinuteLabel(41.15)).toBe('41m');
    expect(axisMinuteLabel(212)).toBe('3h32');
    expect(axisMinuteLabel(60)).toBe('1h00');
  });
});

describe('moving time from the stream end', () => {
  it("labels moving time when the stream runs past the stored duration", async () => {
    const { durationTileLabel, streamEndSecs } = await import('./trainingFormat');
    const streams = { time_series: { time: [0, 60, 12720] } };
    expect(streamEndSecs(streams)).toBe(12720);
    expect(streamEndSecs(null)).toBeNull();
    expect(durationTileLabel({ duration_secs: 10920 }, streamEndSecs(streams))).toBe('Moving time');
    expect(durationTileLabel({ duration_secs: 12700 }, streamEndSecs(streams))).toBe('Duration');
  });
});
