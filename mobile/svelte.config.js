import adapter from '@sveltejs/adapter-static';
import { vitePreprocess } from '@sveltejs/vite-plugin-svelte';
import { loadEnv } from 'vite';

/**
 * Content-Security-Policy for the built app, as a <meta> tag in index.html (hash mode: the
 * inline SvelteKit bootstrap script gets a sha256 for this build). A static header in
 * firebase.json can't do this: the bootstrap changes every build, and the API / Supabase
 * hosts come from build-time env. firebase.json sends the same policy as a header (plus
 * frame-ancestors, which a meta CSP can't set); scripts/deploy-firebase-hosting-rest.mjs fills
 * this build's script hashes into it and fails the deploy if the header is missing a source
 * allowed here, so keep the two in step. Browsers enforce both.
 *
 * Only for `vite build`: the dev server injects its own inline scripts for HMR.
 */
const isBuild =
	process.env.npm_lifecycle_event === 'build' || process.argv.some((a) => a === 'build');

function origin(url) {
	try {
		return url ? new URL(url).origin : null;
	} catch {
		return null;
	}
}

function buildCsp() {
	const env = { ...loadEnv(process.env.NODE_ENV === 'development' ? 'development' : 'production', process.cwd(), 'VITE_'), ...process.env };
	const supabase = origin(env.VITE_SUPABASE_URL);
	const api = origin(env.VITE_API_URL);
	const supabaseWs = supabase ? supabase.replace(/^http/, 'ws') : null;
	// Map tiles, glyphs and sprites (GpsTrace / route maps).
	const tiles = 'https://tiles.openfreemap.org';
	const hosts = (...xs) => xs.flat().filter(Boolean);
	return {
		mode: 'hash',
		// default-src 'self' catches any resource type not listed below. Audited loads:
		// scripts/styles/fonts/workers are bundled (KaTeX fonts may be inlined as data:);
		// fonts are self-hosted (@fontsource, src/lib/fonts.ts); map tiles/glyphs/sprites are
		// fetched (connect-src); chat photos are blob:/data: previews or Supabase storage URLs;
		// the manifest and service worker are same-origin. No iframes, <object>/<embed>,
		// audio or video, and every <form> submits through JS (OAuth/Stripe open in the
		// system browser via @capacitor/browser or a top-level navigation, not a frame).
		directives: {
			'default-src': ['self'],
			'script-src': ['self'],
			// unsafe-inline: Svelte style="" bindings, transitions and MapLibre set inline styles.
			'style-src': ['self', 'unsafe-inline'],
			'font-src': ['self', 'data:'],
			// data:/blob: for map sprites and canvas exports; Supabase for chat photo uploads.
			'img-src': hosts('self', 'data:', 'blob:', supabase, tiles),
			'connect-src': hosts('self', api, supabase, supabaseWs, tiles),
			// MapLibre runs its workers from blob: URLs; the service worker is same-origin.
			'worker-src': ['self', 'blob:'],
			'manifest-src': ['self'],
			'media-src': ['self'],
			'object-src': ['none'],
			'frame-src': ['none'],
			'form-action': ['self'],
			'base-uri': ['self'],
		},
	};
}

/** @type {import('@sveltejs/kit').Config} */
const config = {
	preprocess: vitePreprocess(),
	compilerOptions: {
		// Force runes mode for the project, except for libraries. Can be removed in svelte 6.
		runes: ({ filename }) => (filename.split(/[/\\]/).includes('node_modules') ? undefined : true)
	},
	kit: {
		serviceWorker: {
			register: false,
		},
		...(isBuild ? { csp: buildCsp() } : {}),
		// SPA: one index.html for all routes so Firebase + iOS PWA never full-load recovery.html etc.
		prerender: {
			crawl: false,
			entries: ['/'],
			handleUnseenRoutes: 'ignore',
		},
		adapter: adapter({
			pages: 'build',
			assets: 'build',
			fallback: 'index.html',
			precompress: false,
			strict: false,
		}),
	},
};

export default config;
