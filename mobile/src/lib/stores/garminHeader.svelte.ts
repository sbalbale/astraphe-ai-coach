/**
 * The Garmin attribution shown in the page header's eyebrow ("Fri 01 · Garmin Forerunner 965",
 * or "… · Derived in part from Garmin data" when the view's numbers only build on Garmin data).
 * Garmin's brand guidelines want it beside the title of a view that shows (or is derived
 * from) Garmin data. A page claims it through `GarminDataNotes`; the cleanup clears it only
 * while that claim is still the latest, as `claimPageHeader` does, so a new page's claim
 * isn't wiped by the old page's cleanup.
 */
export const garminHeader = $state<{
  active: boolean;
  /** The view's numbers are derived partly from Garmin data, but none of it came from Garmin directly. */
  derivedOnly: boolean;
  /** The device name; undefined = the connection's device model. */
  device: string | null | undefined;
}>({ active: false, derivedOnly: false, device: undefined });

let owner = 0;

/** `derivedOnly`: show the derived-data wording, not a device name (see GarminHeaderLabel). */
export function claimGarminHeader(opts: { device?: string | null; derivedOnly?: boolean } = {}): () => void {
  const id = ++owner;
  garminHeader.active = true;
  garminHeader.derivedOnly = !!opts.derivedOnly;
  garminHeader.device = opts.device;
  return () => {
    if (owner !== id) return;
    garminHeader.active = false;
    garminHeader.derivedOnly = false;
    garminHeader.device = undefined;
  };
}
