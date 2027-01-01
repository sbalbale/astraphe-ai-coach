/**
 * The Apple Health explainer, shown before iOS's own Health permission sheet
 * (App Store Review Guidelines 5.1.3 and 2.5.1). It must stay true to the code:
 * read only (mobile/src/lib/integrations/health.ts asks for `write: []`), used only to
 * provide the coaching service, never for advertising, never sold, never stored in iCloud.
 * Changing it means bumping HEALTHKIT_CONSENT_VERSION in backend/app/routers/healthkit.py.
 */

/** What Astraphe AI reads from Apple Health (only what the user allows on the next screen). */
export const HEALTHKIT_DATA_READ = [
  'Sleep: time asleep and sleep stages',
  'Resting heart rate and heart rate variability (HRV)',
  'Workouts: type, time, duration, distance, calories and heart rate',
  'Body weight'
] as const;

/** iOS lists every heart type the request covers; these are not used. */
export const HEALTHKIT_UNUSED_NOTE =
  'iOS may also list VO2 max, blood oxygen and respiratory rate. Astraphe AI does not send those, so you can leave them off.';

export const HEALTHKIT_USE_STATEMENTS = [
  'Used only to provide your coaching: recovery, sleep and training-load estimates, and your AI coach’s advice.',
  'Never used for advertising or marketing, and never sold or shared with data brokers.',
  'Astraphe AI only reads. It never writes to or changes your Apple Health data.',
  'Not stored in iCloud. It is sent over an encrypted connection to Astraphe AI’s own servers in the US.',
  'The AI coach runs on servers Astraphe AI operates; your health data is not sent to third-party AI providers unless you connect one yourself. AI output can be wrong and is not medical advice.'
] as const;

export const HEALTHKIT_REVOKE_NOTE =
  'You can unlink Apple Health here at any time. To stop iOS sharing as well, turn Astraphe AI off in the Health app (Sharing › Apps).';

export const HEALTHKIT_CONSENT_LABEL =
  'I agree that Astraphe AI may read this Apple Health data and use it only to provide my coaching, as described.';
