<script lang="ts">
  /** App-wide error page (404 and anything a load throws), drawn inside the normal shell. */
  import { page } from '$app/stores';
  import { claimPageHeader, pageHeader } from '$lib/stores/pageHeader.svelte';

  const status = $derived($page.status);
  const notFound = $derived(status === 404);
  const heading = $derived(notFound ? 'Page not found' : 'Something went wrong');
  const message = $derived(
    notFound
      ? 'There is nothing at this address. It may have moved, or the link may be wrong.'
      : 'This page could not load. Try again in a moment.'
  );

  $effect(() => {
    const release = claimPageHeader();
    pageHeader.eyebrow = String(status);
    pageHeader.title = heading;
    return release;
  });
</script>

<svelte:head>
  <title>{heading} · Astraphe AI</title>
</svelte:head>

<section class="max-w-[480px] flex flex-col items-start gap-4 py-4">
  <p class="m-0 text-[15px] leading-relaxed text-text1">{message}</p>
  <div class="flex flex-wrap items-center gap-3">
    <a
      href="/dashboard"
      class="h-11 px-4 inline-flex items-center rounded-xl bg-blue text-on-accent text-[14px] font-medium no-underline"
    >Back to Today</a>
    {#if !notFound}
      <button
        type="button"
        class="h-11 px-4 rounded-xl border border-border bg-transparent text-text0 text-[14px] font-medium cursor-pointer hover:bg-bg2"
        onclick={() => location.reload()}
      >Try again</button>
    {/if}
  </div>
</section>
