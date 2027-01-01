<script lang="ts">
  import SubpageHeader from '$lib/components/SubpageHeader.svelte';
  import { navTo } from '$lib/nav';
  import { LEGAL_URLS } from '$lib/legalLinks';

  const version = import.meta.env.VITE_APP_VERSION || '';
  const links = [
    { label: 'Terms of Service', href: LEGAL_URLS.terms },
    { label: 'Privacy Policy', href: LEGAL_URLS.privacy },
    { label: 'Consumer Health Data Privacy', href: LEGAL_URLS.healthData },
    { label: 'AI transparency', href: LEGAL_URLS.aiTransparency }
  ];
</script>

<svelte:head><title>About · Astraphe AI</title></svelte:head>

<div class="flex flex-col gap-4 pb-6">
  <SubpageHeader title="About" subtitle={version ? `Astraphe AI ${version}` : 'Astraphe AI'} />

  <nav aria-label="About" class="bg-bg2 border border-border rounded-[24px] px-5 py-1 flex flex-col">
    <button
      type="button"
      class="min-h-[52px] flex items-center gap-2.5 border-0 bg-transparent p-0 text-left text-text0 cursor-pointer"
      onclick={() => navTo('/profile/about/licenses')}
    >
      <span class="flex-1 text-[15px]">Open-source licenses</span>
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true" class="text-text2/70"><path d="m9 6 6 6-6 6"></path></svg>
    </button>
    {#each links as link (link.href)}
      <a
        href={link.href}
        target="_blank"
        rel="noopener"
        class="min-h-[52px] flex items-center gap-2.5 border-t border-border text-text0 no-underline"
      >
        <span class="flex-1 text-[15px]">{link.label}</span>
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true" class="text-text2/70"><path d="M7 17 17 7M9 7h8v8"></path></svg>
      </a>
    {/each}
  </nav>
</div>
