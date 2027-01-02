/**
 * The Garmin attribution appended to the page header's eyebrow ("Fri 01 · Garmin Forerunner 965").
 * Garmin's brand guidelines want it beside the title of a view that shows Garmin data. A page
 * claims it through `GarminDataNotes`; the cleanup clears it only while that claim is still the
 * latest, as `claimPageHeader` does, so a new page's claim isn't wiped by the old page's cleanup.
 *
 * The layout only appends it to an eyebrow the page already has (a date, a range): it never
 * adds an eyebrow line just for Garmin. A page without an eyebrow must not claim this; it puts
 * the attribution in its card titles instead (`GarminSuffix`).
 */
export const garminHeader = $state<{
  active: boolean;
  /** The device name; undefined = the connection's device model. */
  device: string | null | undefined;
}>({ active: false, device: undefined });

let owner = 0;

export function claimGarminHeader(opts: { device?: string | null } = {}): () => void {
  const id = ++owner;
  garminHeader.active = true;
  garminHeader.device = opts.device;
  return () => {
    if (owner !== id) return;
    garminHeader.active = false;
    garminHeader.device = undefined;
  };
}
