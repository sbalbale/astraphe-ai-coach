import type { CapacitorConfig } from '@capacitor/cli';

const config: CapacitorConfig = {
  appId: 'com.astraphe.coach',
  appName: 'Astraphe AI',
  webDir: 'build',
  // The app's --bg0. Paints the WKWebView and its scroll view behind the page, so a launch,
  // a route change or a rubber-band overscroll shows the dark app colour, never white.
  backgroundColor: '#0E0E10'
};

export default config;
