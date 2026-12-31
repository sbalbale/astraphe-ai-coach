/**
 * Self-hosted web fonts (SIL OFL 1.1, via @fontsource). They're bundled into the build and
 * served from our own origin, so no request goes to Google Fonts (which would reveal the
 * user's IP address to Google) and the CSP doesn't need a third-party font host.
 *
 * Latin + Latin Extended only, which covers the UI's text; other scripts fall back to the
 * system font. Each subset is a separate woff2 file in the bundle (and in the iOS app), so
 * Cyrillic/Greek/Vietnamese would add size for no visible benefit.
 */
import '@fontsource/inter/latin-400.css';
import '@fontsource/inter/latin-ext-400.css';
import '@fontsource/inter/latin-500.css';
import '@fontsource/inter/latin-ext-500.css';
import '@fontsource/inter/latin-600.css';
import '@fontsource/inter/latin-ext-600.css';
import '@fontsource/inter/latin-700.css';
import '@fontsource/inter/latin-ext-700.css';
import '@fontsource/instrument-serif/latin-400.css';
import '@fontsource/instrument-serif/latin-ext-400.css';
import '@fontsource/jetbrains-mono/latin-400.css';
import '@fontsource/jetbrains-mono/latin-ext-400.css';
import '@fontsource/jetbrains-mono/latin-500.css';
import '@fontsource/jetbrains-mono/latin-ext-500.css';
import '@fontsource/jetbrains-mono/latin-700.css';
import '@fontsource/jetbrains-mono/latin-ext-700.css';
