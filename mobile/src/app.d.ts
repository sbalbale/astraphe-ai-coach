/// <reference types="@vite-pwa/sveltekit" />

// See https://svelte.dev/docs/kit/types#app.d.ts
// for information about these interfaces
declare global {
	namespace App {
		// interface Error {}
		// interface Locals {}
		// interface PageData {}
		interface PageState {
			/** Ids of the overlays open on this history entry (lib/actions/historyOverlay). */
			overlays?: string[];
		}
		// interface Platform {}
	}
}

export {};
