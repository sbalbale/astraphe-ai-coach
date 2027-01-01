<script lang="ts">
  /**
   * Lists the open-source packages bundled in the app with their license texts
   * (from the build-time static/third-party-notices.json).
   */
  import { onMount } from 'svelte';
  import { filterNotices, loadNotices, type NoticePackage } from '$lib/thirdPartyNotices';

  let { load = () => loadNotices() }: { load?: () => Promise<NoticePackage[]> } = $props();

  let packages = $state<NoticePackage[] | null>(null);
  let error = $state(false);
  let query = $state('');
  const shown = $derived(packages ? filterNotices(packages, query) : []);

  onMount(async () => {
    try {
      packages = await load();
    } catch {
      error = true;
    }
  });
</script>

{#if error}
  <p role="alert" class="m-0 px-4 py-3 rounded-[14px] bg-bg2 border border-border text-[13px] text-text1">
    The license list isn't available in this build. It's generated when the app is built (<code>pnpm notices</code>).
  </p>
{:else if packages === null}
  <p class="m-0 text-[13px] text-text2" aria-live="polite">Loading licenses…</p>
{:else}
  <div class="flex flex-col gap-3">
    <p class="m-0 text-[13px] leading-[1.5] text-text2">
      Astraphe AI includes software from the {packages.length} open-source packages below. Each is used under its own license, reproduced here.
    </p>
    <label class="flex flex-col gap-1">
      <span class="font-mono text-[11px] text-text2">Search</span>
      <input
        type="search"
        bind:value={query}
        placeholder="Package or license"
        enterkeyhint="search"
        autocapitalize="none"
        autocorrect="off"
        spellcheck={false}
        class="h-11 px-3 rounded-[12px] bg-bg2 border border-border text-[16px] text-text0"
      />
    </label>
    <ul class="m-0 p-0 list-none bg-bg2 border border-border rounded-[24px] px-5 py-1 flex flex-col" aria-label="Open-source packages">
      {#each shown as pkg, i (pkg.name + '@' + pkg.version)}
        <li class={i ? 'border-t border-border' : ''}>
          <details class="py-3">
            <summary class="min-h-8 flex items-center gap-2 cursor-pointer">
              <span class="flex-1 min-w-0 text-[15px] [overflow-wrap:anywhere]">{pkg.name} <span class="text-text2 text-xs">{pkg.version}</span></span>
              <span class="shrink-0 font-mono text-[11px] text-text2">{pkg.license}</span>
            </summary>
            <div class="mt-2 flex flex-col gap-2">
              {#if pkg.repository || pkg.homepage}
                <a href={pkg.repository ?? pkg.homepage} target="_blank" rel="noopener" class="text-[13px] text-blue [overflow-wrap:anywhere]">{pkg.repository ?? pkg.homepage}</a>
              {/if}
              {#each pkg.notes as note}
                <p class="m-0 text-[13px] leading-[1.5] text-text1 whitespace-pre-wrap">{note}</p>
              {/each}
              {#each pkg.texts as t (t.file)}
                <span class="font-mono text-[11px] text-text2">{t.file}</span>
                <pre class="m-0 p-3 rounded-[12px] bg-bg0 border border-border text-[11px] leading-[1.45] text-text1 whitespace-pre-wrap [overflow-wrap:anywhere] max-h-80 overflow-y-auto">{t.text}</pre>
              {:else}
                <p class="m-0 text-[13px] text-text2">No license file is included in this package (license: {pkg.license}).</p>
              {/each}
            </div>
          </details>
        </li>
      {:else}
        <li class="py-3 text-[13px] text-text2">No packages match “{query}”.</li>
      {/each}
    </ul>
  </div>
{/if}
