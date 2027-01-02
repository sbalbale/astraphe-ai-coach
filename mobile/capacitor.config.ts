import type { CapacitorConfig } from '@capacitor/cli';
import { KeyboardResize, KeyboardStyle } from '@capacitor/keyboard';

const config: CapacitorConfig = {
  appId: 'com.astraphe.coach',
  appName: 'Astraphe AI',
  webDir: 'build',
  // The app's --bg0. Paints the WKWebView and its scroll view behind the page, so a launch,
  // a route change or a rubber-band overscroll shows the dark app colour, never white.
  backgroundColor: '#0E0E10',
  plugins: {
    Keyboard: {
      // The web view keeps its size; src/lib/keyboard.ts lifts the page by the keyboard height
      // as the keyboard starts to slide in. `native` and `body` only resize once the slide has
      // finished (the plugin waits the animation length + 0.2 s), so the field sat under the
      // keyboard for half a second and then the page jumped.
      resize: KeyboardResize.None,
      // The app is dark-only.
      style: KeyboardStyle.Dark
    }
  }
};

export default config;
