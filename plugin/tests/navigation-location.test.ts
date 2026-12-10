import { describe, expect, it, vi } from 'vitest';
import { NavigationTracker, type LocationSource } from '../src/navigation-location';
import type { NavigationFix } from '../src/types';

const initial = { latitude: 37.7955, longitude: -122.3937, accuracy: 8, timestamp: 1_800_000_000_000 };

describe('navigation location watch', () => {
  it('acknowledges the watch before sending the first fix and ignores fixes after stop', async () => {
    const calls: unknown[] = [];
    const release = vi.fn();
    let deliver!: (point: NavigationFix) => void;
    const source: LocationSource = async callback => {
      deliver = callback;
      deliver(initial);
      return release;
    };
    const tracker = new NavigationTracker(source,
      (id, fix) => calls.push(['fix', id, fix]),
      (id, ok) => calls.push(['ack', id, ok]));
    tracker.update('first', true);
    await vi.waitFor(() => expect(calls).toEqual([['ack', 'first', true], ['fix', 'first', initial]]));
    tracker.update('first', false);
    deliver({ ...initial, latitude: 0 });
    await vi.waitFor(() => expect(release).toHaveBeenCalledOnce());
    expect(calls).toHaveLength(2);
  });

  it('reports a denied watch and discards its pending fix before accepting a new route', async () => {
    const release = vi.fn();
    const fixes = vi.fn();
    const acknowledgements = vi.fn();
    const source = vi.fn<LocationSource>()
      .mockImplementationOnce(async (callback, denied) => {
        callback(initial);
        denied();
        return release;
      })
      .mockResolvedValue(release);
    const tracker = new NavigationTracker(source, fixes, acknowledgements);
    tracker.update('denied', true);
    await vi.waitFor(() => expect(release).toHaveBeenCalledOnce());
    expect(acknowledgements.mock.calls).toEqual([['denied', false]]);
    expect(fixes).not.toHaveBeenCalled();
    tracker.update('next', true);
    await vi.waitFor(() => expect(acknowledgements.mock.calls).toEqual([['denied', false], ['next', true]]));
    tracker.stop();
    await vi.waitFor(() => expect(release).toHaveBeenCalledTimes(2));
  });
});
