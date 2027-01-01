/**
 * The Garmin attribution shown in the page header's eyebrow ("Fri 01 · Garmin Forerunner 965").
 * Garmin's brand guidelines want it beside the title of a view that shows (or is derived
 * from) Garmin data. A page claims it through `GarminDataNotes`; the cleanup clears it only
 * while that claim is still the latest, as `claimPageHeader` does, so a new page's claim
 * isn't wiped by the old page's cleanup.
 */
export const garminHeader = $state<{
  active: boolean;
  /** The device name; undefined = the connection's device model. */
  device: string | null | undefined;
}>({ active: false, device: undefined });

let owner = 0;

export function claimGarminHeader(device?: string | null): () => void {
  const id = ++owner;
  garminHeader.active = true;
  garminHeader.device = device;
  return () => {
    if (owner !== id) return;
    garminHeader.active = false;
    garminHeader.device = undefined;
  };
}
