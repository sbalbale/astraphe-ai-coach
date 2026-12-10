import { describe, expect, it } from 'vitest';
import { typeaheadIndex } from './typeahead';

const labels = ['Run', 'Bike', 'Swim', 'Row', 'Strength', 'Mobility', 'Other'];

describe('typeaheadIndex', () => {
  it('jumps to the first option starting with the letter', () => {
    expect(typeaheadIndex(labels, 'r', -1)).toBe(0);
    expect(typeaheadIndex(labels, 'b', 0)).toBe(1);
  });
  it('cycles through options with the same first letter', () => {
    expect(typeaheadIndex(labels, 'r', 0)).toBe(3);
    expect(typeaheadIndex(labels, 'rr', 3)).toBe(0);
    expect(typeaheadIndex(labels, 's', 2)).toBe(4);
  });
  it('matches a longer prefix, staying on a match', () => {
    expect(typeaheadIndex(labels, 'st', 2)).toBe(4);
    expect(typeaheadIndex(labels, 'sw', 2)).toBe(2);
  });
  it('is -1 without a match', () => {
    expect(typeaheadIndex(labels, 'z', 0)).toBe(-1);
    expect(typeaheadIndex([], 'a', 0)).toBe(-1);
  });
});
