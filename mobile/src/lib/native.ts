import { App } from '@capacitor/app';
import { Preferences } from '@capacitor/preferences';

// No background tasks: @capacitor/background-runner was removed because nothing used it and
// it pulled location and background-fetch capabilities into the iOS build (App Store review
// asks for a reason for every capability an app declares).
export async function setupNativeIntegrations() {
  // Setup Deep Links
  App.addListener('appUrlOpen', data => {
    console.log('App opened with URL:', data.url);
    // Nothing to do here for `astraphe://connected` (provider connect return): the root
    // layout's appUrlOpen handler routes it to /profile/connections (connectDeepLinkPath),
    // and that page finishes the link.
  });
}

export async function cacheData(key: string, data: any) {
  await Preferences.set({
    key,
    value: JSON.stringify(data)
  });
}

export async function getCachedData(key: string) {
  const { value } = await Preferences.get({ key });
  return value ? JSON.parse(value) : null;
}
