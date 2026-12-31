import { sveltekit } from '@sveltejs/kit/vite';
import { defaultClientConditions } from 'vite';
import { defineConfig } from 'vitest/config';

export default defineConfig({
  plugins: [sveltekit()],
  // Vite's client conditions (module, browser, development|production), so component tests
  // get Svelte's client build and can mount() into jsdom; the default SSR resolution picks
  // the server build, where mount() throws.
  resolve: { conditions: [...defaultClientConditions] },
  test: {
    include: ['src/**/*.{test,spec}.{js,ts}'],
    environment: 'jsdom',
    coverage: {
      provider: 'v8',
      reporter: ['text', 'html', 'json-summary'],
      include: ['src/lib/**/*.{ts,svelte}'],
      exclude: [
        'src/lib/components/**/*.svelte',
        'src/routes/**',
        'src/lib/**/*.d.ts',
        'src/app.html',
        'src/service-worker.ts',
        '**/*.test.ts',
        '**/*.config.ts'
      ],
      thresholds: {
        lines: 80,
        statements: 80,
        functions: 80,
        branches: 75
      }
    }
  }
});
