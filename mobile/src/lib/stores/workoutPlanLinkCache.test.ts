import { beforeEach, describe, expect, it } from 'vitest';
import {
  clearWorkoutPlanLinkCache,
  deleteWorkoutPlanLink,
  getWorkoutPlanLink,
  setWorkoutPlanLink
} from './workoutPlanLinkCache';
import { notifyPlanChanged } from '$lib/planEvents';

const entry = () => ({ at: 1, data: null, structure: [] });

beforeEach(() => clearWorkoutPlanLinkCache());

describe('workoutPlanLinkCache', () => {
  it('stores, reads and deletes one workout', () => {
    setWorkoutPlanLink('w1', entry());
    expect(getWorkoutPlanLink('w1')).toEqual(entry());
    deleteWorkoutPlanLink('w1');
    expect(getWorkoutPlanLink('w1')).toBeUndefined();
  });

  it('clears everything', () => {
    setWorkoutPlanLink('w1', entry());
    setWorkoutPlanLink('w2', entry());
    clearWorkoutPlanLinkCache();
    expect(getWorkoutPlanLink('w1')).toBeUndefined();
    expect(getWorkoutPlanLink('w2')).toBeUndefined();
  });

  it('clears on any plan write (planEvents)', () => {
    setWorkoutPlanLink('w1', entry());
    notifyPlanChanged();
    expect(getWorkoutPlanLink('w1')).toBeUndefined();
  });
});
